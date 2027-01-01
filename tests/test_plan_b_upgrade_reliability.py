from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tests.service_deploy_test_support import (
    _create_fake_venv_python_at,
    _fake_systemd_query_runner,
    _fake_upgrade_release_runner,
    _render_bundle,
    _write_systemd_units_from_bundle,
    _write_upgrade_release_skeleton,
)


def _setup_two_releases(tmp_path: Path, *, active: str = "1.0.1") -> dict[str, Path]:
    install = tmp_path / "opt" / "options-monitor"
    releases = install / "releases"
    v100 = releases / "1.0.0"
    v101 = releases / "1.0.1"
    for rel, ver in ((v100, "1.0.0"), (v101, "1.0.1")):
        _write_upgrade_release_skeleton(rel, ver)
        _create_fake_venv_python_at(rel / ".venv")
        (rel / "domain" / "domain").mkdir(parents=True, exist_ok=True)
        (rel / "domain" / "domain" / "close_advice.py").write_text(
            "def evaluate_close_advice(inp): return {}\n", encoding="utf-8"
        )
    current = install / "current"
    current.symlink_to(releases / active, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    return {
        "install": install,
        "releases": releases,
        "v100": v100,
        "v101": v101,
        "current": current,
        "runtime": runtime,
    }


def _stateful_systemd_runner(
    *,
    unit_states: dict[str, dict[str, str]],
    unit_root: Path,
    calls: list[list[str]] | None = None,
    override_after_cmd: dict[tuple[str, str], dict[str, str]] | None = None,
    force_loaded_after_reload: set[str] | None = None,
):
    """Stateful fake systemctl supporting UnitFileState, ActiveState, LoadState."""
    overrides = dict(override_after_cmd or {})
    sticky_loaded = set(force_loaded_after_reload or set())

    def _default_state(unit: str) -> dict[str, str]:
        if unit in unit_states:
            return unit_states[unit]
        if (unit_root / unit).exists():
            return {"UnitFileState": "enabled", "ActiveState": "active", "LoadState": "loaded"}
        return {"UnitFileState": "not-found", "ActiveState": "inactive", "LoadState": "not-found"}

    def _run_cmd(command, **_kwargs):  # type: ignore[no-untyped-def]
        cmd = [str(part) for part in command]
        if calls is not None:
            calls.append(cmd)
        if cmd[:1] != ["systemctl"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        action = cmd[1] if len(cmd) > 1 else ""
        unit = cmd[-1] if len(cmd) > 2 else ""
        if action == "daemon-reload":
            for name, st in list(unit_states.items()):
                if not (unit_root / name).exists() and name not in sticky_loaded:
                    st["LoadState"] = "not-found"
                    st["UnitFileState"] = "not-found"
                    st["ActiveState"] = "inactive"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if action == "is-enabled":
            st = _default_state(unit)
            val = st.get("UnitFileState", "not-found")
            rc = 0 if val in {"enabled", "enabled-runtime", "static", "indirect"} else 1
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{val}\n", stderr="")
        if action == "is-active":
            st = _default_state(unit)
            val = st.get("ActiveState", "inactive")
            rc = 0 if val == "active" else 3
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{val}\n", stderr="")
        if action == "show":
            st = _default_state(unit)
            lines = [
                f"LoadState={st.get('LoadState', 'not-found')}",
                f"UnitFileState={st.get('UnitFileState', '')}",
                f"ActiveState={st.get('ActiveState', 'inactive')}",
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines) + "\n", stderr="")
        if action == "enable" and "--now" in cmd:
            target_state = overrides.get(("enable", unit), {
                "UnitFileState": "enabled",
                "ActiveState": "active",
                "LoadState": "loaded",
            })
            unit_states[unit] = {**_default_state(unit), **target_state}
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if action == "disable" and "--now" in cmd:
            target_state = overrides.get(("disable", unit), {
                "UnitFileState": "disabled",
                "ActiveState": "inactive",
                "LoadState": "loaded",
            })
            unit_states[unit] = {**_default_state(unit), **target_state}
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if action == "restart":
            target_state = overrides.get(("restart", unit), {
                "UnitFileState": _default_state(unit).get("UnitFileState", "enabled"),
                "ActiveState": "active",
                "LoadState": "loaded",
            })
            unit_states[unit] = {**_default_state(unit), **target_state}
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _run_cmd


# ---------------------------------------------------------------------------
# Plan B: Retire OM daily scheduled auto-upgrade (zero-transition single-track)
# ---------------------------------------------------------------------------


def test_plan_b_retires_legacy_upgrade_timer_service_and_profile_without_resurrection(
    tmp_path: Path,
) -> None:
    from src.application.service_deploy import render_service_bundle_from_profile
    from src.application.service_drift import service_drift

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()

    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    # Seed legacy auto-upgrade intent and residual units on disk.
    retired_units = ("options-monitor-upgrade.timer", "options-monitor-upgrade.service")
    profile["auto_upgrade"] = {"enabled": True, "schedule_beijing": "06:10"}
    profile["services"].extend({"name": u} for u in retired_units)
    (runtime / "service.profile.json").write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, systemd_root)
    for unit in retired_units:
        (systemd_root / unit).write_text("[Unit]\nDescription=Legacy OM auto-upgrade\n", encoding="utf-8")

    unit_states: dict[str, dict[str, str]] = {
        unit: {"UnitFileState": "enabled", "ActiveState": "active", "LoadState": "loaded"}
        for unit in retired_units
    }
    calls: list[list[str]] = []
    runner = _stateful_systemd_runner(unit_states=unit_states, unit_root=systemd_root, calls=calls)

    # Preview detects legacy timer & service as extra managed units.
    preview = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=systemd_root, confirm=False, run_cmd=runner
    )
    assert preview["checked"] is True
    assert set(retired_units) <= set(preview["extra_managed_units"])

    # Confirmed drift disables+stops, deletes, daemon-reloads, and verifies unload.
    applied = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=systemd_root, confirm=True, run_cmd=runner
    )
    assert applied["summary"]["ok"] is True, applied
    assert applied["apply_errors"] == []
    assert set(retired_units) == set(applied["applied"]["retired_units"])
    for unit in retired_units:
        assert not (systemd_root / unit).exists()
        assert ["systemctl", "disable", "--now", unit] in calls
    assert ["systemctl", "daemon-reload"] in calls
    assert any(cmd[:2] == ["systemctl", "show"] and cmd[-1] == "options-monitor-upgrade.timer" for cmd in calls)

    # Profile cleaned permanently; subsequent drift & bundle re-render never resurrect auto_upgrade.
    refreshed = json.loads((runtime / "service.profile.json").read_text(encoding="utf-8"))
    assert "auto_upgrade" not in refreshed
    assert not any("options-monitor-upgrade." in str(s.get("name") or "") for s in refreshed["services"])

    second = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=systemd_root, confirm=True, run_cmd=runner
    )
    assert second["summary"]["ok"] is True
    assert second["changed"] is False
    assert "options-monitor-upgrade.timer" not in second["expected_services"]

    rebuilt = render_service_bundle_from_profile(refreshed, provider="systemd", repo_root=repo, runtime_root=runtime)
    rebuilt_paths = {item["relative_path"] for item in rebuilt["files"]}
    assert "systemd/options-monitor-upgrade.timer" not in rebuilt_paths
    assert "systemd/options-monitor-upgrade.service" not in rebuilt_paths


def test_plan_b_cli_rejects_retired_auto_upgrade_commands_and_flags() -> None:
    from src.interfaces.cli.main import parse_args

    for retired_argv in (
        ["service", "auto-upgrade", "enable"],
        ["service", "auto-upgrade", "disable"],
        ["service", "render", "--target", "systemd", "--config-yaml", "/tmp/c.yaml", "--include-auto-upgrade"],
        ["update", "apply", "--auto"],
        ["update", "apply", "--cleanup-after-upgrade"],
    ):
        with pytest.raises(SystemExit):
            parse_args(retired_argv)

    # Retained explicit entrypoints still parse cleanly.
    check_args = parse_args(["update", "check"])
    assert check_args.update_command == "check"
    apply_args = parse_args(["update", "apply", "--confirm"])
    assert apply_args.update_command == "apply"
    assert apply_args.confirm is True


# ---------------------------------------------------------------------------
# P1-1: Prevent default in-place rollback (A -> B -> already_current -> rollback)
# ---------------------------------------------------------------------------


def test_p1_1_upgrade_a_to_b_then_already_current_then_default_rollback_returns_a(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_upgrade as su
    from src.application.service_upgrade import (
        load_upgrade_status,
        service_rollback,
        service_upgrade,
        write_upgrade_status,
    )

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {
            "ok": True,
            "status": "checked",
            "current_version": "1.0.1",
            "latest_version": "1.0.1",
            "release_tag": "v1.0.1",
            "upgrade_available": False,
        },
    )

    # Record verified transition 1.0.0 -> 1.0.1.
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "last_successful_transition": {
                "operation": "upgrade",
                "previous_version": "1.0.0",
                "current_version": "1.0.1",
            },
        },
    )

    # Running update apply against already-current 1.0.1 must NOT overwrite last_successful_transition.
    already = service_upgrade(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        target_version="1.0.1",
        confirm=True,
        restart_services=False,
        run_cmd=_fake_upgrade_release_runner(tags=("1.0.0", "1.0.1"), version="1.0.1"),
    )
    assert already["ok"] is True
    assert already["status"] == "already_current"

    persisted = load_upgrade_status(runtime_root=runtime)
    assert persisted is not None
    assert persisted["last_successful_transition"]["previous_version"] == "1.0.0"
    assert persisted["last_successful_transition"]["current_version"] == "1.0.1"

    # Default rollback MUST target 1.0.0 (NOT 1.0.1 in-place!).
    rb = service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is True
    assert rb["status"] == "rolled_back"
    assert rb["changed"] is True
    assert rb["target_version"] == "1.0.0"
    assert current.resolve() == env["v100"].resolve()


def test_p1_1_same_version_rollback_rejected_and_unverified_prior_fails_closed(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import service_rollback, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    # Explicit same-version rollback is rejected.
    same = service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.1",
        confirm=True,
        restart_services=False,
    )
    assert same["ok"] is False
    assert same["status"] == "rollback_target_is_current"
    assert same["changed"] is False

    # Unverified / already_current status without last_successful_transition fails closed.
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "already_current",
            "current_version": "1.0.1",
            "target_version": "1.0.1",
            "changed": False,
        },
    )
    missing = service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert missing["ok"] is False
    assert missing["status"] == "no_rollback_target"
    assert missing["changed"] is False
    assert any("--to-version" in item for item in missing.get("remediation") or [])


# ---------------------------------------------------------------------------
# P1-2: Partial config commit + restore failure must never be whitewashed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["upgrade", "rollback"])
def test_p1_2_write_a_succeeds_write_b_fails_restore_a_fails_never_whitewashed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    import src.application.service_upgrade as su

    monkeypatch.setenv("OM_SYSTEMD_UNIT_ROOT", str(tmp_path / "systemd"))
    env = _setup_two_releases(tmp_path, active="1.0.0" if mode == "upgrade" else "1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    cfg_a = runtime / "config.us.json"
    cfg_b = runtime / "config.hk.json"
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text("accounts: {}\nmarkets: {}\n", encoding="utf-8")
    cfg_a.write_text('{"file": "A", "ver": "old"}\n', encoding="utf-8")
    cfg_b.write_text('{"file": "B", "ver": "old"}\n', encoding="utf-8")
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us", "hk"],
                "config_paths": {"us": str(cfg_a), "hk": str(cfg_b)},
                "config_authoring": {
                    "source": "yaml",
                    "config_yaml": str(yaml_path),
                    "markets": ["us", "hk"],
                },
                "services": [],
            }
        ),
        encoding="utf-8",
    )

    real_write_private = su._write_private_bytes
    write_a_count = 0

    def _faulty_write(path: Path, data: bytes, *, mode: int = 0o600, suffix: str = ".tmp") -> None:
        nonlocal write_a_count
        if path == cfg_a:
            write_a_count += 1
            if write_a_count == 1:
                # First write (commit A) succeeds.
                return real_write_private(path, data, mode=mode, suffix=suffix)
            # Second write (restore A during compensation!) fails!
            raise OSError("disk full during config A restore")
        if path == cfg_b:
            # Commit B fails after A already committed!
            raise OSError("disk full during config B commit")
        return real_write_private(path, data, mode=mode, suffix=suffix)

    monkeypatch.setattr(su, "_write_private_bytes", _faulty_write)
    monkeypatch.setattr(su, "_restore_services_from_release", lambda **_kw: {"ok": True, "operations": [], "errors": []})
    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {
            "ok": True,
            "status": "checked",
            "current_version": "1.0.0",
            "latest_version": "1.0.1",
            "release_tag": "v1.0.1",
            "upgrade_available": True,
        },
    )
    monkeypatch.setattr(su, "_validate_v3_upgrade_target_generation", lambda *_a, **_kw: None)
    monkeypatch.setattr(su, "_ensure_release_runtime", lambda **_kw: {"ok": True, "status": "reused"})
    monkeypatch.setattr(su, "_validate_builtin_and_sdk_runtime", lambda **_kw: None)

    def _tail(command: list[str]):
        if command[:6] == ["./om", "config", "build", "--source", "yaml", "--market"]:
            Path(command[-1]).write_text(json.dumps({"file": command[6], "ver": "new"}) + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="built\n", stderr="")
        if command[:4] == ["./om", "config", "build-bot", "--source"]:
            Path(command[-1]).write_text('{"bot": true}\n', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="built\n", stderr="")
        return None

    runner = _fake_upgrade_release_runner(tags=("1.0.0", "1.0.1"), version="1.0.1", materialize=False, tail=_tail)
    if mode == "upgrade":
        out = su.service_upgrade(
            repo_root=current,
            runtime_root=runtime,
            releases_root=releases,
            target_version="1.0.1",
            confirm=True,
            restart_services=False,
            run_cmd=runner,
        )
        assert out["status"] != "upgrade_failed_rolled_back"
        assert out["rolled_back"] is False
    else:
        out = su.service_rollback(
            repo_root=current,
            runtime_root=runtime,
            releases_root=releases,
            to_version="1.0.0",
            confirm=True,
            restart_services=False,
            run_cmd=runner,
        )
        assert out["status"] != "rollback_failed_restored"
        assert out["restored_original"] is False

    assert out["ok"] is False
    assert out["compensation"]["ok"] is False
    assert out["compensation"]["config_restore"]["ok"] is False
    assert out["compensation"]["config_restore"]["errors"]
    assert any("disk full during config A restore" in e or "config.us.json" in e for e in out["compensation"]["config_restore"]["errors"])
    assert len(out["runtime_config_commit"].get("artifacts") or []) >= 1


# ---------------------------------------------------------------------------
# P1-3: Pending transition manifest & crash recovery across all boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "boundary",
    [
        "switching",
        "committing_before_a",
        "committing_after_a_before_b",
        "committed_pending_verify",
    ],
)
def test_p1_3_pending_manifest_blocks_reentry_and_explicit_rollback_recovers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    boundary: str,
) -> None:
    import src.application.service_cleanup as sc
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.0" if boundary == "switching" else "1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    cfg_a = runtime / "config.us.json"
    cfg_b = runtime / "config.hk.json"
    old_a = b'{"market": "us", "ver": "1.0.0"}\n'
    old_b = b'{"market": "hk", "ver": "1.0.0"}\n'
    new_a = b'{"market": "us", "ver": "1.0.1"}\n'
    new_b = b'{"market": "hk", "ver": "1.0.1"}\n'

    staging_root = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    backups = staging_root / "backups"
    backups.mkdir(parents=True)
    backup_a = backups / "0-config.us.json"
    backup_b = backups / "1-config.hk.json"
    backup_a.write_bytes(old_a)
    backup_b.write_bytes(old_b)
    sha_a = hashlib.sha256(old_a).hexdigest()
    sha_b = hashlib.sha256(old_b).hexdigest()

    committed: list[dict[str, Any]] = []
    if boundary == "switching":
        cfg_a.write_bytes(old_a)
        cfg_b.write_bytes(old_b)
        state = "switching"
    elif boundary == "committing_before_a":
        cfg_a.write_bytes(old_a)
        cfg_b.write_bytes(old_b)
        state = "committing"
    elif boundary == "committing_after_a_before_b":
        cfg_a.write_bytes(new_a)
        cfg_b.write_bytes(old_b)
        state = "committing"
        committed.append(
            {
                "kind": "runtime_config",
                "market": "us",
                "live_path": str(cfg_a),
                "existed_before": True,
                "live_mode": 0o600,
                "backup_path": str(backup_a),
                "backup_sha256": sha_a,
                "commit_state": "written",
            }
        )
    else:
        cfg_a.write_bytes(new_a)
        cfg_b.write_bytes(new_b)
        state = "committed_pending_verify"
        committed.extend(
            [
                {
                    "kind": "runtime_config",
                    "market": "us",
                    "live_path": str(cfg_a),
                    "existed_before": True,
                    "live_mode": 0o600,
                    "backup_path": str(backup_a),
                    "backup_sha256": sha_a,
                    "commit_state": "written",
                },
                {
                    "kind": "runtime_config",
                    "market": "hk",
                    "live_path": str(cfg_b),
                    "existed_before": True,
                    "live_mode": 0o600,
                    "backup_path": str(backup_b),
                    "backup_sha256": sha_b,
                    "commit_state": "written",
                },
            ]
        )

    manifest_path = staging_root / "manifest.json"
    manifest_payload = {
        "schema_version": 1,
        "operation": "upgrade",
        "state": state,
        "previous_version": "1.0.0",
        "target_version": "1.0.1",
        "previous_dir": str(env["v100"]),
        "target_dir": str(env["v101"]),
        "artifacts": [
            {"kind": "runtime_config", "market": "us", "live_path": str(cfg_a)},
            {"kind": "runtime_config", "market": "hk", "live_path": str(cfg_b)},
        ],
        "committed": committed,
    }
    manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

    # 1. Re-running service_upgrade MUST block and NOT overwrite or remove staging backups.
    up_out = su.service_upgrade(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        target_version="1.0.1",
        confirm=True,
        restart_services=False,
        run_cmd=_fake_upgrade_release_runner(tags=("1.0.0", "1.0.1"), version="1.0.1", materialize=False),
    )
    assert up_out["ok"] is False
    assert up_out["status"] == "pending_upgrade_recovery_required"
    assert up_out["changed"] is False
    assert backup_a.read_bytes() == old_a
    assert backup_b.read_bytes() == old_b

    # 2. service_cleanup MUST block while pending manifest exists.
    clean_out = sc.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        confirm=True,
    )
    assert clean_out["ok"] is False
    assert clean_out["status"] == "pending_upgrade_recovery_required"

    # 3. service_upgrade_verify MUST report pending recovery (ok=False).
    ver_out = su.service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert ver_out["ok"] is False
    assert ver_out["status"] == "attention_required"
    assert ver_out["pending_manifests"]

    # 4. Default (implicit) rollback MUST block.
    rb_default = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert rb_default["ok"] is False
    assert rb_default["status"] == "pending_upgrade_recovery_required"

    # 5. Explicit rollback to matching previous_version ("1.0.0") restores backups & resolves manifest.
    rb_recover = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb_recover["ok"] is True, rb_recover
    assert rb_recover["status"] == "rolled_back"
    assert current.resolve() == env["v100"].resolve()
    assert cfg_a.read_bytes() == old_a
    assert cfg_b.read_bytes() == old_b
    updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert updated_manifest["state"] == "restored"


# ---------------------------------------------------------------------------
# P1-4: Single source of truth for activation intent; never exempt failed
# ---------------------------------------------------------------------------


def test_p1_4_failed_and_disabled_failed_never_exempt_and_child_cannot_expand_snapshot(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift
    from src.application.service_upgrade import (
        ServiceTransitionError,
        _reconcile_services_from_current_release,
        capture_preserved_timer_activation_states,
    )

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()

    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us", "hk"])
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    # Explicit paused intent in service.profile.json (no expiry).
    profile["paused_units"] = ["options-monitor-tick-hk.timer"]
    (runtime / "service.profile.json").write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, systemd_root)

    unit_states = {
        "options-monitor-tick-hk.timer": {"UnitFileState": "disabled", "ActiveState": "inactive", "LoadState": "loaded"},
        "options-monitor-tick-us.timer": {"UnitFileState": "disabled", "ActiveState": "failed", "LoadState": "loaded"},
        "options-monitor-projection-verify.timer": {"UnitFileState": "enabled", "ActiveState": "failed", "LoadState": "loaded"},
    }
    runner = _stateful_systemd_runner(unit_states=unit_states, unit_root=systemd_root)

    # 1. Pre-switch snapshot captures ONLY valid explicitly paused timer; NEVER failed / disabled+failed.
    snapshot = capture_preserved_timer_activation_states(
        repo_root=repo,
        runtime_root=runtime,
        profile=profile,
        run_cmd=runner,
    )
    # Note: capture calls service_drift against default systemd root unless OM_SYSTEMD_UNIT_ROOT is set.
    # Let's verify service_drift directly with systemd_unit_root as well:
    drift = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=systemd_root,
        activation_policy="preserve-existing",
        preserved_activation_states={
            "options-monitor-tick-hk.timer": {"activation_state": "disabled", "active_state": "inactive"},
            "options-monitor-tick-us.timer": {"activation_state": "disabled", "active_state": "failed"},
            "options-monitor-projection-verify.timer": {"activation_state": "enabled", "active_state": "failed"},
        },
        confirm=False,
        run_cmd=runner,
    )
    assert drift["preserved_activation_units"] == ["options-monitor-tick-hk.timer"]
    assert "options-monitor-tick-us.timer" in drift["activation_drift_units"]
    assert "options-monitor-projection-verify.timer" in drift["activation_drift_units"]
    assert "options-monitor-tick-us.timer" in drift["activation_preservation_conflicts"]
    assert "options-monitor-projection-verify.timer" in drift["activation_preservation_conflicts"]
    assert drift["summary"]["ok"] is False
    assert isinstance(snapshot, dict)

    # 2. Child drift returning an extra timer outside parent's frozen snapshot is REJECTED fail-closed.
    frozen = {"options-monitor-tick-hk.timer": {"activation_state": "disabled", "active_state": "inactive"}}
    seen_commands: list[list[str]] = []

    def _rogue_child(command, **_kwargs):  # type: ignore[no-untyped-def]
        seen_commands.append(list(command))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "tool_name": "service.drift",
                    "ok": True,
                    "data": {
                        "checked": True,
                        "supported": True,
                        "summary": {"status": "ok", "ok": True},
                        "preserved_activation_units": [
                            "options-monitor-tick-hk.timer",
                            "options-monitor-newly-added.timer",
                        ],
                    },
                }
            ),
            stderr="",
        )

    with pytest.raises(ServiceTransitionError, match="absent from pre-switch snapshot"):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            run_cmd=_rogue_child,
        )
    assert "--preserved-activation-file" in seen_commands[0]


# ---------------------------------------------------------------------------
# P1-5: systemctl dual-axis readback & retired unit unload verification
# ---------------------------------------------------------------------------


def test_p1_5_systemctl_dual_axis_half_success_and_retired_still_loaded_fail_closed(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift

    # Case 1: enable --now exits 0, but readback shows enabled/inactive (half-success).
    repo1 = tmp_path / "r1"
    rt1 = tmp_path / "rt1"
    sd1 = tmp_path / "sd1"
    repo1.mkdir()
    rt1.mkdir()
    sd1.mkdir()
    bundle1 = _render_bundle(repo1, rt1, accounts=["lx"], markets=["us"])
    (rt1 / "service.profile.json").write_text(
        next(item["content"] for item in bundle1["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle1, sd1)
    states1 = {
        "options-monitor-tick-us.timer": {"UnitFileState": "disabled", "ActiveState": "inactive", "LoadState": "loaded"},
    }
    runner1 = _stateful_systemd_runner(
        unit_states=states1,
        unit_root=sd1,
        override_after_cmd={
            ("enable", "options-monitor-tick-us.timer"): {
                "UnitFileState": "enabled",
                "ActiveState": "inactive",
                "LoadState": "loaded",
            }
        },
    )
    out1 = service_drift(repo_root=repo1, runtime_root=rt1, systemd_unit_root=sd1, confirm=True, run_cmd=runner1)
    assert out1["summary"]["ok"] is False
    assert out1["changed"] is True
    assert any("options-monitor-tick-us.timer" in e and "active_state=inactive" in e for e in out1["apply_errors"])

    # Case 2: disable --now on retired timer exits 0, but readback shows disabled/active (half-success).
    repo2 = tmp_path / "r2"
    rt2 = tmp_path / "rt2"
    sd2 = tmp_path / "sd2"
    repo2.mkdir()
    rt2.mkdir()
    sd2.mkdir()
    bundle2 = _render_bundle(repo2, rt2, accounts=["lx"], markets=["us"])
    (rt2 / "service.profile.json").write_text(
        next(item["content"] for item in bundle2["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle2, sd2)
    retired_timer = "options-monitor-upgrade.timer"
    (sd2 / retired_timer).write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")
    states2 = {
        retired_timer: {"UnitFileState": "enabled", "ActiveState": "active", "LoadState": "loaded"},
    }
    runner2 = _stateful_systemd_runner(
        unit_states=states2,
        unit_root=sd2,
        override_after_cmd={
            ("disable", retired_timer): {
                "UnitFileState": "disabled",
                "ActiveState": "active",
                "LoadState": "loaded",
            }
        },
    )
    out2 = service_drift(repo_root=repo2, runtime_root=rt2, systemd_unit_root=sd2, confirm=True, run_cmd=runner2)
    assert out2["summary"]["ok"] is False
    assert out2["changed"] is True
    assert (sd2 / retired_timer).exists()  # Must NOT delete while still active!
    assert any(retired_timer in e and "active_state=active" in e for e in out2["apply_errors"])

    # Case 3: retired unit deleted & daemon-reload ran, but systemctl show still reports LoadState=loaded.
    repo3 = tmp_path / "r3"
    rt3 = tmp_path / "rt3"
    sd3 = tmp_path / "sd3"
    repo3.mkdir()
    rt3.mkdir()
    sd3.mkdir()
    bundle3 = _render_bundle(repo3, rt3, accounts=["lx"], markets=["us"])
    (rt3 / "service.profile.json").write_text(
        next(item["content"] for item in bundle3["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle3, sd3)
    (sd3 / retired_timer).write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")
    states3 = {
        retired_timer: {"UnitFileState": "enabled", "ActiveState": "active", "LoadState": "loaded"},
    }
    runner3 = _stateful_systemd_runner(
        unit_states=states3,
        unit_root=sd3,
        force_loaded_after_reload={retired_timer},
    )
    out3 = service_drift(repo_root=repo3, runtime_root=rt3, systemd_unit_root=sd3, confirm=True, run_cmd=runner3)
    assert out3["summary"]["ok"] is False
    assert any(retired_timer in e and "LoadState=loaded" in e for e in out3["apply_errors"])


# ---------------------------------------------------------------------------
# P1-6: Unified transition lock across all write entrypoints & anti-spoofing
# ---------------------------------------------------------------------------


def test_p1_6_unified_transition_lock_blocks_all_writers_and_rejects_spoofed_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.file_locks import (
        _TRANSITION_LOCK_RUNTIME_ENV,
        _TRANSITION_LOCK_TOKEN_ENV,
        service_transition_lock,
        transition_lock_child_env,
    )
    from src.application.plugins.market_opend.upgrade import run_upgrade as opend_run_upgrade
    from src.application.service_cleanup import service_cleanup
    from src.application.service_drift import service_drift
    from src.application.service_lifecycle import service_lifecycle
    from src.application.service_upgrade import service_rollback, service_upgrade

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"].resolve()
    current = env["current"]
    releases = env["releases"].resolve()
    systemd_root = (tmp_path / "systemd").resolve()
    systemd_root.mkdir()
    bundle = _render_bundle(env["v101"].resolve(), runtime, accounts=["lx"], markets=["us"])
    (runtime / "config.yaml").write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    (runtime / "config.us.json").write_text(
        json.dumps({"accounts": ["lx"], "symbols": [{"symbol": "NVDA"}]}),
        encoding="utf-8",
    )
    (runtime / "service.profile.json").write_text(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle, systemd_root)

    def _lifecycle_runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        cmd = [str(p) for p in command]
        if cmd[:2] == ["systemctl", "show"]:
            unit = cmd[2]
            unit_file = systemd_root / unit
            loaded = "loaded" if unit_file.exists() else "not-found"
            env_val = (
                " ".join(
                    line.split("=", 1)[1]
                    for line in unit_file.read_text(encoding="utf-8").splitlines()
                    if line.startswith("Environment=")
                )
                if unit_file.exists()
                else ""
            )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    f"LoadState={loaded}\nActiveState=active\nSubState=waiting\n"
                    f"UnitFileState=enabled\nFragmentPath={unit_file}\nEnvironment={env_val}\n"
                ),
                stderr="",
            )
        return _fake_systemd_query_runner()(cmd, **_kwargs)

    lifecycle_preview = service_lifecycle(
        "stop",
        repo_root=env["v101"].resolve(),
        runtime_root=runtime,
        target="systemd",
        unit_root=systemd_root,
        system="Linux",
        confirm=False,
        run_cmd=_lifecycle_runner,
    )
    assert lifecycle_preview["ok"] is True
    lifecycle_token = lifecycle_preview["preview_sha256"]

    locked = threading.Event()
    release_lock = threading.Event()
    child_env_holder: dict[str, str] = {}

    def _hold_lock() -> None:
        with service_transition_lock(runtime, busy_message="holder busy"):
            child_env_holder.update(transition_lock_child_env(runtime))
            locked.set()
            assert release_lock.wait(15)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_hold_lock)
        try:
            assert locked.wait(15)

            # 1. service_drift(confirm=True) blocked
            d_out = service_drift(
                repo_root=current,
                runtime_root=runtime,
                systemd_unit_root=systemd_root,
                confirm=True,
                run_cmd=_fake_systemd_query_runner(),
            )
            assert d_out["ok"] is False
            assert d_out["status"] == "upgrade_locked"

            # 2. service_lifecycle(confirm=True) blocked with RESOURCE_BUSY
            with pytest.raises(AgentToolError) as lifecycle_exc:
                service_lifecycle(
                    "stop",
                    repo_root=env["v101"].resolve(),
                    runtime_root=runtime,
                    target="systemd",
                    unit_root=systemd_root,
                    system="Linux",
                    confirm=True,
                    expected_preview_sha256=lifecycle_token,
                    run_cmd=_lifecycle_runner,
                )
            assert lifecycle_exc.value.code == "SERVICE_BUSY"

            # 3. service_cleanup(confirm=True) blocked
            c_out = service_cleanup(
                repo_root=current,
                releases_root=releases,
                runtime_root=runtime,
                confirm=True,
            )
            assert c_out["ok"] is False
            assert c_out["status"] == "upgrade_locked"

            # 4. service_upgrade(confirm=True) blocked
            u_out = service_upgrade(
                repo_root=current,
                runtime_root=runtime,
                releases_root=releases,
                target_version="1.0.2",
                confirm=True,
                restart_services=False,
            )
            assert u_out["ok"] is False
            assert "upgrade lock" in str(u_out.get("error") or "")

            # 5. service_rollback(confirm=True) blocked
            r_out = service_rollback(
                repo_root=current,
                runtime_root=runtime,
                releases_root=releases,
                to_version="1.0.0",
                confirm=True,
                restart_services=False,
            )
            assert r_out["ok"] is False
            assert "upgrade lock" in str(r_out.get("error") or "")

            # 6. OpenD run_upgrade(confirm=True) blocked with zero-side-effect retryable receipt
            monkeypatch.setattr("src.application.plugins.market_opend.upgrade._maintenance_window", lambda: True)
            o_out = opend_run_upgrade(
                units=["options-monitor-opend-us.service"],
                runtime_root=runtime,
                confirm=True,
            )
            assert o_out["status"] == "blocked"
            assert o_out["blocked_reason"] == "upgrade_lock_busy"
            assert o_out["side_effects_started"] is False
            assert o_out["retryable_in_window"] is True

            # 7. Spoofed env token MUST be rejected while lock is held!
            monkeypatch.setenv(_TRANSITION_LOCK_TOKEN_ENV, "forged-token-0000")
            monkeypatch.setenv(_TRANSITION_LOCK_RUNTIME_ENV, str(runtime))
            with pytest.raises(AgentToolError) as exc_info:
                with service_transition_lock(runtime):
                    pass
            assert exc_info.value.code == "RESOURCE_BUSY"

            # 8. Same-process sibling thread CANNOT bypass via env vars (must be a separate child PID).
            monkeypatch.setenv(_TRANSITION_LOCK_TOKEN_ENV, child_env_holder[_TRANSITION_LOCK_TOKEN_ENV])
            monkeypatch.setenv(_TRANSITION_LOCK_RUNTIME_ENV, child_env_holder[_TRANSITION_LOCK_RUNTIME_ENV])
            with pytest.raises(AgentToolError) as same_pid_exc:
                with service_transition_lock(runtime):
                    pass
            assert same_pid_exc.value.code == "RESOURCE_BUSY"

            # 8b. Real child subprocess WITH parent-to-child token + live flock IS accepted!
            child_env = {**os.environ, **child_env_holder}
            child_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; "
                        "from src.application.file_locks import service_transition_lock; "
                        f"ctx = service_transition_lock(Path({str(runtime)!r})); "
                        "ctx.__enter__(); ctx.__exit__(None, None, None)"
                    ),
                ],
                cwd=Path(__file__).resolve().parents[1],
                env=child_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert child_proc.returncode == 0, child_proc.stderr
        finally:
            release_lock.set()
            fut.result(timeout=15)

    # 9. After parent releases lock, stale token cannot bypass acquisition (re-acquires real lock cleanly).
    monkeypatch.setenv(_TRANSITION_LOCK_TOKEN_ENV, child_env_holder[_TRANSITION_LOCK_TOKEN_ENV])
    monkeypatch.setenv(_TRANSITION_LOCK_RUNTIME_ENV, child_env_holder[_TRANSITION_LOCK_RUNTIME_ENV])
    with service_transition_lock(runtime):
        pass


# ---------------------------------------------------------------------------
# P2-1: update verify rejects empty/missing health & intermediate states
# ---------------------------------------------------------------------------


def test_p2_1_verify_rejects_empty_reconcile_missing_health_and_intermediate_states(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import (
        _parse_drift_response,
        _service_reconcile_failed,
        service_upgrade_verify,
        write_upgrade_status,
    )

    # 1. Empty data={} or missing checked/supported/summary.ok rejected fail-closed.
    assert _parse_drift_response(json.dumps({"tool_name": "service.drift", "ok": True, "data": {}})) is None
    assert _service_reconcile_failed({}) is True
    assert _service_reconcile_failed({"summary": {"ok": True}}) is True
    assert _service_reconcile_failed({"checked": True, "supported": False, "summary": {"ok": True}}) is True
    assert _service_reconcile_failed({"checked": True, "supported": True, "summary": {"ok": True}}) is False

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    # Unmanaged deployment (no service.profile.json): clearly reported as not_deployed.
    unmanaged = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert unmanaged["services"]["status"] == "not_deployed"
    assert unmanaged["services"]["ok"] is True

    # Managed deployment (service.profile.json present) with no upgrade_status -> insufficient_evidence!
    (runtime / "service.profile.json").write_text(
        json.dumps({"service_provider": "systemd", "repo_root": str(current)}),
        encoding="utf-8",
    )
    managed_no_health = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert managed_no_health["ok"] is False
    assert managed_no_health["status"] == "attention_required"
    assert managed_no_health["services"]["status"] == "insufficient_evidence"
    assert managed_no_health["services"]["ok"] is False

    # Intermediate status (runtime_preparing) -> rejected!
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "runtime_preparing",
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "service_health": {"ok": True, "status": "ok", "checked": 1, "active": 1, "failed": 0},
        },
    )
    intermediate = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert intermediate["ok"] is False
    assert intermediate["status"] == "attention_required"


# ---------------------------------------------------------------------------
# P2-2: Quality timer alert granularity & empty services: [] guard
# ---------------------------------------------------------------------------


def test_p2_2_quality_timer_alerts_and_empty_services_profile_guard(
    tmp_path: Path,
) -> None:
    from src.application.incidents import _HIGH_ERROR_CODES
    from src.application.quality.runtime_checks import build_runtime_checks
    from src.application.service_drift import service_drift

    assert "TIMER_FAILED" in _HIGH_ERROR_CODES

    def _run_timer_check(profile: dict[str, Any]) -> dict[str, Any]:
        checks = build_runtime_checks(
            runtime_statuses=[{"service_profile": profile}],
            observed_at_utc="2026-07-01T12:00:00Z",
            now=datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("UTC")),
        )
        return next(c for c in checks if c["check_id"] == "RT-OM-003")

    # 1. enabled/activating -> TIMER_TRANSITIONING (NOT TIMER_INACTIVE)
    c_trans = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": False,
            "services": [
                {
                    "name": "options-monitor-tick-us.timer",
                    "active_state": "activating",
                    "unit_file_state": "enabled",
                    "timer_state": "transient",
                    "ok": False,
                },
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_trans["reason_code"] == "TIMER_TRANSITIONING"

    # 2. disabled/active -> TIMER_INTENT_CONFLICT (NOT TIMERS_ACTIVE)
    c_conflict = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": False,
            "services": [
                {
                    "name": "options-monitor-tick-us.timer",
                    "active_state": "active",
                    "unit_file_state": "disabled",
                    "timer_state": "intent_conflict",
                    "ok": False,
                },
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_conflict["reason_code"] == "TIMER_INTENT_CONFLICT"

    # 3. failed -> TIMER_FAILED
    c_failed = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": False,
            "services": [
                {
                    "name": "options-monitor-tick-us.timer",
                    "active_state": "failed",
                    "unit_file_state": "enabled",
                    "timer_state": "failed",
                    "ok": False,
                },
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_failed["reason_code"] == "TIMER_FAILED"

    # 4. explicit paused_units -> TIMER_PAUSED (NOT TIMER_INACTIVE)
    c_paused = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": ["options-monitor-tick-us.timer"],
            "has_retired_auto_upgrade": False,
            "services": [
                {
                    "name": "options-monitor-tick-us.timer",
                    "active_state": "inactive",
                    "unit_file_state": "disabled",
                    "timer_state": "inactive",
                    "ok": False,
                },
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_paused["reason_code"] == "TIMER_PAUSED"

    # 5. unobserved -> TIMER_STATUS_UNAVAILABLE
    c_unobs = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": False,
            "services": [
                {
                    "name": "options-monitor-tick-us.timer",
                    "active_state": "unknown",
                    "unit_file_state": "unknown",
                    "timer_state": "unobserved",
                    "ok": False,
                },
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_unobs["reason_code"] == "TIMER_STATUS_UNAVAILABLE"

    # 6. Retired auto-upgrade timer present -> TIMER_INTENT_CONFLICT
    c_retired = _run_timer_check(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": True,
            "services": [
                {"name": "options-monitor-tick-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_retired["reason_code"] == "TIMER_INTENT_CONFLICT"

    # 7. service_drift does NOT silently skip empty services: [] when markets are declared.
    repo = tmp_path / "repo"
    runtime = tmp_path / "rt"
    sd = tmp_path / "sd"
    repo.mkdir()
    runtime.mkdir()
    sd.mkdir()
    (runtime / "service.profile.json").write_text(
        json.dumps({"service_provider": "systemd", "markets": ["us"], "services": []}),
        encoding="utf-8",
    )
    drift = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=sd, confirm=False, run_cmd=_fake_systemd_query_runner()
    )
    assert drift["summary"]["status"] != "skipped"
    assert drift["summary"]["ok"] is False
    assert "options-monitor-tick-us.timer" in drift["missing_profile_units"]


# ---------------------------------------------------------------------------
# P2-3: OpenD zero-side-effect lock-busy retry & decoupled delivery
# ---------------------------------------------------------------------------


def test_p2_3_opend_zero_side_effect_lock_busy_retry_and_delivery_decoupling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.opend_upgrade_receipt as receipt_mod

    sunday_window = datetime(2026, 7, 5, 10, 5, tzinfo=ZoneInfo("Asia/Shanghai"))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return sunday_window if tz is not None else sunday_window.replace(tzinfo=None)

    monkeypatch.setattr(receipt_mod, "datetime", _FakeDatetime)
    runtime = tmp_path / "rt"
    runtime.mkdir()
    units = ["options-monitor-opend-us.service"]

    execute_calls = 0
    deliver_calls = 0

    def _fake_execute(u: list[str], rt: Path, confirm: bool) -> dict[str, Any]:
        nonlocal execute_calls
        execute_calls += 1
        if execute_calls == 1:
            return {
                "units": u,
                "status": "blocked",
                "blocked_reason": "upgrade_lock_busy",
                "side_effects_started": False,
                "retryable_in_window": True,
                "detail": "another upgrade is active",
            }
        return {
            "units": u,
            "status": "upgraded",
            "side_effects_started": True,
            "retryable_in_window": False,
            "detail": "upgraded to 9.9.9",
        }

    def _fake_deliver(*_args, **_kwargs):
        nonlocal deliver_calls
        deliver_calls += 1
        if deliver_calls == 2:
            return {"status": "failed", "error_code": "TIMEOUT", "ambiguous_send": False}
        return {"status": "delivered", "message_id": f"m-{deliver_calls}", "ambiguous_send": False}

    monkeypatch.setattr(receipt_mod, "_execute", _fake_execute)
    monkeypatch.setattr(receipt_mod, "deliver_report", _fake_deliver)

    # Attempt 1: lock busy (zero side effects) -> retryable_in_window=True.
    r1 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=runtime, units=units, confirm=True, send_receipt=True
    )
    assert r1["status"] == "blocked"
    assert r1["attempt"] == 1
    assert execute_calls == 1
    assert deliver_calls == 1

    # Attempt 2 (same day, same window): retries execution (attempt=2), delivery fails cleanly.
    r2 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=runtime, units=units, confirm=True, send_receipt=True
    )
    assert r2["status"] == "upgraded"
    assert r2["attempt"] == 2
    assert r2["delivery"]["status"] == "failed"
    assert execute_calls == 2
    assert deliver_calls == 2

    # Attempt 3: execution is ALREADY finalized -> retries delivery ONLY (execute_calls stays 2!).
    r3 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=runtime, units=units, confirm=True, send_receipt=True
    )
    assert r3["status"] == "upgraded"
    assert r3["delivery"]["status"] == "delivered"
    assert execute_calls == 2
    assert deliver_calls == 3

    # Separate runtime: side-effecting failure MUST NOT blindly retry in the same window.
    rt_fail = tmp_path / "rt_fail"
    rt_fail.mkdir()
    fail_exec = 0

    def _fail_after_side_effect(u: list[str], rt: Path, confirm: bool) -> dict[str, Any]:
        nonlocal fail_exec
        fail_exec += 1
        return {
            "units": u,
            "status": "upgrade_failed",
            "side_effects_started": True,
            "retryable_in_window": False,
            "detail": "rolled back after verify failed",
        }

    monkeypatch.setattr(receipt_mod, "_execute", _fail_after_side_effect)
    monkeypatch.setattr(
        receipt_mod,
        "deliver_report",
        lambda *_a, **_kw: {"status": "failed", "error_code": "AMBIGUOUS", "ambiguous_send": True},
    )
    f1 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=rt_fail, units=units, confirm=True, send_receipt=True
    )
    assert f1["status"] == "upgrade_failed"
    assert f1["delivery"]["ambiguous_send"] is True
    # Second call must NOT re-execute AND must NOT double-send ambiguous delivery.
    f2 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=rt_fail, units=units, confirm=True, send_receipt=True
    )
    assert f2["status"] == "upgrade_failed"
    assert fail_exec == 1


# ---------------------------------------------------------------------------
# P2-4: Dead code removed while preserving L006 & external OpenD protections
# ---------------------------------------------------------------------------


def test_p2_4_dead_code_removed_and_l006_and_external_opend_preserved(tmp_path: Path) -> None:
    import src.application.service_drift as sd
    import src.application.service_upgrade as su

    # Dead code / retired symbols removed:
    assert not hasattr(sd, "set_service_auto_upgrade")
    assert not hasattr(su, "_restart_services_from_profile")

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()
    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    profile["external_opend_units"] = ["options-monitor-opend-us.service"]
    (runtime / "service.profile.json").write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, systemd_root)
    (systemd_root / "options-monitor-opend-us.service").write_text("[Unit]\nDescription=External\n", encoding="utf-8")

    drift = sd.service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=systemd_root,
        confirm=False,
        run_cmd=_fake_systemd_query_runner(),
    )
    for dead_key in (
        "execution_states",
        "execution_drift_units",
        "execution_drift_count",
        "manual_restart_failed_oneshot",
    ):
        assert dead_key not in drift
        assert dead_key not in drift["summary"]

    # External OpenD ownership protection preserved:
    assert "options-monitor-opend-us.service" in drift["external_opend_units"]
    assert "options-monitor-opend-us.service" not in drift["extra_installed_units"]
    assert "options-monitor-opend-us.service" not in drift["extra_managed_units"]

    # L006 generation checks & historical rollback validation preserved:
    assert callable(getattr(su, "_validate_v3_upgrade_target_generation", None))
    assert callable(getattr(su, "_validate_historical_rollback_target", None))
    bad_dir = tmp_path / "bad_release"
    bad_dir.mkdir()
    with pytest.raises(su.ServiceTransitionError):
        su._validate_v3_upgrade_target_generation(bad_dir)
    with pytest.raises(su.ServiceTransitionError):
        su._validate_historical_rollback_target(
            target_dir=bad_dir, confirm=False, run_cmd=subprocess.run, operations=[]
        )


# ---------------------------------------------------------------------------
# R1-01 .. R1-18: Independent Astra R1 Remediation Counterexample Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_existed_before",
        "non_list_committed",
        "contradictory_target_version",
        "missing_backup_sha256",
        "mismatched_backup_sha256",
    ],
)
def test_r1_01_malformed_pending_manifest_fails_closed_without_mutating_live_or_symlink(
    tmp_path: Path,
    corruption: str,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    live_cfg = runtime / "config.us.json"
    live_bytes = b'{"market": "us", "ver": "1.0.1-live"}\n'
    old_bytes = b'{"market": "us", "ver": "1.0.0-backup"}\n'
    live_cfg.write_bytes(live_bytes)

    staging_root = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    backups = staging_root / "backups"
    backups.mkdir(parents=True)
    backup_cfg = backups / "0-config.us.json"
    backup_cfg.write_bytes(old_bytes)
    valid_sha = hashlib.sha256(old_bytes).hexdigest()

    item: dict[str, Any] = {
        "kind": "runtime_config",
        "market": "us",
        "live_path": str(live_cfg),
        "existed_before": True,
        "live_mode": 0o600,
        "backup_path": str(backup_cfg),
        "backup_sha256": valid_sha,
        "commit_state": "written",
    }
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "operation": "upgrade",
        "state": "committed_pending_verify",
        "previous_version": "1.0.0",
        "target_version": "1.0.1",
        "previous_dir": str(env["v100"]),
        "target_dir": str(env["v101"]),
        "committed": [item],
    }
    if corruption == "missing_existed_before":
        item.pop("existed_before")
    elif corruption == "non_list_committed":
        manifest["committed"] = str(live_cfg)
    elif corruption == "contradictory_target_version":
        manifest["target_version"] = "9.9.9"
    elif corruption == "missing_backup_sha256":
        item.pop("backup_sha256")
    elif corruption == "mismatched_backup_sha256":
        item["backup_sha256"] = "0" * 64

    manifest_path = staging_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    rb = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "pending_manifest_invalid"
    assert rb["changed"] is False
    # Zero mutation on live config, symlink, or backup!
    assert live_cfg.exists() and live_cfg.read_bytes() == live_bytes
    assert current.resolve() == env["v101"].resolve()
    assert backup_cfg.read_bytes() == old_bytes
    verify = su.service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert verify["ok"] is False
    assert len(verify["pending_manifests"]) == 1


def test_r1_02_legacy_v46127_settled_committed_manifest_allowed_while_partial_blocks(
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    live_cfg = runtime / "config.us.json"
    live_cfg.write_text('{"market": "us"}\n', encoding="utf-8")
    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    backups = staging / "backups"
    backups.mkdir(parents=True)
    backup_cfg = backups / "0-config.us.json"
    backup_cfg.write_text('{"market": "us", "old": true}\n', encoding="utf-8")

    # Authentic v4.6.127 committed manifest (no operation/previous_version/target_version, always includes artifacts).
    legacy_manifest = {
        "schema_version": 1,
        "state": "committed",
        "artifacts": [
            {
                "kind": "runtime_config",
                "market": "us",
                "live_path": str(live_cfg),
            }
        ],
        "committed": [
            {
                "kind": "runtime_config",
                "market": "us",
                "live_path": str(live_cfg),
                "existed_before": True,
                "live_mode": 0o600,
                "backup_path": str(backup_cfg),
            }
        ],
    }
    manifest_path = staging / "manifest.json"
    manifest_path.write_text(json.dumps(legacy_manifest, indent=2) + "\n", encoding="utf-8")

    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"]) == []
    verify = su.service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert not verify.get("pending_manifests")

    clean = sc.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        confirm=True,
    )
    assert clean["status"] != "pending_upgrade_recovery_required"

    # Uncorroborated (active release does NOT match manifest target 1.0.1) MUST still block!
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v100"])) == 1

    # Partial/corrupt legacy committed manifest (live file missing) MUST still block!
    live_cfg.unlink()
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"])) == 1


def test_r1_03_legacy_controller_holding_guard_refused_before_symlink_switch(
    tmp_path: Path,
) -> None:
    import argparse
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.file_locks import service_transition_lock, transition_lock_child_env
    from src.interfaces.cli.config_ops import _guard_legacy_upgrade_controller_staging, handle_config_command

    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    staging_dir = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    staging_dir.mkdir(parents=True)
    yaml_cfg = runtime / "config.yaml"
    yaml_cfg.write_text("accounts: {}\nmarkets: {}\n", encoding="utf-8")
    out_us = staging_dir / "config.us.json"
    out_bot = staging_dir / "config.bot.json"
    guard = runtime / "locks" / "upgrade.lock.guard"
    guard.parent.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parents[1]

    # Spawn a real external subprocess mimicking old v4.6.127 holding upgrade.lock.guard without Plan B owner/token.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from src.application.file_locks import single_instance_lock; "
                f"ctx = single_instance_lock(Path({str(guard)!r}), busy_message='legacy holder'); "
                "ctx.__enter__(); print('LOCKED', flush=True); sys.stdin.readline(); ctx.__exit__(None, None, None)"
            ),
        ],
        cwd=repo_root,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline().strip()
        assert line == "LOCKED", holder.stderr.read() if holder.stderr else ""

        for cmd_name, output_path in (("build", out_us), ("build-bot", out_bot)):
            ns = argparse.Namespace(
                config_command=cmd_name,
                source="yaml",
                market="us",
                config_yaml=str(yaml_cfg),
                output=str(output_path),
                confirm=True,
                runtime_root=str(runtime),
            )
            with pytest.raises(AgentToolError) as exc_info:
                handle_config_command(ns)
            assert exc_info.value.code == "RESOURCE_BUSY"
            assert "cross_boundary_upgrade_controller_required" in exc_info.value.message
            assert not output_path.exists()
    finally:
        if holder.stdin is not None and holder.poll() is None:
            try:
                holder.stdin.write("\n")
                holder.stdin.flush()
            except BrokenPipeError:
                pass
        holder.wait(timeout=15)

    # Plan B controller holding service_transition_lock + passing child env MUST allow child staging!
    with service_transition_lock(runtime):
        child_env = {**os.environ, **transition_lock_child_env(runtime)}
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from src.interfaces.cli.config_ops import _guard_legacy_upgrade_controller_staging; "
                    f"_guard_legacy_upgrade_controller_staging(Path({str(out_us)!r}))"
                ),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    # Non-staging path never raises even when unlocked.
    _guard_legacy_upgrade_controller_staging(runtime / "config.us.json")


def test_r1_04_om_root_upgrade_minimal_retire_allowlist_and_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import importlib.util
    import stat

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "om_root_upgrade.py"
    spec = importlib.util.spec_from_file_location("om_root_upgrade_r1_04", script_path)
    assert spec is not None and spec.loader is not None
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)

    units = tmp_path / "systemd"
    units.mkdir()
    releases = tmp_path / "releases"
    v_from = releases / "4.6.127"
    v_to = releases / "4.6.128"
    v_from.mkdir(parents=True)
    v_to.mkdir(parents=True)
    (v_from / "VERSION").write_text("4.6.127\n", encoding="utf-8")
    (v_to / "VERSION").write_text("4.6.128\n", encoding="utf-8")
    live = tmp_path / "current"
    live.symlink_to(v_from, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    profile_bytes = json.dumps(
        {
            "deploy_user": "liuxie",
            "service_provider": "systemd",
            "external_opend_units": sorted(entry.OPEN_D),
            "restart": {"command_prefix": ["sudo", "-n", "systemctl"], "services": ["options-monitor-trade-intake.service"]},
        }
    ).encode()
    profile_path = runtime / "service.profile.json"
    profile_path.write_bytes(profile_bytes)

    retired_timer = units / "options-monitor-upgrade.timer"
    retired_svc = units / "options-monitor-upgrade.service"
    retired_timer.write_bytes(b"[Unit]\nDescription=Retired timer\n")
    retired_svc.write_bytes(b"[Unit]\nDescription=Retired svc\n")
    sha_timer = entry.digest(retired_timer.read_bytes())
    sha_svc = entry.digest(retired_svc.read_bytes())

    monkeypatch.setattr(entry, "UNITS", units)
    monkeypatch.setattr(entry, "LIVE", live)
    monkeypatch.setattr(entry, "RELEASES", releases)
    monkeypatch.setattr(entry, "RUNTIME", runtime)
    monkeypatch.setattr(entry, "PROFILE", profile_path)

    def _fake_safe_root(path: Path, kind):
        meta = path.lstat()
        assert kind(meta.st_mode)
        return meta

    monkeypatch.setattr(entry, "safe_root_path", _fake_safe_root)

    def _fake_preview(release: Path, _account, *, allow_retired_auto_upgrade: bool = False):
        if release == v_from:
            return (set(), set())
        assert allow_retired_auto_upgrade is True
        return (set(), set(), {"options-monitor-upgrade.timer", "options-monitor-upgrade.service"})

    monkeypatch.setattr(entry, "read_preview", _fake_preview)
    monkeypatch.setattr(
        entry.subprocess,
        "check_output",
        lambda cmd, **_kw: f"Id={cmd[-1]}\nNames={cmd[-1]}\nConflicts=\nPropagatesStopTo=\n",
    )

    plan_path = tmp_path / "plan.json"
    plan_payload = {
        "from": "4.6.127",
        "to": "4.6.128",
        "profile_sha256": entry.digest(profile_bytes),
        "files": {},
        "retire": {
            "options-monitor-upgrade.timer": sha_timer,
            "options-monitor-upgrade.service": sha_svc,
        },
    }
    plan_path.write_text(json.dumps(plan_payload), encoding="utf-8")
    plan_path.chmod(0o600)

    actual, target, parsed_plan, restarts = entry.read_plan(plan_path, object())
    assert actual == v_from and target == v_to
    assert parsed_plan["retire"] == plan_payload["retire"]
    assert "options-monitor-trade-intake.service" in restarts

    ran_cmds: list[list[str]] = []
    monkeypatch.setattr(
        entry.subprocess,
        "run",
        lambda cmd, **_kw: ran_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    # Approved retire operations execute cleanly even with files == {}.
    entry.handle(["-n", "systemctl", "disable", "--now", "options-monitor-upgrade.timer"], "", {}, restarts, retire=parsed_plan["retire"])
    entry.handle(["-n", "rm", "--", str(retired_timer)], "", {}, restarts, retire=parsed_plan["retire"])
    entry.handle(["-n", "systemctl", "daemon-reload"], "", {}, restarts, retire=parsed_plan["retire"])
    assert not retired_timer.exists()
    assert [entry.SYSTEMCTL, "disable", "--now", "options-monitor-upgrade.timer"] in ran_cmds
    assert [entry.SYSTEMCTL, "daemon-reload"] in ran_cmds

    # Out-of-scope retire unit or rm target MUST be rejected!
    with pytest.raises(ValueError, match="out of scope|unsupported|outside"):
        entry.handle(["-n", "rm", "--", str(units / "options-monitor-tick-us.timer")], "", {}, restarts, retire=parsed_plan["retire"])
    with pytest.raises(ValueError, match="complete retired auto-upgrade pair"):
        entry.handle(["-n", "systemctl", "daemon-reload"], "", {}, restarts, retire={"options-monitor-tick-us.timer": sha_timer})
    bad_plan = {**plan_payload, "retire": {"options-monitor-opend-lx.service": sha_timer}}
    bad_path = tmp_path / "bad-plan.json"
    bad_path.write_text(json.dumps(bad_plan), encoding="utf-8")
    bad_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    with pytest.raises(ValueError, match="complete retired auto-upgrade pair"):
        entry.read_plan(bad_path, object())


def test_r1_05_manifest_remains_pending_on_rollback_health_failure_and_upgrade_status_write_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_upgrade as su

    # Part A: Rollback recovery where backup restore succeeds, then service health fails -> manifest stays pending!
    env = _setup_two_releases(tmp_path / "a", active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    cfg_a = runtime / "config.us.json"
    old_a = b'{"market": "us", "ver": "1.0.0"}\n'
    new_a = b'{"market": "us", "ver": "1.0.1"}\n'
    cfg_a.write_bytes(new_a)
    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    backups = staging / "backups"
    backups.mkdir(parents=True)
    backup_a = backups / "0-config.us.json"
    backup_a.write_bytes(old_a)
    manifest_path = staging / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation": "upgrade",
                "state": "committed_pending_verify",
                "previous_version": "1.0.0",
                "target_version": "1.0.1",
                "previous_dir": str(env["v100"]),
                "target_dir": str(env["v101"]),
                "committed": [
                    {
                        "kind": "runtime_config",
                        "market": "us",
                        "live_path": str(cfg_a),
                        "existed_before": True,
                        "live_mode": 0o600,
                        "backup_path": str(backup_a),
                        "backup_sha256": hashlib.sha256(old_a).hexdigest(),
                        "commit_state": "written",
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "restart": {"command_prefix": ["systemctl"], "services": ["options-monitor-trade-intake.service"]},
                "services": [{"name": "options-monitor-trade-intake.service"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        su,
        "_reconcile_services_from_current_release",
        lambda **_kw: {"ok": True, "checked": True, "supported": True, "summary": {"ok": True}},
    )
    monkeypatch.setattr(
        su,
        "_restart_services_from_loaded_profile",
        lambda **_kw: {"ok": True, "failed_services": [], "restarted": ["options-monitor-trade-intake.service"]},
    )
    monkeypatch.setattr(
        su,
        "_post_upgrade_service_health",
        lambda **_kw: {"ok": False, "status": "degraded", "failed_services": ["options-monitor-trade-intake.service"], "checks": [{"service": "options-monitor-trade-intake.service", "ok": False}]},
    )

    rb = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.0",
        confirm=True,
        restart_services=True,
    )
    assert rb["ok"] is False
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "committed_pending_verify"

    # Part B: Upgrade where write_upgrade_status fails on final "upgraded" write -> manifest stays committed_pending_verify!
    env2 = _setup_two_releases(tmp_path / "b", active="1.0.0")
    rt2 = env2["runtime"]
    cur2 = env2["current"]
    rel2 = env2["releases"]
    cfg2 = rt2 / "config.us.json"
    cfg2.write_text('{"market": "us", "ver": "1.0.0"}\n', encoding="utf-8")
    yaml2 = rt2 / "config.yaml"
    yaml2.write_text("accounts: {}\nmarkets: {}\n", encoding="utf-8")
    (rt2 / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us"],
                "config_paths": {"us": str(cfg2)},
                "config_authoring": {"source": "yaml", "config_yaml": str(yaml2), "markets": ["us"]},
                "services": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {"ok": True, "latest_version": "1.0.1", "current_version": "1.0.0", "upgrade_available": True},
    )
    monkeypatch.setattr(su, "_validate_v3_upgrade_target_generation", lambda *_a, **_kw: None)
    monkeypatch.setattr(su, "_ensure_release_runtime", lambda **_kw: {"ok": True, "status": "reused"})
    monkeypatch.setattr(su, "_validate_builtin_and_sdk_runtime", lambda **_kw: None)
    monkeypatch.setattr(su, "_validate_committed_runtime_configs", lambda **_kw: [])

    real_write_status = su.write_upgrade_status

    def _fail_upgraded_status(**kwargs):
        if kwargs["payload"].get("status") == "upgraded":
            raise OSError("synthetic status write failure")
        return real_write_status(**kwargs)

    monkeypatch.setattr(su, "write_upgrade_status", _fail_upgraded_status)

    def _tail(command: list[str]):
        if command[:6] == ["./om", "config", "build", "--source", "yaml", "--market"]:
            Path(command[-1]).write_text('{"market": "us", "ver": "1.0.1"}\n', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        if command[:4] == ["./om", "config", "build-bot", "--source"]:
            Path(command[-1]).write_text('{"bot": true}\n', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        return None

    with pytest.raises(OSError, match="synthetic status write failure"):
        su.service_upgrade(
            repo_root=cur2,
            runtime_root=rt2,
            releases_root=rel2,
            target_version="1.0.1",
            confirm=True,
            restart_services=False,
            run_cmd=_fake_upgrade_release_runner(tags=("1.0.0", "1.0.1"), version="1.0.1", materialize=False, tail=_tail),
        )
    m2 = rt2 / "upgrade_staging" / "1.0.0-to-1.0.1" / "manifest.json"
    assert m2.exists()
    assert json.loads(m2.read_text(encoding="utf-8"))["state"] == "committed_pending_verify"


def test_r1_06_tampered_backup_in_initial_restore_retry_never_overwrites_live_config(
    tmp_path: Path,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    live_cfg = runtime / "config.us.json"
    live_bytes = b'{"market": "us", "ver": "live-intact"}\n'
    orig_backup = b'{"market": "us", "ver": "1.0.0"}\n'
    tampered_backup = b'{"market": "us", "ver": "CORRUPTED"}\n'
    live_cfg.write_bytes(live_bytes)

    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    backups = staging / "backups"
    backups.mkdir(parents=True)
    backup_cfg = backups / "0-config.us.json"
    backup_cfg.write_bytes(tampered_backup)

    artifact = {
        "kind": "runtime_config",
        "market": "us",
        "live_path": str(live_cfg),
        "existed_before": True,
        "live_mode": 0o600,
        "backup_path": str(backup_cfg),
        "backup_sha256": hashlib.sha256(orig_backup).hexdigest(),
        "commit_state": "written",
    }
    comp = su._compensate_service_transition(
        repo_link=current,
        previous_dir=env["v100"],
        runtime_root=runtime,
        previous_profile={},
        config_commit={
            "status": "partial",
            "artifacts": [artifact],
            "staging_root": str(staging),
            "initial_restore": {"ok": False, "restored": [], "errors": ["initial restore failed"]},
        },
        restart_services=False,
        activation_policy="ensure-active",
        preserved_activation_states={},
        run_cmd=subprocess.run,
        operations=[],
    )
    assert comp["ok"] is False
    assert comp["config_restore"]["ok"] is False
    assert any("backup sha256 mismatch" in err for err in comp["config_restore"]["errors"])
    # Tampered bytes MUST NEVER have overwritten live_cfg!
    assert live_cfg.read_bytes() == live_bytes


def test_r1_07_paused_units_single_source_of_truth_and_maintenance_drift(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift
    from src.application.service_lifecycle import service_lifecycle

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()
    (runtime / "config.yaml").write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    (runtime / "config.us.json").write_text(
        json.dumps({"accounts": ["lx"], "symbols": [{"symbol": "NVDA"}]}),
        encoding="utf-8",
    )
    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"], config_yaml=runtime / "config.yaml")
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    target = "options-monitor-tick-us.timer"
    profile["paused_units"] = [target]
    (runtime / "service.profile.json").write_text(json.dumps(profile), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, systemd_root)

    # Part A: Ordinary service_drift(confirm=True) (default ensure-active) MUST honor paused_units without enable --now!
    calls_a: list[list[str]] = []
    states_a = {target: {"UnitFileState": "disabled", "ActiveState": "inactive", "LoadState": "loaded"}}
    runner_a = _stateful_systemd_runner(unit_states=states_a, unit_root=systemd_root, calls=calls_a)
    out_a = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=systemd_root, confirm=True, run_cmd=runner_a
    )
    assert out_a["summary"]["ok"] is True
    assert out_a["preserved_activation_units"] == [target]
    assert not any(cmd[:3] == ["systemctl", "enable", "--now"] and cmd[-1] == target for cmd in calls_a)

    # Part B: Without paused_units, --preserve-activation-state MUST NOT exempt observed stopped timers!
    profile_no_pause = {k: v for k, v in profile.items() if k != "paused_units"}
    (runtime / "service.profile.json").write_text(json.dumps(profile_no_pause), encoding="utf-8")
    out_b = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=systemd_root,
        activation_policy="preserve-existing",
        preserved_activation_states={target: {"activation_state": "disabled", "active_state": "inactive"}},
        confirm=False,
        run_cmd=runner_a,
    )
    assert out_b["preserved_activation_units"] == []
    assert target in out_b["activation_drift_units"]
    assert out_b["summary"]["ok"] is False

    # Part C: ActiveState=maintenance MUST be caught as observed drift (summary.ok=False)!
    states_c = {target: {"UnitFileState": "enabled", "ActiveState": "maintenance", "LoadState": "loaded"}}
    runner_c = _stateful_systemd_runner(unit_states=states_c, unit_root=systemd_root)
    out_c = service_drift(
        repo_root=repo, runtime_root=runtime, systemd_unit_root=systemd_root, confirm=False, run_cmd=runner_c
    )
    assert target in out_c["observed_activation_drift_units"]
    assert out_c["summary"]["ok"] is False

    # Part D: service_lifecycle("install") preserves paused_units in rendered service.profile.json!
    from src.application.config_yaml import build_yaml_runtime_config_file

    build_yaml_runtime_config_file(
        repo_root=Path(__file__).resolve().parents[1],
        config_path=runtime / "config.yaml",
        market="us",
        output_config_path=runtime / "config.us.json",
    )
    (runtime / "service.profile.json").write_text(json.dumps(profile), encoding="utf-8")

    def _lifecycle_install_runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        cmd = [str(p) for p in command]
        if cmd[:2] == ["systemctl", "show"]:
            unit = cmd[2]
            unit_file = systemd_root / unit
            loaded = "loaded" if unit_file.exists() else "not-found"
            env_val = (
                " ".join(
                    line.split("=", 1)[1]
                    for line in unit_file.read_text(encoding="utf-8").splitlines()
                    if line.startswith("Environment=")
                )
                if unit_file.exists()
                else ""
            )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    f"LoadState={loaded}\nActiveState=active\nSubState=waiting\n"
                    f"UnitFileState=enabled\nFragmentPath={unit_file}\nEnvironment={env_val}\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    preview = service_lifecycle(
        "install",
        repo_root=repo,
        runtime_root=runtime,
        target="systemd",
        unit_root=systemd_root,
        system="Linux",
        confirm=False,
        run_cmd=_lifecycle_install_runner,
    )
    assert preview["ok"] is True
    applied_install = service_lifecycle(
        "install",
        repo_root=repo,
        runtime_root=runtime,
        target="systemd",
        unit_root=systemd_root,
        system="Linux",
        confirm=True,
        expected_preview_sha256=preview["preview_sha256"],
        run_cmd=_lifecycle_install_runner,
    )
    assert applied_install["ok"] is True, applied_install
    rendered_profile = json.loads((runtime / "service.profile.json").read_text(encoding="utf-8"))
    assert rendered_profile.get("paused_units") == [target]


def test_r1_08_launchd_preserve_activation_no_conflict_and_strict_legacy_flag_fallback(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift
    from src.application.service_upgrade import (
        ServiceTransitionError,
        _reconcile_services_from_current_release,
    )

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    repo.mkdir()
    runtime.mkdir()
    bundle = _render_bundle(repo, runtime, target="launchd", accounts=["lx"], markets=["us"])
    (runtime / "service.profile.json").write_text(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )

    # Part A: launchd service_drift never echoes unapplied preserved_activation_states.
    drift = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        activation_policy="preserve-existing",
        preserved_activation_states={"options-monitor-tick-us.timer": {"activation_state": "disabled", "active_state": "inactive"}},
        confirm=False,
    )
    assert drift["provider"] == "launchd"
    assert drift["preserved_activation_units"] == []
    assert drift["preserved_activation_states"] == {}

    # Part B: launchd reconcile with empty preserved_activation_states succeeds without conflict.
    res = _reconcile_services_from_current_release(
        repo_link=tmp_path / "current",
        target_dir=repo,
        runtime=runtime,
        activation_policy="preserve-existing",
        preserved_activation_states={},
        run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "tool_name": "service.drift",
                    "ok": True,
                    "data": {
                        "checked": True,
                        "supported": True,
                        "provider": "launchd",
                        "summary": {"status": "ok", "ok": True},
                        "preserved_activation_units": [],
                        "preserved_activation_states": {},
                    },
                }
            ),
            stderr="",
        ),
    )
    assert res["summary"]["ok"] is True

    # Part C: Non-unknown-option stderr does NOT trigger legacy fallback retry; unknown-option DOES.
    (runtime / "service.profile.json").write_text(
        json.dumps({"service_provider": "systemd", "markets": ["us"], "services": []}),
        encoding="utf-8",
    )
    non_flag_calls: list[list[str]] = []
    with pytest.raises(ServiceTransitionError):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states={"options-monitor-tick-us.timer": {"activation_state": "disabled", "active_state": "inactive"}},
            allow_legacy_preserve_fallback=True,
            run_cmd=lambda cmd, **_kw: (
                non_flag_calls.append(list(cmd))
                or subprocess.CompletedProcess(cmd, 2, stdout="", stderr="sudo: a password is required")
            ),
        )
    assert len(non_flag_calls) == 1

    flag_calls: list[list[str]] = []
    def _legacy_flag_runner(cmd, **_kw):
        flag_calls.append(list(cmd))
        if "--preserved-activation-file" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="error: unrecognized arguments: --preserved-activation-file")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "tool_name": "service.drift",
                    "ok": True,
                    "data": {
                        "checked": True,
                        "supported": True,
                        "provider": "systemd",
                        "summary": {"status": "ok", "ok": True},
                        "activation_states": {
                            "options-monitor-tick-us.timer": "disabled",
                        },
                        "active_states": {
                            "options-monitor-tick-us.timer": "inactive",
                        },
                        "preserved_activation_units": ["options-monitor-tick-us.timer"],
                        "preserved_activation_states": {
                            "options-monitor-tick-us.timer": {
                                "activation_state": "disabled",
                                "active_state": "inactive",
                            }
                        },
                    },
                }
            ),
            stderr="",
        )

    res_legacy = _reconcile_services_from_current_release(
        repo_link=tmp_path / "current",
        target_dir=repo,
        runtime=runtime,
        activation_policy="preserve-existing",
        preserved_activation_states={"options-monitor-tick-us.timer": {"activation_state": "disabled", "active_state": "inactive"}},
        allow_legacy_preserve_fallback=True,
        run_cmd=_legacy_flag_runner,
    )
    assert res_legacy["summary"]["ok"] is True
    assert len(flag_calls) == 2


def test_r1_09_launchd_retires_orphan_upgrade_plist_and_rollback_retires_before_cleaning_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import plistlib
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.service_lifecycle import launchd_upgrade_state
    import src.application.service_upgrade as su

    from types import SimpleNamespace
    import src.application.service_lifecycle as sl_mod

    repo = (tmp_path / "repo").resolve()
    runtime = (tmp_path / "runtime").resolve()
    fake_home = (tmp_path / "home").resolve()
    agents = fake_home / "Library" / "LaunchAgents"
    repo.mkdir()
    runtime.mkdir()
    agents.mkdir(parents=True)
    for folder in (fake_home, fake_home / "Library", agents, runtime):
        os.chmod(folder, 0o700)
    monkeypatch.setattr(sl_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        sl_mod,
        "_identity",
        lambda *_a, **_kw: SimpleNamespace(
            pw_uid=os.geteuid(),
            pw_gid=os.getegid(),
            pw_dir=str(fake_home),
            pw_name="testuser",
        ),
    )
    (runtime / "config.yaml").write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    os.chmod(runtime / "config.yaml", 0o600)
    (runtime / "config.us.json").write_text(
        json.dumps({"accounts": ["lx"], "symbols": [{"symbol": "NVDA"}]}),
        encoding="utf-8",
    )
    bundle = _render_bundle(repo, runtime, target="launchd", accounts=["lx"], markets=["us"], config_yaml=runtime / "config.yaml")
    # Profile already has NO auto_upgrade and NO upgrade label in services!
    profile_dict = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    profile_dict["deploy_home"] = str(fake_home)
    profile_dict["repo_root"] = str(repo)
    profile_dict["runtime_root"] = str(runtime)
    (runtime / "service.profile.json").write_text(json.dumps(profile_dict), encoding="utf-8")
    os.chmod(runtime / "service.profile.json", 0o600)
    # Orphan legacy upgrade plist owned by this instance exists on disk.
    orphan = agents / "com.options-monitor.upgrade.plist"
    orphan.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.options-monitor.upgrade",
                "ProgramArguments": [str(repo / "om"), "update", "apply"],
                "WorkingDirectory": str(repo),
                "EnvironmentVariables": {"OM_RUNTIME_ROOT": str(runtime)},
            }
        )
    )
    os.chmod(orphan, 0o644)

    def _launchctl_runner(state_text: str):
        def _run(cmd, **_kw):
            joined = " ".join(str(x) for x in cmd)
            if "print-disabled" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout='disabled services = {\n}\n', stderr="")
            if "com.options-monitor.upgrade" in joined:
                pid_line = "pid = 4242\n" if state_text == "running" else ""
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        f"state = {state_text}\n"
                        f"{pid_line}"
                        f"path = {orphan}\n"
                        f"program = {repo / 'om'}\n"
                        "environment = {\n"
                        f"    OM_RUNTIME_ROOT => {runtime}\n"
                        "}\n"
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 113, stdout="", stderr="Could not find service")

        return _run

    # Idle orphan upgrade job -> detected in `retired` unconditionally!
    idle_state = launchd_upgrade_state(
        profile=profile_dict,
        repo_root=repo,
        runtime_root=runtime,
        run_cmd=_launchctl_runner("not running"),
    )
    assert any(item["name"] == "com.options-monitor.upgrade" for item in idle_state["retired"])

    # Running orphan upgrade job -> fails closed with SERVICE_UPGRADE_BUSY!
    with pytest.raises(AgentToolError) as busy_exc:
        launchd_upgrade_state(
            profile=profile_dict,
            repo_root=repo,
            runtime_root=runtime,
            run_cmd=_launchctl_runner("running"),
        )
    assert busy_exc.value.code == "SERVICE_UPGRADE_BUSY"

    # Rollback retires auto_upgrade & writes cleaned profile BEFORE handing off to target reconcile (R1-09)!
    env = _setup_two_releases(tmp_path / "rb", active="1.0.1")
    rt_rb = env["runtime"]
    prof_path = rt_rb / "service.profile.json"
    prof_path.write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "auto_upgrade": {"enabled": True, "schedule_beijing": "06:10"},
                "services": [{"name": "options-monitor-upgrade.timer"}],
            }
        ),
        encoding="utf-8",
    )
    seen_auto_upgrade_during_reconcile: list[bool] = []

    def _check_profile_during_reconcile(**_kw):
        on_disk = json.loads(prof_path.read_text(encoding="utf-8"))
        seen_auto_upgrade_during_reconcile.append("auto_upgrade" in on_disk)
        return {"ok": True, "checked": True, "supported": True, "summary": {"ok": True}}

    monkeypatch.setattr(su, "_reconcile_services_from_current_release", _check_profile_during_reconcile)
    rb = su.service_rollback(
        repo_root=env["current"],
        runtime_root=rt_rb,
        releases_root=env["releases"],
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is True
    assert seen_auto_upgrade_during_reconcile == [False]
    after = json.loads(prof_path.read_text(encoding="utf-8"))
    assert "auto_upgrade" not in after


def test_r1_10_systemd_bus_error_never_deletes_retired_unit_and_loaded_without_file_blocks(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift

    # Part A: Bus error during retired unit readback MUST NOT delete unit file and MUST fail!
    repo1 = tmp_path / "r1"
    rt1 = tmp_path / "rt1"
    sd1 = tmp_path / "sd1"
    repo1.mkdir()
    rt1.mkdir()
    sd1.mkdir()
    bundle1 = _render_bundle(repo1, rt1, accounts=["lx"], markets=["us"])
    (rt1 / "service.profile.json").write_text(
        next(item["content"] for item in bundle1["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle1, sd1)
    retired_timer = "options-monitor-upgrade.timer"
    (sd1 / retired_timer).write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")

    def _bus_error_runner(command, **_kwargs):
        cmd = [str(p) for p in command]
        if cmd[-1] == retired_timer and cmd[1] in {"is-enabled", "is-active", "show"}:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to connect to bus: No such file or directory")
        return _fake_systemd_query_runner()(cmd, **_kwargs)

    out1 = service_drift(repo_root=repo1, runtime_root=rt1, systemd_unit_root=sd1, confirm=True, run_cmd=_bus_error_runner)
    assert out1["summary"]["ok"] is False
    assert (sd1 / retired_timer).exists()  # NEVER deleted when bus query failed!

    # Part B: Unit file already deleted on disk, but systemd still reports LoadState=loaded -> second drift STILL blocks!
    (sd1 / retired_timer).unlink()
    states_b = {retired_timer: {"UnitFileState": "disabled", "ActiveState": "inactive", "LoadState": "loaded"}}
    runner_b = _stateful_systemd_runner(unit_states=states_b, unit_root=sd1, force_loaded_after_reload={retired_timer})
    out2 = service_drift(repo_root=repo1, runtime_root=rt1, systemd_unit_root=sd1, confirm=True, run_cmd=runner_b)
    assert out2["summary"]["ok"] is False
    assert retired_timer in out2["retired_still_loaded_units"]

    # Part C: Paired static + inactive .service retires cleanly.
    retired_svc = "options-monitor-upgrade.service"
    (sd1 / retired_svc).write_text("[Unit]\nDescription=Legacy svc\n", encoding="utf-8")
    states_c = {
        retired_svc: {"UnitFileState": "static", "ActiveState": "inactive", "LoadState": "loaded"},
        retired_timer: {"UnitFileState": "not-found", "ActiveState": "inactive", "LoadState": "not-found"},
    }
    runner_c = _stateful_systemd_runner(unit_states=states_c, unit_root=sd1)
    out3 = service_drift(repo_root=repo1, runtime_root=rt1, systemd_unit_root=sd1, confirm=True, run_cmd=runner_c)
    assert out3["summary"]["ok"] is True, out3
    assert not (sd1 / retired_svc).exists()


def test_r1_11_lock_owner_hashed_only_and_sibling_disk_theft_blocked(
    tmp_path: Path,
) -> None:
    from src.application.file_locks import (
        _TRANSITION_LOCK_RUNTIME_ENV,
        _TRANSITION_LOCK_TOKEN_ENV,
        service_transition_lock,
        transition_lock_child_env,
    )

    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    owner_path = runtime / "locks" / "upgrade.lock.owner"

    with service_transition_lock(runtime):
        child_env = transition_lock_child_env(runtime)
        raw_token = child_env[_TRANSITION_LOCK_TOKEN_ENV]
        owner_raw = owner_path.read_text(encoding="utf-8")
        owner_doc = json.loads(owner_raw)
        assert raw_token not in owner_raw
        assert "token" not in owner_doc
        assert owner_doc["token_sha256"] == hashlib.sha256(raw_token.encode()).hexdigest()
        assert owner_doc["pid"] == os.getpid()

        # Independent sibling subprocess stealing token_sha256 from disk MUST be rejected!
        thief_env = {
            **os.environ,
            _TRANSITION_LOCK_TOKEN_ENV: owner_doc["token_sha256"],
            _TRANSITION_LOCK_RUNTIME_ENV: str(runtime),
        }
        thief = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from src.application.agent_tool_contracts import AgentToolError; "
                    "from src.application.file_locks import service_transition_lock\n"
                    "try:\n"
                    f"    with service_transition_lock(Path({str(runtime)!r})):\n"
                    "        raise SystemExit(99)\n"
                    "except AgentToolError as exc:\n"
                    "    assert exc.code == 'RESOURCE_BUSY', exc.code\n"
                ),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=thief_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert thief.returncode == 0, thief.stderr


@pytest.mark.parametrize(
    "legacy_payload",
    [
        {"status": "upgraded", "current_version": "1.0.0", "target_version": "1.0.1"},
        {"ok": True, "status": "upgraded", "current_version": "1.0.0", "target_version": "1.0.1"},
        {"ok": True, "status": "upgraded", "confirmed": True, "changed": False, "symlink_switched": True, "current_version": "1.0.0", "target_version": "1.0.1"},
    ],
)
def test_r1_12_legacy_unconfirmed_upgrade_status_rejected_by_default_rollback(
    tmp_path: Path,
    legacy_payload: dict[str, Any],
) -> None:
    from src.application.service_upgrade import service_rollback, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    write_upgrade_status(runtime_root=env["runtime"], payload=legacy_payload)
    rb = service_rollback(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "no_rollback_target"
    assert rb["changed"] is False


def test_r1_13_verify_rejects_empty_profile_empty_health_checks_and_dry_run_status(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import service_upgrade_verify, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]

    # 1. Empty {} profile -> insufficient_evidence with service_profile_invalid reason
    (runtime / "service.profile.json").write_text("{}\n", encoding="utf-8")
    v1 = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert v1["ok"] is False
    assert v1["services"]["status"] == "insufficient_evidence"
    assert v1["services"]["reason"] == "service_profile_invalid"

    # 2. Managed profile with restart.services + empty checks[] -> insufficient_evidence
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "restart": {"services": ["options-monitor-trade-intake.service"]},
            }
        ),
        encoding="utf-8",
    )
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "service_health": {"ok": True, "status": "ok", "checks": []},
        },
    )
    v2 = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert v2["ok"] is False
    assert v2["services"]["status"] == "insufficient_evidence"

    # 3. ok=False dry_run status -> attention_required
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": False,
            "status": "dry_run",
            "service_health": {
                "ok": True,
                "status": "ok",
                "checks": [{"service": "options-monitor-trade-intake.service", "ok": True}],
            },
        },
    )
    v3 = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert v3["ok"] is False
    assert v3["status"] == "attention_required"


def test_r1_14_paused_timer_active_conflict_and_missing_unit_file_state_unobserved() -> None:
    from src.application.quality.runtime_checks import build_runtime_checks
    from src.application.service_deploy import _systemd_status_payload

    # Part A: _systemd_status_payload marks missing UnitFileState on timer as unobserved/unknown!
    payload = _systemd_status_payload(
        "options-monitor-tick-us.timer",
        {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "",
        },
    )
    assert payload["status"] == "unknown"
    assert payload["timer_state"] == "unobserved"
    assert payload["reason"] == "probe_failed"

    def _run_rt003(profile: dict[str, Any]) -> dict[str, Any]:
        checks = build_runtime_checks(
            runtime_statuses=[{"service_profile": profile}],
            observed_at_utc="2026-07-01T12:00:00Z",
            now=datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("UTC")),
        )
        return next(c for c in checks if c["check_id"] == "RT-OM-003")

    # Part B: paused_units timer observed enabled+active -> TIMER_INTENT_CONFLICT!
    c_conflict = _run_rt003(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": ["options-monitor-tick-us.timer"],
            "has_retired_auto_upgrade": False,
            "services": [
                {"name": "options-monitor-tick-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_conflict["reason_code"] == "TIMER_INTENT_CONFLICT"

    # Part C: dual-axis timer row missing unit_file_state -> TIMER_STATUS_UNAVAILABLE!
    c_missing = _run_rt003(
        {
            "provider": "systemd",
            "markets": ["us"],
            "paused_units": [],
            "has_retired_auto_upgrade": False,
            "services": [
                {"name": "options-monitor-tick-us.timer", "active_state": "active", "unit_file_state": "", "timer_state": "active", "ok": True},
                {"name": "options-monitor-auto-close-us.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
                {"name": "options-monitor-projection-verify.timer", "active_state": "active", "unit_file_state": "enabled", "timer_state": "active", "ok": True},
            ],
        }
    )
    assert c_missing["reason_code"] == "TIMER_STATUS_UNAVAILABLE"


def test_r1_15_and_r1_16_opend_pre_side_effect_marker_and_ambiguous_delivery_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.opend_upgrade_receipt as receipt_mod

    sunday_window = datetime(2026, 7, 5, 10, 5, tzinfo=ZoneInfo("Asia/Shanghai"))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return sunday_window if tz is not None else sunday_window.replace(tzinfo=None)

    monkeypatch.setattr(receipt_mod, "datetime", _FakeDatetime)
    units = ["options-monitor-opend-us.service"]

    # R1-15: Final receipt write fails AFTER _execute side effects -> in_progress marker blocks duplicate run!
    rt1 = tmp_path / "rt1"
    rt1.mkdir()
    exec_calls_1 = 0
    real_write = receipt_mod.atomic_write_json
    write_count = 0

    def _fail_second_write(path: Path, payload: Any, **kwargs: Any) -> None:
        nonlocal write_count
        write_count += 1
        if write_count == 2:
            raise OSError("disk full after side effects")
        return real_write(path, payload, **kwargs)

    def _exec_once(u: list[str], rt: Path, confirm: bool) -> dict[str, Any]:
        nonlocal exec_calls_1
        exec_calls_1 += 1
        return {"units": u, "status": "upgraded", "side_effects_started": True, "retryable_in_window": False}

    monkeypatch.setattr(receipt_mod, "atomic_write_json", _fail_second_write)
    monkeypatch.setattr(receipt_mod, "_execute", _exec_once)
    with pytest.raises(OSError, match="disk full after side effects"):
        receipt_mod.run_opend_upgrade(
            repo_root=tmp_path, runtime_root=rt1, units=units, confirm=True, send_receipt=False
        )
    persisted = json.loads((rt1 / "opend_upgrade_status.json").read_text(encoding="utf-8"))
    assert persisted["status"] == "in_progress"
    assert persisted["side_effects_started"] is True
    assert persisted["retryable_in_window"] is False

    # Restore write; same-window re-entry MUST NOT re-execute _execute!
    monkeypatch.setattr(receipt_mod, "atomic_write_json", real_write)
    r_after = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=rt1, units=units, confirm=True, send_receipt=False
    )
    assert r_after["status"] == "in_progress"
    assert exec_calls_1 == 1

    # R1-16: Transport exception (TimeoutError) during deliver_report marks ambiguous_send=True and blocks double-send!
    rt2 = tmp_path / "rt2"
    rt2.mkdir()
    exec_calls_2 = 0
    deliver_calls_2 = 0

    def _exec_2(u: list[str], rt: Path, confirm: bool) -> dict[str, Any]:
        nonlocal exec_calls_2
        exec_calls_2 += 1
        return {"units": u, "status": "upgraded", "side_effects_started": True, "retryable_in_window": False}

    def _timeout_deliver(*_a, **_kw):
        nonlocal deliver_calls_2
        deliver_calls_2 += 1
        raise TimeoutError("gateway timed out after accept")

    monkeypatch.setattr(receipt_mod, "_execute", _exec_2)
    monkeypatch.setattr(receipt_mod, "deliver_report", _timeout_deliver)

    r_t1 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=rt2, units=units, confirm=True, send_receipt=True
    )
    assert r_t1["delivery"]["status"] == "failed"
    assert r_t1["delivery"]["ambiguous_send"] is True
    assert exec_calls_2 == 1 and deliver_calls_2 == 1

    r_t2 = receipt_mod.run_opend_upgrade(
        repo_root=tmp_path, runtime_root=rt2, units=units, confirm=True, send_receipt=True
    )
    assert r_t2["delivery"]["ambiguous_send"] is True
    assert exec_calls_2 == 1 and deliver_calls_2 == 1


def test_r1_17_and_r1_18_preview_creates_no_owner_file_and_dead_symbols_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.file_locks as fl
    import src.application.service_drift as sd
    import src.application.service_upgrade as su

    # R1-18: dead symbols completely removed
    assert not hasattr(fl, "is_transition_guard_held")
    assert not hasattr(sd, "_RETIRED_AUTO_UPGRADE_SYSTEMD_UNITS")
    assert not hasattr(sd, "_service_drift_apply_failed")

    # R1-17: empty runtime normal preview creates ZERO lock/owner/status files
    env = _setup_two_releases(tmp_path, active="1.0.0")
    runtime = env["runtime"]
    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {"ok": True, "latest_version": "1.0.1", "current_version": "1.0.0", "upgrade_available": True},
    )
    preview = su.service_upgrade(
        repo_root=env["current"],
        runtime_root=runtime,
        releases_root=env["releases"],
        target_version="1.0.1",
        confirm=False,
        restart_services=False,
    )
    assert preview["status"] == "dry_run"
    assert not (runtime / "locks" / "upgrade.lock.guard").exists()
    assert not (runtime / "locks" / "upgrade.lock.owner").exists()
    assert not (runtime / "upgrade_status.json").exists()

    # Early preview (e.g. already_current) creates NO upgrade.lock.owner
    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {"ok": True, "latest_version": "1.0.0", "current_version": "1.0.0", "upgrade_available": False},
    )
    early = su.service_upgrade(
        repo_root=env["current"],
        runtime_root=runtime,
        releases_root=env["releases"],
        target_version="1.0.0",
        confirm=False,
        restart_services=False,
    )
    assert early["status"] == "already_current"
    assert not (runtime / "locks" / "upgrade.lock.owner").exists()


# ---------------------------------------------------------------------------
# R2 Lock-Edge Remediation Counterexample Tests (12 remaining items -> 0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_kind",
    [
        "existed_before_false_with_backup",
        "symlinked_backups_dir_escape",
        "unmanaged_live_path_in_runtime",
        "committed_pending_verify_empty_committed_vs_artifacts",
    ],
)
def test_r2_01_manifest_contradictory_existed_before_symlink_backups_unmanaged_live_and_empty_committed(
    tmp_path: Path,
    case_kind: str,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    live_cfg = runtime / "config.us.json"
    live_bytes = b'{"market": "us", "ver": "1.0.1-live"}\n'
    old_bytes = b'{"market": "us", "ver": "1.0.0-old"}\n'
    live_cfg.write_bytes(live_bytes)
    unrelated_file = runtime / "unrelated_operator_note.txt"
    unrelated_bytes = b"do-not-overwrite\n"
    unrelated_file.write_bytes(unrelated_bytes)

    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    staging.mkdir(parents=True)
    backups = staging / "backups"
    outside_dir = tmp_path / "outside_backups"
    outside_dir.mkdir()

    if case_kind == "symlinked_backups_dir_escape":
        backups.symlink_to(outside_dir, target_is_directory=True)
        backup_cfg = outside_dir / "0-config.us.json"
        backup_cfg.write_bytes(old_bytes)
        backup_ref = backups / "0-config.us.json"
    else:
        backups.mkdir()
        backup_cfg = backups / "0-config.us.json"
        backup_cfg.write_bytes(old_bytes)
        backup_ref = backup_cfg

    sha = hashlib.sha256(old_bytes).hexdigest()
    item: dict[str, Any] = {
        "kind": "runtime_config",
        "market": "us",
        "live_path": str(live_cfg),
        "existed_before": True,
        "live_mode": 0o600,
        "backup_path": str(backup_ref),
        "backup_sha256": sha,
        "commit_state": "written",
    }
    artifacts = [{"kind": "runtime_config", "market": "us", "live_path": str(live_cfg)}]
    committed: list[dict[str, Any]] = [item]

    if case_kind == "existed_before_false_with_backup":
        item["existed_before"] = False
    elif case_kind == "unmanaged_live_path_in_runtime":
        item["live_path"] = str(unrelated_file)
        artifacts = [{"kind": "runtime_config", "live_path": str(unrelated_file)}]
    elif case_kind == "committed_pending_verify_empty_committed_vs_artifacts":
        committed = []

    manifest = {
        "schema_version": 1,
        "operation": "upgrade",
        "state": "committed_pending_verify",
        "previous_version": "1.0.0",
        "target_version": "1.0.1",
        "previous_dir": str(env["v100"]),
        "target_dir": str(env["v101"]),
        "artifacts": artifacts,
        "committed": committed,
    }
    (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    rb = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "pending_manifest_invalid"
    assert rb["changed"] is False
    assert live_cfg.exists() and live_cfg.read_bytes() == live_bytes
    assert unrelated_file.read_bytes() == unrelated_bytes
    assert current.resolve() == env["v101"].resolve()
    assert backup_cfg.read_bytes() == old_bytes


def test_r2_02_legacy_committed_manifest_rejects_a_to_a_and_duplicate_committed_entries(
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc

    env = _setup_two_releases(tmp_path, active="1.0.0")
    runtime = env["runtime"]
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text('{"market": "us"}\n', encoding="utf-8")
    hk_cfg.write_text('{"market": "hk"}\n', encoding="utf-8")

    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    staging.mkdir(parents=True)
    manifest_path = staging / "manifest.json"

    # Case 1: A->B committed manifest with already_current A->A MUST NOT be treated as settled!
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state": "committed",
                "artifacts": [{"live_path": str(us_cfg)}],
                "committed": [{"live_path": str(us_cfg), "existed_before": True}],
            }
        ),
        encoding="utf-8",
    )
    a_to_a_status = {
        "ok": True,
        "status": "already_current",
        "current_version": "1.0.0",
        "target_version": "1.0.0",
    }
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v100"], upgrade_status=a_to_a_status)) == 1
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=None, upgrade_status=a_to_a_status)) == 1

    # Case 2: artifacts=[us, hk] but committed=[us, us] (duplicate masking missing hk) MUST stay pending!
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state": "committed",
                "artifacts": [{"live_path": str(us_cfg)}, {"live_path": str(hk_cfg)}],
                "committed": [
                    {"live_path": str(us_cfg), "existed_before": True},
                    {"live_path": str(us_cfg), "existed_before": True},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"])) == 1


def test_r2_03_legacy_controller_zero_config_targets_blocked_pre_switch_via_version_schema_and_launchd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.file_locks import service_transition_lock, transition_lock_child_env
    from src.application.service_lifecycle import launchd_upgrade_state
    from src.interfaces.cli import main as cli_main

    env = _setup_two_releases(tmp_path, active="1.0.0")
    runtime = env["runtime"].resolve()
    target_dir = env["v101"].resolve()
    # Zero config targets profile (only trade-intake service), mimicking v4.6.127 skipping config build!
    (runtime / "service.profile.json").write_text(
        json.dumps({"service_provider": "systemd", "services": [{"name": "options-monitor-trade-intake.service"}]}),
        encoding="utf-8",
    )
    # Exact pre-switch upgrade_status.json written by v4.6.127 right before ./om --version --json & ./om --schema.
    (runtime / "upgrade_status.json").write_text(
        json.dumps(
            {
                "ok": True,
                "status": "runtime_prepared",
                "symlink_switched": False,
                "target_dir": str(target_dir),
                "previous_dir": str(env["v100"].resolve()),
            }
        ),
        encoding="utf-8",
    )
    guard = runtime / "locks" / "upgrade.lock.guard"
    guard.parent.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parents[1]

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from src.application.file_locks import single_instance_lock; "
                f"ctx = single_instance_lock(Path({str(guard)!r}), busy_message='legacy v4.6.127'); "
                "ctx.__enter__(); print('LOCKED', flush=True); sys.stdin.readline(); ctx.__exit__(None, None, None)"
            ),
        ],
        cwd=repo_root,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED", holder.stderr.read() if holder.stderr else ""
        monkeypatch.setattr(cli_main, "repo_base", lambda: target_dir)
        monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

        # 1. ./om --version --json blocked BEFORE symlink switch even with OM_RUNTIME_ROOT unset!
        rc_ver = cli_main.main(["--version", "--json"])
        out_ver = capsys.readouterr()
        assert rc_ver == 2
        assert "cross_boundary_upgrade_controller_required" in out_ver.out

        # 2. ./om --schema blocked BEFORE symlink switch!
        rc_schema = cli_main.main(["--schema"])
        out_schema = capsys.readouterr()
        assert rc_schema == 2
        assert "cross_boundary_upgrade_controller_required" in out_schema.err

        # 3. launchd preflight (launchd_upgrade_state) also blocked BEFORE symlink switch!
        with pytest.raises(AgentToolError) as exc_ld:
            launchd_upgrade_state(
                profile={"service_provider": "launchd"},
                repo_root=env["current"],
                runtime_root=runtime,
                run_cmd=subprocess.run,
            )
        assert exc_ld.value.code == "RESOURCE_BUSY"
        assert "cross_boundary_upgrade_controller_required" in exc_ld.value.message
    finally:
        if holder.stdin is not None and holder.poll() is None:
            try:
                holder.stdin.write("\n")
                holder.stdin.flush()
            except BrokenPipeError:
                pass
        holder.wait(timeout=15)

    # 4. Plan B controller holding service_transition_lock + passing child env allows ./om --version --json!
    with service_transition_lock(runtime):
        child_env = {**os.environ, **transition_lock_child_env(runtime), "PYTHONPATH": str(repo_root)}
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from src.interfaces.cli import main as cli_main; "
                    f"cli_main.repo_base = lambda: Path({str(target_dir)!r}); "
                    "raise SystemExit(cli_main.main(['--version', '--json']))"
                ),
            ],
            cwd=repo_root,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_r2_04_om_root_upgrade_requires_paired_retire_and_supports_verified_absent_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "om_root_upgrade.py"
    spec = importlib.util.spec_from_file_location("om_root_upgrade_r2_04", script_path)
    assert spec is not None and spec.loader is not None
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)

    units = tmp_path / "systemd"
    units.mkdir()
    releases = tmp_path / "releases"
    v_from = releases / "4.6.127"
    v_to = releases / "4.6.128"
    v_from.mkdir(parents=True)
    v_to.mkdir(parents=True)
    (v_from / "VERSION").write_text("4.6.127\n", encoding="utf-8")
    (v_to / "VERSION").write_text("4.6.128\n", encoding="utf-8")
    live = tmp_path / "current"
    live.symlink_to(v_from, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    profile_bytes = json.dumps(
        {
            "deploy_user": "liuxie",
            "service_provider": "systemd",
            "external_opend_units": sorted(entry.OPEN_D),
            "restart": {"command_prefix": ["sudo", "-n", "systemctl"], "services": ["options-monitor-trade-intake.service"]},
        }
    ).encode()
    profile_path = runtime / "service.profile.json"
    profile_path.write_bytes(profile_bytes)

    retired_svc = units / "options-monitor-upgrade.service"
    retired_svc.write_bytes(b"[Unit]\nDescription=Retired svc\n")
    sha_svc = entry.digest(retired_svc.read_bytes())

    monkeypatch.setattr(entry, "UNITS", units)
    monkeypatch.setattr(entry, "LIVE", live)
    monkeypatch.setattr(entry, "RELEASES", releases)
    monkeypatch.setattr(entry, "RUNTIME", runtime)
    monkeypatch.setattr(entry, "PROFILE", profile_path)
    monkeypatch.setattr(entry, "safe_root_path", lambda path, kind: path.lstat())
    monkeypatch.setattr(
        entry,
        "read_preview",
        lambda rel, _acc, *, allow_retired_auto_upgrade=False, allowed_missing_retired=None: (
            (set(), set()) if rel == v_from else (set(), set(), {"options-monitor-upgrade.service"})
        ),
    )

    # 1. Single-item retire (missing paired timer) MUST be rejected by BOTH read_plan and handle!
    single_plan = tmp_path / "single.json"
    single_plan.write_text(
        json.dumps(
            {
                "from": "4.6.127",
                "to": "4.6.128",
                "profile_sha256": entry.digest(profile_bytes),
                "files": {},
                "retire": {"options-monitor-upgrade.service": sha_svc},
            }
        ),
        encoding="utf-8",
    )
    single_plan.chmod(0o600)
    with pytest.raises(ValueError, match="complete retired auto-upgrade pair"):
        entry.read_plan(single_plan, object())
    with pytest.raises(ValueError, match="complete retired auto-upgrade pair"):
        entry.handle(
            ["-n", "systemctl", "disable", "--now", "options-monitor-upgrade.service"],
            "",
            {},
            {"options-monitor-trade-intake.service"},
            retire={"options-monitor-upgrade.service": sha_svc},
        )

    # 2. Paired retry where timer is marked "absent" but still loaded in systemd MUST be rejected!
    paired_retry = tmp_path / "paired_retry.json"
    paired_payload = {
        "from": "4.6.127",
        "to": "4.6.128",
        "profile_sha256": entry.digest(profile_bytes),
        "files": {},
        "retire": {
            "options-monitor-upgrade.timer": "absent",
            "options-monitor-upgrade.service": sha_svc,
        },
    }
    paired_retry.write_text(json.dumps(paired_payload), encoding="utf-8")
    paired_retry.chmod(0o600)

    monkeypatch.setattr(
        entry.subprocess,
        "check_output",
        lambda cmd, **_kw: (
            "LoadState=loaded\nUnitFileState=disabled\nActiveState=inactive\n"
            if "LoadState" in " ".join(cmd)
            else f"Id={cmd[-1]}\nNames={cmd[-1]}\nConflicts=\nPropagatesStopTo=\n"
        ),
    )
    with pytest.raises(ValueError, match="not unloaded"):
        entry.read_plan(paired_retry, object())

    # 3. Paired retry where timer is verified LoadState=not-found succeeds & removes service + daemon-reload!
    monkeypatch.setattr(
        entry.subprocess,
        "check_output",
        lambda cmd, **_kw: (
            "LoadState=not-found\nUnitFileState=\nActiveState=inactive\n"
            if "LoadState" in " ".join(cmd)
            else f"Id={cmd[-1]}\nNames={cmd[-1]}\nConflicts=\nPropagatesStopTo=\n"
        ),
    )
    _, _, parsed, restarts = entry.read_plan(paired_retry, object())
    ran: list[list[str]] = []
    monkeypatch.setattr(
        entry.subprocess,
        "run",
        lambda cmd, **_kw: ran.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    entry.handle(["-n", "systemctl", "disable", "--now", "options-monitor-upgrade.service"], "", {}, restarts, retire=parsed["retire"])
    entry.handle(["-n", "rm", "--", str(retired_svc)], "", {}, restarts, retire=parsed["retire"])
    entry.handle(["-n", "systemctl", "daemon-reload"], "", {}, restarts, retire=parsed["retire"])
    assert not retired_svc.exists()
    assert [entry.SYSTEMCTL, "daemon-reload"] in ran
    # Absent unit cannot be passed to disable/rm in handle.
    with pytest.raises(ValueError, match="outside plan|outside approved"):
        entry.handle(["-n", "systemctl", "disable", "--now", "options-monitor-upgrade.timer"], "", {}, restarts, retire=parsed["retire"])


def test_r2_05_inner_commit_restore_and_rollback_status_write_oserror_keep_manifest_pending(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc
    import src.application.service_upgrade as su

    # Scenario A: commit a succeeds, staged b missing -> inner restore must NOT mark manifest "restored"!
    rt_a = tmp_path / "a"
    rt_a.mkdir()
    staging_a = rt_a / "upgrade_staging" / "1.0.0-to-1.0.1"
    staged_dir = staging_a / "desired"
    staged_dir.mkdir(parents=True)
    live_us = rt_a / "config.us.json"
    live_hk = rt_a / "config.hk.json"
    live_us.write_text('{"ver": "old-us"}\n', encoding="utf-8")
    live_hk.write_text('{"ver": "old-hk"}\n', encoding="utf-8")
    staged_us = staged_dir / "us.json"
    staged_us.write_text('{"ver": "new-us"}\n', encoding="utf-8")
    missing_staged_hk = staged_dir / "hk-missing.json"

    manifest_a = staging_a / "manifest.json"
    prepared = {
        "status": "prepared",
        "staging_root": str(staging_a),
        "manifest_path": str(manifest_a),
        "artifacts": [
            {"kind": "runtime_config", "market": "us", "live_path": str(live_us), "staged_path": str(staged_us)},
            {"kind": "runtime_config", "market": "hk", "live_path": str(live_hk), "staged_path": str(missing_staged_hk)},
        ],
    }
    manifest_a.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation": "upgrade",
                "state": "switching",
                "previous_version": "1.0.0",
                "target_version": "1.0.1",
                "artifacts": prepared["artifacts"],
                "committed": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(su.RuntimeConfigPrepareError):
        su._commit_prepared_runtime_configs(prepared=prepared, operations=[])
    # Live file a was restored, yet manifest MUST remain pending (NOT "restored")!
    assert live_us.read_text(encoding="utf-8") == '{"ver": "old-us"}\n'
    assert json.loads(manifest_a.read_text(encoding="utf-8"))["state"] != "restored"
    assert len(sc.find_pending_upgrade_manifests(rt_a)) == 1

    # Scenario B: rollback post-switch validate fails, compensation succeeds, write_upgrade_status raises OSError ->
    # manifest MUST remain pending (NOT "restored")!
    env = _setup_two_releases(tmp_path / "b", active="1.0.1")
    rt_b = env["runtime"]
    cur_b = env["current"]
    rel_b = env["releases"]
    cfg_b = rt_b / "config.us.json"
    yaml_b = rt_b / "config.yaml"
    cfg_b.write_text('{"ver": "1.0.1"}\n', encoding="utf-8")
    yaml_b.write_text("accounts: {}\nmarkets: {}\n", encoding="utf-8")
    (rt_b / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us"],
                "config_paths": {"us": str(cfg_b)},
                "config_authoring": {"source": "yaml", "config_yaml": str(yaml_b), "markets": ["us"]},
                "services": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        su,
        "_validate_committed_runtime_configs",
        lambda **_kw: (_ for _ in ()).throw(su.RuntimeConfigPrepareError("post-switch validate boom")),
    )
    monkeypatch.setattr(
        su,
        "_restore_services_from_release",
        lambda **_kw: {"ok": True, "operations": [], "errors": []},
    )
    monkeypatch.setattr(
        su,
        "write_upgrade_status",
        lambda **_kw: (_ for _ in ()).throw(OSError("status disk full on rollback_failed_restored")),
    )

    def _tail(command: list[str]):
        if command[:6] == ["./om", "config", "build", "--source", "yaml", "--market"]:
            Path(command[-1]).write_text('{"ver": "1.0.0"}\n', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        if command[:4] == ["./om", "config", "build-bot", "--source"]:
            Path(command[-1]).write_text('{"bot": true}\n', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")
        return None

    with pytest.raises(OSError, match="status disk full on rollback_failed_restored"):
        su.service_rollback(
            repo_root=cur_b,
            runtime_root=rt_b,
            releases_root=rel_b,
            to_version="1.0.0",
            confirm=True,
            restart_services=False,
            run_cmd=_fake_upgrade_release_runner(tags=("1.0.0", "1.0.1"), version="1.0.0", materialize=False, tail=_tail),
        )
    assert len(sc.find_pending_upgrade_manifests(rt_b)) == 1


def test_r2_07_rollback_to_legacy_target_without_paused_units_support_fails_before_switch(
    tmp_path: Path,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    # Populate 1.0.0 with a legacy service_drift.py lacking paused_units support (like v4.6.127).
    legacy_drift = env["v100"] / "src" / "application" / "service_drift.py"
    legacy_drift.parent.mkdir(parents=True, exist_ok=True)
    legacy_drift.write_text("# legacy v4.6.127 service_drift without explicit paused intent\n", encoding="utf-8")

    runtime = env["runtime"]
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "paused_units": ["options-monitor-tick-us.timer"],
                "services": [{"name": "options-monitor-tick-us.timer"}],
            }
        ),
        encoding="utf-8",
    )

    rb = su.service_rollback(
        repo_root=env["current"],
        runtime_root=runtime,
        releases_root=env["releases"],
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "rollback_target_paused_units_unsupported"
    assert rb["changed"] is False
    assert env["current"].resolve() == env["v101"].resolve()


def test_r2_08_reconcile_rejects_omitted_preserve_evidence_and_non_argparse_stderr(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import (
        ServiceTransitionError,
        _reconcile_services_from_current_release,
    )

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    repo.mkdir()
    runtime.mkdir()
    (runtime / "service.profile.json").write_text(
        json.dumps({"service_provider": "systemd", "paused_units": ["options-monitor-tick-us.timer"]}),
        encoding="utf-8",
    )
    frozen = {"options-monitor-tick-us.timer": {"activation_state": "disabled", "active_state": "inactive"}}

    # 1. Child omits preserved_activation_units & preserved_activation_states entirely -> MUST fail!
    with pytest.raises(ServiceTransitionError, match="omitted preserved activation evidence"):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "tool_name": "service.drift",
                        "ok": True,
                        "data": {
                            "checked": True,
                            "supported": True,
                            "provider": "systemd",
                            "summary": {"status": "ok", "ok": True},
                        },
                    }
                ),
                stderr="",
            ),
        )

    # 2. Child omits actual after-state (only bare preserved_activation_units) -> MUST fail!
    with pytest.raises(ServiceTransitionError, match="omitted actual after-state evidence"):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "tool_name": "service.drift",
                        "ok": True,
                        "data": {
                            "checked": True,
                            "supported": True,
                            "provider": "systemd",
                            "summary": {"status": "ok", "ok": True},
                            "preserved_activation_units": ["options-monitor-tick-us.timer"],
                        },
                    }
                ),
                stderr="",
            ),
        )

    # 3. rc=1 with "--preserved-activation-file: unrecognized service name in snapshot" MUST NOT fallback!
    calls: list[list[str]] = []
    with pytest.raises(ServiceTransitionError):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            allow_legacy_preserve_fallback=True,
            run_cmd=lambda cmd, **_kw: (
                calls.append(list(cmd))
                or subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="--preserved-activation-file: unrecognized service name in snapshot",
                )
            ),
        )
    assert len(calls) == 1


def test_r2_09_rollback_retires_auto_upgrade_and_cleans_profile_before_handing_to_old_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    systemd_root = tmp_path / "systemd"
    systemd_root.mkdir()
    monkeypatch.setenv("OM_SYSTEMD_UNIT_ROOT", str(systemd_root))

    bundle = _render_bundle(env["current"], runtime, accounts=["lx"], markets=["us"])
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    retired_units = ("options-monitor-upgrade.timer", "options-monitor-upgrade.service")
    profile["auto_upgrade"] = {"enabled": True, "schedule_beijing": "06:10"}
    profile["services"].extend({"name": u} for u in retired_units)
    prof_path = runtime / "service.profile.json"
    prof_path.write_text(json.dumps(profile), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, systemd_root)
    for unit in retired_units:
        (systemd_root / unit).write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")

    unit_states = {
        unit: {"UnitFileState": "enabled", "ActiveState": "active", "LoadState": "loaded"}
        for unit in retired_units
    }
    runner = _stateful_systemd_runner(unit_states=unit_states, unit_root=systemd_root)

    observed_before_old_target_reconcile: dict[str, Any] = {}

    def _old_target_reconcile(**_kw):
        on_disk_profile = json.loads(prof_path.read_text(encoding="utf-8"))
        observed_before_old_target_reconcile["has_auto_upgrade"] = "auto_upgrade" in on_disk_profile
        observed_before_old_target_reconcile["timer_exists"] = (systemd_root / "options-monitor-upgrade.timer").exists()
        observed_before_old_target_reconcile["svc_exists"] = (systemd_root / "options-monitor-upgrade.service").exists()
        return {"ok": True, "checked": True, "supported": True, "summary": {"ok": True}}

    monkeypatch.setattr(su, "_reconcile_services_from_current_release", _old_target_reconcile)
    monkeypatch.setattr(su, "_prepare_runtime_configs_for_release", lambda **_kw: {"status": "skipped"})
    monkeypatch.setattr(su, "_commit_prepared_runtime_configs", lambda **_kw: {"status": "skipped", "artifacts": []})
    monkeypatch.setattr(su, "_validate_committed_runtime_configs", lambda **_kw: [])

    rb = su.service_rollback(
        repo_root=env["current"],
        runtime_root=runtime,
        releases_root=env["releases"],
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
        run_cmd=runner,
    )
    assert rb["ok"] is True, rb
    assert observed_before_old_target_reconcile == {
        "has_auto_upgrade": False,
        "timer_exists": False,
        "svc_exists": False,
    }


@pytest.mark.parametrize("bad_load_state", ["error", "bad-setting", "stub", "masked"])
def test_r2_10_retired_unit_non_not_found_load_states_block_completion(
    tmp_path: Path,
    bad_load_state: str,
) -> None:
    from src.application.service_drift import _verify_retired_unit_unloaded, service_drift

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    sd = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    sd.mkdir()
    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    (runtime / "service.profile.json").write_text(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle, sd)
    retired_timer = "options-monitor-upgrade.timer"
    # File already deleted on disk, yet systemd reports non-absent LoadState!
    states = {
        retired_timer: {
            "LoadState": bad_load_state,
            "UnitFileState": "disabled",
            "ActiveState": "inactive",
        },
        "options-monitor-upgrade.service": {
            "LoadState": "not-found",
            "UnitFileState": "",
            "ActiveState": "inactive",
        },
    }
    runner = _stateful_systemd_runner(
        unit_states=states,
        unit_root=sd,
        force_loaded_after_reload={retired_timer},
    )
    verify_err = _verify_retired_unit_unloaded(
        {"profile": {}, "systemd_unit_root": sd, "run_cmd_injected": True},
        retired_timer,
        run_cmd=runner,
    )
    assert verify_err is not None and bad_load_state in verify_err

    out = service_drift(repo_root=repo, runtime_root=runtime, systemd_unit_root=sd, confirm=True, run_cmd=runner)
    assert out["summary"]["ok"] is False
    assert retired_timer in out["retired_still_loaded_units"]


def test_r2_11_child_sibling_thread_blocked_and_guard_rename_inode_swap_rejected(
    tmp_path: Path,
) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.file_locks import (
        service_transition_lock,
        single_instance_lock,
        transition_lock_child_env,
    )

    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    repo_root = Path(__file__).resolve().parents[1]

    # 1. Inside an authorized child subprocess, Thread 1 holds inherited lock -> sibling Thread 2 MUST fail RESOURCE_BUSY!
    with service_transition_lock(runtime):
        child_env = {**os.environ, **transition_lock_child_env(runtime), "PYTHONPATH": str(repo_root)}
        script = (
            "import threading\n"
            "from pathlib import Path\n"
            "from src.application.agent_tool_contracts import AgentToolError\n"
            "from src.application.file_locks import service_transition_lock\n"
            f"rt = Path({str(runtime)!r})\n"
            "held = threading.Event()\n"
            "done = threading.Event()\n"
            "sibling_codes = []\n"
            "def worker():\n"
            "    held.wait(10)\n"
            "    try:\n"
            "        with service_transition_lock(rt):\n"
            "            sibling_codes.append('ENTERED')\n"
            "    except AgentToolError as exc:\n"
            "        sibling_codes.append(exc.code)\n"
            "    finally:\n"
            "        done.set()\n"
            "t = threading.Thread(target=worker)\n"
            "t.start()\n"
            "with service_transition_lock(rt):\n"
            "    with service_transition_lock(rt):\n"  # Same thread nested re-entry MUST work!
            "        held.set()\n"
            "        assert done.wait(10)\n"
            "t.join(10)\n"
            "assert sibling_codes == ['RESOURCE_BUSY'], sibling_codes\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    # 2. Renaming/swapping guard inode while lock is held MUST fail closed for inherited child AND new locker!
    guard = runtime / "locks" / "upgrade.lock.guard"
    with service_transition_lock(runtime):
        child_env = {**os.environ, **transition_lock_child_env(runtime), "PYTHONPATH": str(repo_root)}
        moved = guard.with_name("upgrade.lock.guard.moved")
        guard.rename(moved)
        guard.write_text("", encoding="utf-8")
        # Child with old env token sees swapped inode -> rejected!
        proc_swap = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from src.application.file_locks import _verify_inherited_transition_lock; "
                    f"assert _verify_inherited_transition_lock(Path({str(runtime)!r}), Path({str(guard)!r})) is None"
                ),
            ],
            cwd=repo_root,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_swap.returncode == 0, proc_swap.stderr
        moved.unlink(missing_ok=True)

    # 3. single_instance_lock rejects inode swap detected right after flock!
    swap_lock = tmp_path / "swap.lock"
    real_open = Path.open
    swapped = False

    def _swap_during_open(self: Path, *args: Any, **kwargs: Any):
        nonlocal swapped
        handle = real_open(self, *args, **kwargs)
        if self == swap_lock and not swapped:
            swapped = True
            self.rename(swap_lock.with_name("swap.lock.renamed"))
            fd = os.open(str(swap_lock), os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        return handle

    orig_path_open = Path.open
    Path.open = _swap_during_open  # type: ignore[method-assign]
    try:
        with pytest.raises(AgentToolError) as swap_exc:
            with single_instance_lock(swap_lock, busy_message="busy"):
                pass
        assert swap_exc.value.code == "RESOURCE_BUSY"
        assert "inode changed" in swap_exc.value.message
    finally:
        Path.open = orig_path_open  # type: ignore[method-assign]


def test_r2_12_rolled_back_status_with_symlink_switched_false_or_uncorroborated_rejected(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import service_rollback, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")

    # 1. Explicit symlink_switched=False MUST be rejected!
    write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "rolled_back",
            "confirmed": True,
            "changed": True,
            "symlink_switched": False,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "target_dir": str(env["v101"]),
        },
    )
    rb1 = service_rollback(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert rb1["ok"] is False and rb1["status"] == "no_rollback_target" and rb1["changed"] is False

    # 2. Missing symlink_switched AND missing target_dir corroboration MUST be rejected!
    write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "rolled_back",
            "confirmed": True,
            "changed": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
        },
    )
    rb2 = service_rollback(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        to_version=None,
        confirm=True,
        restart_services=False,
    )
    assert rb2["ok"] is False and rb2["status"] == "no_rollback_target" and rb2["changed"] is False

    # 3. Authentic legacy v4.6.127 rolled_back (omits symlink_switched, has matching target_dir & active version) succeeds!
    write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "rolled_back",
            "confirmed": True,
            "changed": True,
            "repo_root_is_symlink": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "target_dir": str(env["v101"]),
        },
    )
    rb3 = service_rollback(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        to_version=None,
        confirm=False,
        restart_services=False,
    )
    assert rb3["ok"] is True and rb3["target_version"] == "1.0.0"


def test_r2_13_verify_top_level_ok_false_when_any_service_health_check_fails(
    tmp_path: Path,
) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file
    from src.application.service_upgrade import service_upgrade_verify, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    build_yaml_runtime_config_file(
        repo_root=Path(__file__).resolve().parents[1],
        config_path=yaml_path,
        market="us",
        output_config_path=runtime / "config.us.json",
    )
    # Match generated version to 1.0.1 so config check is ok=True and ONLY service_health fails!
    cfg_doc = json.loads((runtime / "config.us.json").read_text(encoding="utf-8"))
    cfg_doc.setdefault("_generated", {})["version"] = "1.0.1"
    (runtime / "config.us.json").write_text(json.dumps(cfg_doc), encoding="utf-8")

    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us"],
                "config_paths": {"us": str(runtime / "config.us.json")},
                "restart": {"services": ["options-monitor-trade-intake.service"]},
            }
        ),
        encoding="utf-8",
    )
    # Contradictory service_health: top-level ok=True while is-active check is ok=False!
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "service_health": {
                "ok": True,
                "status": "ok",
                "checks": [
                    {"service": "options-monitor-trade-intake.service", "check": "is-enabled", "ok": True},
                    {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": False},
                ],
                "failed_checks": [],
            },
        },
    )
    ver = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert ver["services"]["ok"] is False
    assert ver["services"]["status"] == "error"
    assert ver["ok"] is False
    assert ver["status"] == "attention_required"


# ---------------------------------------------------------------------------
# R3 Plan A Targeted Micro-Fix Counterexample Tests (all 9 Astra R3 cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("artifact_fault", ["missing_artifacts", "null_artifacts", "empty_artifacts"])
def test_r3_01_pending_manifest_missing_null_or_empty_artifacts_fails_closed(
    tmp_path: Path,
    artifact_fault: str,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    releases = env["releases"]

    live_cfg = runtime / "config.us.json"
    live_bytes = b'{"market": "us", "ver": "1.0.1-live"}\n'
    live_cfg.write_bytes(live_bytes)

    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    (staging / "backups").mkdir(parents=True)

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "operation": "upgrade",
        "state": "committed_pending_verify",
        "previous_version": "1.0.0",
        "target_version": "1.0.1",
        "previous_dir": str(env["v100"]),
        "target_dir": str(env["v101"]),
        "committed": [
            {
                "kind": "runtime_config",
                "market": "us",
                "live_path": str(live_cfg),
                "existed_before": False,
                "live_mode": 0o600,
                "backup_path": None,
                "backup_sha256": None,
                "commit_state": "written",
            }
        ],
    }
    if artifact_fault == "null_artifacts":
        manifest["artifacts"] = None
    elif artifact_fault == "empty_artifacts":
        manifest["artifacts"] = []
    # missing_artifacts omits "artifacts" completely.

    (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    rb = su.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "pending_manifest_invalid"
    assert rb["changed"] is False
    # Live config MUST NOT be deleted or modified, and symlink stays on 1.0.1!
    assert live_cfg.exists() and live_cfg.read_bytes() == live_bytes
    assert current.resolve() == env["v101"].resolve()


def test_r3_02_legacy_committed_manifest_requires_artifacts_and_version_file_match(
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    us_cfg = runtime / "config.us.json"
    us_cfg.write_text('{"market": "us"}\n', encoding="utf-8")
    staging = runtime / "upgrade_staging" / "1.0.0-to-1.0.1"
    staging.mkdir(parents=True)
    manifest_path = staging / "manifest.json"

    # Case A: Legacy committed manifest omitting "artifacts" MUST NOT be treated as settled!
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state": "committed",
                "committed": [{"live_path": str(us_cfg), "existed_before": True}],
            }
        ),
        encoding="utf-8",
    )
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"])) == 1

    # Case B: Complete legacy committed manifest WITH "artifacts", but dir named 1.0.1 has VERSION=1.0.0 -> MUST NOT pass!
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state": "committed",
                "artifacts": [{"live_path": str(us_cfg)}],
                "committed": [{"live_path": str(us_cfg), "existed_before": True}],
            }
        ),
        encoding="utf-8",
    )
    (env["v101"] / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    assert len(sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"])) == 1

    # Restoring VERSION=1.0.1 makes it corroborate cleanly!
    (env["v101"] / "VERSION").write_text("1.0.1\n", encoding="utf-8")
    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=env["v101"]) == []


@pytest.mark.parametrize("already_removed", ["options-monitor-upgrade.timer", "options-monitor-upgrade.service"])
def test_r3_04_om_root_upgrade_partial_retire_retry_exercises_real_read_preview(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    already_removed: str,
) -> None:
    import importlib.util
    from types import SimpleNamespace

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "om_root_upgrade.py"
    spec = importlib.util.spec_from_file_location(f"om_root_upgrade_r3_04_{already_removed}", script_path)
    assert spec is not None and spec.loader is not None
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)

    remaining = (
        "options-monitor-upgrade.service"
        if already_removed == "options-monitor-upgrade.timer"
        else "options-monitor-upgrade.timer"
    )
    units = tmp_path / "systemd"
    units.mkdir()
    releases = tmp_path / "releases"
    v_from = releases / "4.6.127"
    v_to = releases / "4.6.128"
    v_from.mkdir(parents=True)
    v_to.mkdir(parents=True)
    (v_from / "VERSION").write_text("4.6.127\n", encoding="utf-8")
    (v_to / "VERSION").write_text("4.6.128\n", encoding="utf-8")
    live = tmp_path / "current"
    live.symlink_to(v_from, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    profile_bytes = json.dumps(
        {
            "deploy_user": "liuxie",
            "service_provider": "systemd",
            "external_opend_units": sorted(entry.OPEN_D),
            "restart": {"command_prefix": ["sudo", "-n", "systemctl"], "services": ["options-monitor-trade-intake.service"]},
        }
    ).encode()
    profile_path = runtime / "service.profile.json"
    profile_path.write_bytes(profile_bytes)

    rem_path = units / remaining
    rem_path.write_bytes(f"[Unit]\nDescription=Remaining {remaining}\n".encode())
    rem_sha = entry.digest(rem_path.read_bytes())

    monkeypatch.setattr(entry, "UNITS", units)
    monkeypatch.setattr(entry, "LIVE", live)
    monkeypatch.setattr(entry, "RELEASES", releases)
    monkeypatch.setattr(entry, "RUNTIME", runtime)
    monkeypatch.setattr(entry, "PROFILE", profile_path)
    monkeypatch.setattr(entry, "safe_root_path", lambda path, kind: path.lstat())
    monkeypatch.setattr(entry, "child_options", lambda _acc, path=None, endpoint=None: {})
    monkeypatch.setattr(entry, "restricted", lambda args: list(args))

    extra_missing_on_actual: list[str] = []

    def _real_preview_subprocess_run(cmd, **kwargs):
        cwd = Path(kwargs.get("cwd") or ".")
        if cwd == v_from:
            # Real v4.6.127 drift reports the already-deleted half in missing_installed_units!
            data = {
                "checked": True,
                "confirmed": False,
                "external_opend_units": sorted(entry.OPEN_D),
                "extra_managed_units": [],
                "extra_managed_files": [],
                "missing_installed_units": [already_removed, *extra_missing_on_actual],
                "missing_managed_files": [],
                "mode_mismatched_managed_files": [],
                "activation_drift_units": [],
                "activation_unknown_units": [],
                "activation_preservation_conflicts": [],
                "mismatched_units": [],
                "mismatched_managed_files": [],
                "preserved_activation_units": [],
            }
        else:
            # Target Plan B release drift reports the remaining half in extra_managed_units!
            data = {
                "checked": True,
                "confirmed": False,
                "external_opend_units": sorted(entry.OPEN_D),
                "extra_managed_units": [remaining],
                "extra_managed_files": [],
                "missing_installed_units": [],
                "missing_managed_files": [],
                "mode_mismatched_managed_files": [],
                "activation_drift_units": [],
                "activation_unknown_units": [],
                "activation_preservation_conflicts": [],
                "mismatched_units": [],
                "mismatched_managed_files": [],
                "preserved_activation_units": [],
            }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "data": data}).encode(), stderr=b"")

    monkeypatch.setattr(entry.subprocess, "run", _real_preview_subprocess_run)
    monkeypatch.setattr(
        entry.subprocess,
        "check_output",
        lambda cmd, **_kw: (
            "LoadState=not-found\nUnitFileState=\nActiveState=inactive\n"
            if "LoadState" in " ".join(cmd)
            else f"Id={cmd[-1]}\nNames={cmd[-1]}\nConflicts=\nPropagatesStopTo=\n"
        ),
    )

    plan_path = tmp_path / "retry_plan.json"
    plan_payload = {
        "from": "4.6.127",
        "to": "4.6.128",
        "profile_sha256": entry.digest(profile_bytes),
        "files": {},
        "retire": {
            already_removed: "absent",
            remaining: rem_sha,
        },
    }
    plan_path.write_text(json.dumps(plan_payload), encoding="utf-8")
    plan_path.chmod(0o600)

    # Exercises REAL read_preview without stubbing it!
    account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid(), pw_dir=str(tmp_path), pw_name="liuxie")
    actual, target, parsed, restarts = entry.read_plan(plan_path, account)
    assert actual == v_from and target == v_to
    assert parsed["retire"] == plan_payload["retire"]
    assert not (restarts & entry.OPEN_D)

    # Any non-retired missing_installed_units on actual MUST STILL fail closed!
    extra_missing_on_actual.append("options-monitor-tick-us.timer")
    with pytest.raises(ValueError, match="missing_installed_units"):
        entry.read_plan(plan_path, account)


@pytest.mark.parametrize("drift_variant", ["missing_file", "comment_and_docstring_spoof"])
def test_r3_07_rollback_rejects_missing_service_drift_and_comment_spoofed_paused_units(
    tmp_path: Path,
    drift_variant: str,
) -> None:
    import src.application.service_upgrade as su

    env = _setup_two_releases(tmp_path, active="1.0.1")
    target_drift = env["v100"] / "src" / "application" / "service_drift.py"
    if drift_variant == "missing_file":
        if target_drift.exists():
            target_drift.unlink()
    else:
        target_drift.parent.mkdir(parents=True, exist_ok=True)
        target_drift.write_text(
            "# paused_units comment should NOT trick AST check\n"
            '"""paused_units docstring should NOT trick AST check"""\n'
            "def _activation_preservation_status(**kwargs):\n"
            "    return [], []\n",
            encoding="utf-8",
        )

    runtime = env["runtime"]
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "paused_units": ["options-monitor-tick-us.timer"],
                "services": [{"name": "options-monitor-tick-us.timer"}],
            }
        ),
        encoding="utf-8",
    )

    rb = su.service_rollback(
        repo_root=env["current"],
        runtime_root=runtime,
        releases_root=env["releases"],
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
    )
    assert rb["ok"] is False
    assert rb["status"] == "rollback_target_paused_units_unsupported"
    assert rb["changed"] is False
    assert env["current"].resolve() == env["v101"].resolve()


def test_r3_08_drift_reports_live_after_states_and_reconcile_rejects_provider_spoof_and_missing_after_axes(
    tmp_path: Path,
) -> None:
    from src.application.service_drift import service_drift
    from src.application.service_upgrade import (
        ServiceTransitionError,
        _reconcile_services_from_current_release,
    )

    # Part A: service_drift reports LIVE post-reconcile observed states, never echoing stale pre-switch input!
    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    sd = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    sd.mkdir()
    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    profile = json.loads(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
    )
    target = "options-monitor-tick-us.timer"
    profile["paused_units"] = [target]
    (runtime / "service.profile.json").write_text(json.dumps(profile), encoding="utf-8")
    _write_systemd_units_from_bundle(bundle, sd)

    # Pre-switch input claims disabled/inactive, but LIVE host state is unknown/inactive (conflict!).
    live_states = {target: {"UnitFileState": "masked", "ActiveState": "inactive", "LoadState": "loaded"}}
    runner = _stateful_systemd_runner(unit_states=live_states, unit_root=sd)
    drift_out = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=sd,
        activation_policy="preserve-existing",
        preserved_activation_states={target: {"activation_state": "masked", "active_state": "inactive"}},
        confirm=False,
        run_cmd=runner,
    )
    assert drift_out["preserved_activation_states"][target] == {
        "activation_state": "masked",
        "active_state": "inactive",
    }
    # Now mutate live state to unknown/inactive while input still says disabled/inactive -> MUST NOT echo disabled!
    live_states[target] = {"UnitFileState": "", "ActiveState": "inactive", "LoadState": "loaded"}
    drift_unknown = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=sd,
        activation_policy="preserve-existing",
        preserved_activation_states={target: {"activation_state": "disabled", "active_state": "inactive"}},
        confirm=False,
        run_cmd=runner,
    )
    assert drift_unknown["preserved_activation_states"][target]["activation_state"] == "unknown"

    # Part B: Caller knows provider="systemd"; child spoofing provider="launchd" MUST be rejected!
    frozen = {target: {"activation_state": "disabled", "active_state": "inactive"}}
    with pytest.raises(ServiceTransitionError, match="provider mismatch"):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "tool_name": "service.drift",
                        "ok": True,
                        "data": {
                            "checked": True,
                            "supported": True,
                            "provider": "launchd",
                            "summary": {"status": "ok", "ok": True},
                        },
                    }
                ),
                stderr="",
            ),
        )

    # Part C: Child echoing ONLY preserved_activation_states WITHOUT activation_states/active_states MUST be rejected!
    with pytest.raises(ServiceTransitionError, match="activation_states|after-state"):
        _reconcile_services_from_current_release(
            repo_link=tmp_path / "current",
            target_dir=repo,
            runtime=runtime,
            activation_policy="preserve-existing",
            preserved_activation_states=frozen,
            run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "tool_name": "service.drift",
                        "ok": True,
                        "data": {
                            "checked": True,
                            "supported": True,
                            "provider": "systemd",
                            "summary": {"status": "ok", "ok": True},
                            "preserved_activation_units": [target],
                            "preserved_activation_states": frozen,
                        },
                    }
                ),
                stderr="",
            ),
        )


def test_r3_09_rollback_retires_launchd_with_markers_or_orphan_and_unconditionally_probes_systemd_manager(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import plistlib
    from types import SimpleNamespace
    import src.application.service_lifecycle as sl_mod
    import src.application.service_upgrade as su

    # Case A & B: launchd with (a) profile markers AND (b) clean profile + orphan upgrade plist!
    for case_name, with_profile_markers in (("launchd_with_markers", True), ("launchd_orphan_clean_profile", False)):
        case_root = (tmp_path / case_name).resolve()
        env = _setup_two_releases(case_root, active="1.0.1")
        runtime = env["runtime"].resolve()
        current = env["current"]
        fake_home = (case_root / "home").resolve()
        agents = fake_home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        for folder in (fake_home, fake_home / "Library", agents, runtime):
            os.chmod(folder, 0o700)
        monkeypatch.setattr(sl_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(
            sl_mod,
            "_identity",
            lambda *_a, **_kw: SimpleNamespace(
                pw_uid=os.geteuid(),
                pw_gid=os.getegid(),
                pw_dir=str(fake_home),
                pw_name="testuser",
            ),
        )
        (runtime / "config.yaml").write_text(
            "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
            "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
            encoding="utf-8",
        )
        os.chmod(runtime / "config.yaml", 0o600)
        bundle = _render_bundle(current, runtime, target="launchd", accounts=["lx"], markets=["us"], config_yaml=runtime / "config.yaml")
        prof = json.loads(
            next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json")
        )
        prof["deploy_home"] = str(fake_home)
        prof["repo_root"] = str(current)
        prof["runtime_root"] = str(runtime)
        if with_profile_markers:
            prof["auto_upgrade"] = {"enabled": True, "schedule_beijing": "06:10"}
            prof["services"].append({"name": "com.options-monitor.upgrade"})
        prof_path = runtime / "service.profile.json"
        prof_path.write_text(json.dumps(prof), encoding="utf-8")
        os.chmod(prof_path, 0o600)

        orphan = agents / "com.options-monitor.upgrade.plist"
        orphan.write_bytes(
            plistlib.dumps(
                {
                    "Label": "com.options-monitor.upgrade",
                    "ProgramArguments": [str(current / "om"), "update", "apply"],
                    "WorkingDirectory": str(current),
                    "EnvironmentVariables": {"OM_RUNTIME_ROOT": str(runtime)},
                }
            )
        )
        os.chmod(orphan, 0o644)

        booted_out = False

        def _launchd_runner(cmd, **_kw):
            nonlocal booted_out
            joined = " ".join(str(x) for x in cmd)
            if "launchctl" not in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "print-disabled" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout='disabled services = {\n}\n', stderr="")
            if "bootout" in joined and "com.options-monitor.upgrade" in joined:
                booted_out = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "com.options-monitor.upgrade" in joined and not booted_out:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "state = not running\n"
                        f"path = {orphan}\n"
                        f"program = {current / 'om'}\n"
                        "environment = {\n"
                        f"    OM_RUNTIME_ROOT => {runtime}\n"
                        "}\n"
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 113, stdout="", stderr="Could not find service")

        seen_at_reconcile: dict[str, Any] = {}

        def _fake_reconcile(**_kw):
            doc = json.loads(prof_path.read_text(encoding="utf-8"))
            seen_at_reconcile["auto_upgrade"] = "auto_upgrade" in doc
            seen_at_reconcile["upgrade_in_services"] = any(
                (s.get("name") if isinstance(s, dict) else s) == "com.options-monitor.upgrade"
                for s in (doc.get("services") or [])
            )
            seen_at_reconcile["plist_exists"] = orphan.exists()
            return {"ok": True, "checked": True, "supported": True, "provider": "launchd", "summary": {"ok": True}}

        monkeypatch.setattr(su, "_reconcile_services_from_current_release", _fake_reconcile)
        monkeypatch.setattr(su, "_prepare_runtime_configs_for_release", lambda **_kw: {"status": "skipped"})
        monkeypatch.setattr(su, "_commit_prepared_runtime_configs", lambda **_kw: {"status": "skipped", "artifacts": []})
        monkeypatch.setattr(su, "_validate_committed_runtime_configs", lambda **_kw: [])
        monkeypatch.setattr(su, "_preflight_service_transition", lambda **_kw: None)

        rb = su.service_rollback(
            repo_root=current,
            runtime_root=runtime,
            releases_root=env["releases"],
            to_version="1.0.0",
            confirm=True,
            restart_services=False,
            run_cmd=_launchd_runner,
        )
        assert rb["ok"] is True, (case_name, rb)
        assert booted_out is True, case_name
        assert seen_at_reconcile == {
            "auto_upgrade": False,
            "upgrade_in_services": False,
            "plist_exists": False,
        }, (case_name, seen_at_reconcile)

    # Case C: systemd with CLEAN profile (no markers) + NO unit files on disk, yet manager still has loaded unit ->
    # MUST unconditionally probe systemd manager and block/retire!
    sd_root = tmp_path / "sd_case"
    env_sd = _setup_two_releases(sd_root, active="1.0.1")
    rt_sd = env_sd["runtime"]
    sd_units = sd_root / "systemd"
    sd_units.mkdir()
    monkeypatch.setenv("OM_SYSTEMD_UNIT_ROOT", str(sd_units))
    bundle_sd = _render_bundle(env_sd["current"], rt_sd, accounts=["lx"], markets=["us"])
    (rt_sd / "service.profile.json").write_text(
        next(item["content"] for item in bundle_sd["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle_sd, sd_units)
    # No upgrade unit files on disk and no auto_upgrade in profile, yet systemd still reports timer loaded/active!
    states_sd = {
        "options-monitor-upgrade.timer": {
            "LoadState": "loaded",
            "UnitFileState": "enabled",
            "ActiveState": "active",
        },
        "options-monitor-upgrade.service": {
            "LoadState": "not-found",
            "UnitFileState": "",
            "ActiveState": "inactive",
        },
    }
    calls_sd: list[list[str]] = []
    runner_sd = _stateful_systemd_runner(
        unit_states=states_sd,
        unit_root=sd_units,
        calls=calls_sd,
        force_loaded_after_reload={"options-monitor-upgrade.timer"},
    )
    rb_sd = su.service_rollback(
        repo_root=env_sd["current"],
        runtime_root=rt_sd,
        releases_root=env_sd["releases"],
        to_version="1.0.0",
        confirm=True,
        restart_services=False,
        run_cmd=runner_sd,
    )
    assert rb_sd["ok"] is False
    assert rb_sd["status"] == "rollback_retirement_failed"
    assert env_sd["current"].resolve() == env_sd["v101"].resolve()
    assert any("show" in cmd and "options-monitor-upgrade.timer" in cmd for cmd in calls_sd)


def test_r3_11_guard_rename_and_recreate_blocks_both_plain_and_stale_token_subprocesses(
    tmp_path: Path,
) -> None:
    from src.application.file_locks import service_transition_lock, transition_lock_child_env

    runtime = (tmp_path / "runtime").resolve()
    runtime.mkdir()
    repo_root = Path(__file__).resolve().parents[1]
    guard = runtime / "locks" / "upgrade.lock.guard"

    with service_transition_lock(runtime):
        stale_child_env = {**os.environ, **transition_lock_child_env(runtime), "PYTHONPATH": str(repo_root)}
        plain_child_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"OM_TRANSITION_LOCK_TOKEN", "OM_TRANSITION_LOCK_RUNTIME_ROOT"}
        }
        plain_child_env["PYTHONPATH"] = str(repo_root)

        # Simulate hostile/accidental rename + fresh file creation at upgrade.lock.guard while parent holds lock!
        moved = guard.with_name("upgrade.lock.guard.moved")
        guard.rename(moved)
        guard.write_text("", encoding="utf-8")

        probe_code = (
            "from pathlib import Path\n"
            "from src.application.agent_tool_contracts import AgentToolError\n"
            "from src.application.file_locks import service_transition_lock\n"
            "try:\n"
            f"    with service_transition_lock(Path({str(runtime)!r})):\n"
            "        raise SystemExit(99)\n"
            "except AgentToolError as exc:\n"
            "    assert exc.code == 'RESOURCE_BUSY', exc.code\n"
        )
        try:
            for label, env_map in (("plain_subprocess", plain_child_env), ("stale_token_subprocess", stale_child_env)):
                proc = subprocess.run(
                    [sys.executable, "-c", probe_code],
                    cwd=repo_root,
                    env=env_map,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                assert proc.returncode == 0, f"{label} bypassed renamed guard: {proc.stderr}"
        finally:
            moved.unlink(missing_ok=True)


def test_r3_12_legacy_rolled_back_requires_target_dir_eq_active_dir_and_healthy_service_health(
    tmp_path: Path,
) -> None:
    from src.application.service_upgrade import service_rollback, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    # Create a distinct copy directory that ALSO has VERSION=1.0.1, but is NOT env["v101"].resolve()!
    other_101 = tmp_path / "other_copy_101"
    other_101.mkdir()
    (other_101 / "VERSION").write_text("1.0.1\n", encoding="utf-8")

    # Case A: target_dir != active_release_dir -> rejected in BOTH preview and confirm!
    write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "rolled_back",
            "confirmed": True,
            "changed": True,
            "repo_root_is_symlink": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "target_dir": str(other_101),
        },
    )
    for confirm_flag in (False, True):
        rb = service_rollback(
            repo_root=env["current"],
            runtime_root=env["runtime"],
            releases_root=env["releases"],
            to_version=None,
            confirm=confirm_flag,
            restart_services=False,
        )
        assert rb["ok"] is False and rb["status"] == "no_rollback_target" and rb["changed"] is False

    # Case B: service_health.ok == False -> rejected in BOTH preview and confirm!
    write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "rolled_back",
            "confirmed": True,
            "changed": True,
            "repo_root_is_symlink": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "target_dir": str(env["v101"]),
            "service_health": {"ok": False, "status": "degraded", "checks": []},
        },
    )
    for confirm_flag in (False, True):
        rb = service_rollback(
            repo_root=env["current"],
            runtime_root=env["runtime"],
            releases_root=env["releases"],
            to_version=None,
            confirm=confirm_flag,
            restart_services=False,
        )
        assert rb["ok"] is False and rb["status"] == "no_rollback_target" and rb["changed"] is False


@pytest.mark.parametrize(
    "health_payload",
    [
        {
            "ok": True,
            "status": "ok",
            "checks": [
                {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": True, "stdout": "inactive"},
            ],
            "failed_checks": [],
        },
        {
            "ok": True,
            "status": "ok",
            "checks": [
                {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": True, "stdout": "failed"},
            ],
            "failed_checks": [],
        },
        {
            "ok": True,
            "status": "ok",
            "checks": [
                {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": True, "stdout": "active", "returncode": 3},
            ],
            "failed_checks": [],
        },
        {
            "ok": True,
            "status": "ok",
            "checks": [
                {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": True, "stdout": "active"},
            ],
            "failed_checks": ["is-active"],
        },
    ],
)
def test_r3_13_verify_rejects_contradictory_is_active_stdout_and_string_failed_checks(
    tmp_path: Path,
    health_payload: dict[str, Any],
) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file
    from src.application.service_upgrade import service_upgrade_verify, write_upgrade_status

    env = _setup_two_releases(tmp_path, active="1.0.1")
    runtime = env["runtime"]
    current = env["current"]
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    build_yaml_runtime_config_file(
        repo_root=Path(__file__).resolve().parents[1],
        config_path=yaml_path,
        market="us",
        output_config_path=runtime / "config.us.json",
    )
    cfg_doc = json.loads((runtime / "config.us.json").read_text(encoding="utf-8"))
    cfg_doc.setdefault("_generated", {})["version"] = "1.0.1"
    (runtime / "config.us.json").write_text(json.dumps(cfg_doc), encoding="utf-8")
    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us"],
                "config_paths": {"us": str(runtime / "config.us.json")},
                "restart": {"services": ["options-monitor-trade-intake.service"]},
            }
        ),
        encoding="utf-8",
    )
    write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "current_version": "1.0.0",
            "target_version": "1.0.1",
            "service_health": health_payload,
        },
    )
    ver = service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert ver["services"]["ok"] is False
    assert ver["services"]["status"] == "error"
    assert ver["ok"] is False
    assert ver["status"] == "attention_required"


def _write_legacy_committed_manifest(
    runtime: Path,
    stage_name: str,
    live_paths: list[Path],
    *,
    extra: dict[str, Any] | None = None,
    include_artifacts: bool = True,
    committed_override: list[dict[str, Any]] | None = None,
) -> Path:
    staging = runtime / "upgrade_staging" / stage_name
    backups = staging / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    artifacts: list[dict[str, Any]] = []
    committed: list[dict[str, Any]] = []
    for idx, live_path in enumerate(live_paths):
        backup = backups / f"{idx}-{live_path.name}"
        backup.write_text('{"backup": true}\n', encoding="utf-8")
        artifacts.append({"kind": "runtime_config", "live_path": str(live_path)})
        committed.append(
            {
                "kind": "runtime_config",
                "live_path": str(live_path),
                "existed_before": True,
                "live_mode": 0o600,
                "backup_path": str(backup),
            }
        )
    payload: dict[str, Any] = {
        "schema_version": 1,
        "state": "committed",
        "committed": committed_override if committed_override is not None else committed,
    }
    if include_artifacts:
        payload["artifacts"] = artifacts
    if extra:
        payload.update(extra)
    manifest_path = staging / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def _setup_versioned_releases(
    tmp_path: Path,
    versions: tuple[str, ...],
    *,
    active: str,
) -> dict[str, Any]:
    install = tmp_path / "opt" / "options-monitor"
    releases = install / "releases"
    release_dirs: dict[str, Path] = {}
    for ver in versions:
        rel = releases / ver
        _write_upgrade_release_skeleton(rel, ver)
        _create_fake_venv_python_at(rel / ".venv")
        (rel / "domain" / "domain").mkdir(parents=True, exist_ok=True)
        (rel / "domain" / "domain" / "close_advice.py").write_text(
            "def evaluate_close_advice(inp): return {}\n", encoding="utf-8"
        )
        release_dirs[ver] = rel
    current = install / "current"
    current.symlink_to(release_dirs[active], target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    return {
        "install": install,
        "releases": releases,
        "release_dirs": release_dirs,
        "current": current,
        "runtime": runtime,
    }


def test_legacy_committed_manifests_allow_superseded_history_and_current_active(
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc

    env = _setup_versioned_releases(tmp_path, ("4.6.126", "4.6.127", "4.6.129"), active="4.6.127")
    runtime: Path = env["runtime"]
    v46127: Path = env["release_dirs"]["4.6.127"]
    v46129: Path = env["release_dirs"]["4.6.129"]

    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text('{"market": "us"}\n', encoding="utf-8")
    hk_cfg.write_text('{"market": "hk"}\n', encoding="utf-8")

    # Multi-generation legacy committed manifests: older forward, older rollback, and active transition.
    _write_legacy_committed_manifest(runtime, "4.6.124-to-4.6.125", [us_cfg, hk_cfg])
    _write_legacy_committed_manifest(runtime, "4.6.106-to-4.6.105", [us_cfg])
    _write_legacy_committed_manifest(runtime, "4.6.126-to-4.6.127", [us_cfg, hk_cfg])

    # Active 4.6.127: all three settled manifests must pass (2 superseded + 1 current).
    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=v46127) == []
    # After upgrading to 4.6.129: all three (including 4.6.126-to-4.6.127) are strictly superseded and pass.
    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=v46129) == []

    # Without active_release_dir, confirmed upgraded status corroborates reference_ver too.
    status_46127 = {
        "ok": True,
        "status": "upgraded",
        "confirmed": True,
        "changed": True,
        "symlink_switched": True,
        "current_version": "4.6.126",
        "target_version": "4.6.127",
    }
    status_46129 = {
        "ok": True,
        "status": "upgraded",
        "confirmed": True,
        "changed": True,
        "symlink_switched": True,
        "current_version": "4.6.127",
        "target_version": "4.6.129",
    }
    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=None, upgrade_status=status_46127) == []
    assert sc.find_pending_upgrade_manifests(runtime, active_release_dir=None, upgrade_status=status_46129) == []


def test_legacy_committed_manifests_block_interrupted_transitions_and_malformed_inputs(
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc

    def _fresh_case(name: str) -> tuple[Path, Path, Path, Path]:
        case_root = tmp_path / name
        env = _setup_versioned_releases(case_root, ("4.6.126", "4.6.127", "4.6.129"), active="4.6.127")
        rt: Path = env["runtime"]
        us = rt / "config.us.json"
        hk = rt / "config.hk.json"
        us.write_text('{"market": "us"}\n', encoding="utf-8")
        hk.write_text('{"market": "hk"}\n', encoding="utf-8")
        return rt, env["release_dirs"]["4.6.127"], us, hk

    # 1. Interrupted legacy rollback 4.6.127-to-4.6.126 while active is still 4.6.127 -> BLOCKED (from == ref).
    rt, v46127, us, _hk = _fresh_case("interrupted_rollback")
    _write_legacy_committed_manifest(rt, "4.6.127-to-4.6.126", [us])
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 2. Interrupted forward upgrade 4.6.127-to-4.6.129 while active is still 4.6.127 -> BLOCKED (to > ref).
    rt, v46127, us, _hk = _fresh_case("interrupted_forward")
    _write_legacy_committed_manifest(rt, "4.6.127-to-4.6.129", [us])
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 3. Cross-version interrupted rollback 4.6.129-to-4.6.126 while active is 4.6.127 -> BLOCKED (from > ref).
    rt, v46127, us, _hk = _fresh_case("cross_rollback")
    _write_legacy_committed_manifest(rt, "4.6.129-to-4.6.126", [us])
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 4. Same-version A->A -> BLOCKED.
    rt, v46127, us, _hk = _fresh_case("same_version")
    _write_legacy_committed_manifest(rt, "4.6.127-to-4.6.127", [us])
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 5. Directory name 4.6.127 contradicts VERSION=4.6.126 -> BLOCKED even for superseded manifest.
    rt, v46127, us, _hk = _fresh_case("version_mismatch")
    _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [us])
    (v46127 / "VERSION").write_text("4.6.126\n", encoding="utf-8")
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 6. Missing artifacts -> BLOCKED.
    rt, v46127, us, _hk = _fresh_case("missing_artifacts")
    _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [us], include_artifacts=False)
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 7. Duplicate committed [us, us] masking hk -> BLOCKED.
    rt, v46127, us, hk = _fresh_case("duplicate_committed")
    _write_legacy_committed_manifest(
        rt,
        "4.6.124-to-4.6.125",
        [us, hk],
        committed_override=[
            {"kind": "runtime_config", "live_path": str(us), "existed_before": True},
            {"kind": "runtime_config", "live_path": str(us), "existed_before": True},
        ],
    )
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 8. Invalid version directory names -> BLOCKED.
    for idx, bad_stage in enumerate(("foo-to-bar", "4.6.124-to-4.6.125-to-4.6.126", "vv4.6.124-to-4.6.125")):
        rt, v46127, us, _hk = _fresh_case(f"bad_stage_{idx}")
        _write_legacy_committed_manifest(rt, bad_stage, [us])
        assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 9. Modern Plan B manifest carrying operation/previous_version/target_version -> BLOCKED.
    for key, val in (("operation", "upgrade"), ("previous_version", "4.6.124"), ("target_version", "4.6.125")):
        rt, v46127, us, _hk = _fresh_case(f"modern_{key}")
        _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [us], extra={key: val})
        assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 10. Pending transitional upgrade_status -> BLOCKED.
    rt, v46127, us, _hk = _fresh_case("transitional_status")
    _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [us])
    assert (
        len(
            sc.find_pending_upgrade_manifests(
                rt,
                active_release_dir=v46127,
                upgrade_status={"status": "committed_pending_verify", "ok": True},
            )
        )
        == 1
    )

    # 11. Missing live file or symlink live_path -> BLOCKED even for superseded manifest.
    rt, v46127, us, _hk = _fresh_case("missing_live_file")
    _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [us])
    us.unlink()
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    rt, v46127, us, hk = _fresh_case("symlink_live_file")
    symlink_cfg = rt / "config.sym.json"
    symlink_cfg.symlink_to(us)
    _write_legacy_committed_manifest(rt, "4.6.124-to-4.6.125", [symlink_cfg])
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1

    # 12. Only artifacts[0].live_path is a symlink alias pointing to regular committed[0].live_path -> BLOCKED.
    rt, v46127, us, _hk = _fresh_case("artifact_symlink_alias")
    artifact_alias = rt / "config.us.alias.json"
    artifact_alias.symlink_to(us)
    _write_legacy_committed_manifest(
        rt,
        "4.6.124-to-4.6.125",
        [artifact_alias],
        committed_override=[
            {"kind": "runtime_config", "live_path": str(us), "existed_before": True},
        ],
    )
    assert len(sc.find_pending_upgrade_manifests(rt, active_release_dir=v46127)) == 1


def test_superseded_legacy_manifests_pass_upgrade_preview_verify_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_cleanup as sc
    import src.application.service_upgrade as su
    from src.application.config_yaml import build_yaml_runtime_config_file

    env = _setup_versioned_releases(tmp_path, ("4.6.126", "4.6.127", "4.6.129"), active="4.6.127")
    runtime: Path = env["runtime"]
    current: Path = env["current"]
    releases: Path = env["releases"]

    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        "accounts:\n  lx:\n    type: futu\n    futu_account_id: '123456'\n"
        "markets:\n  us:\n    accounts: [lx]\n    symbols: [NVDA]\n",
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=Path(__file__).resolve().parents[1],
        config_path=yaml_path,
        market="us",
        output_config_path=us_cfg,
    )
    cfg_doc = json.loads(us_cfg.read_text(encoding="utf-8"))
    cfg_doc.setdefault("_generated", {})["version"] = "4.6.127"
    us_cfg.write_text(json.dumps(cfg_doc), encoding="utf-8")

    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "markets": ["us"],
                "config_paths": {"us": str(us_cfg)},
                "restart": {"services": ["options-monitor-trade-intake.service"]},
            }
        ),
        encoding="utf-8",
    )
    su.write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "current_version": "4.6.126",
            "target_version": "4.6.127",
            "service_health": {
                "ok": True,
                "status": "ok",
                "checks": [
                    {
                        "service": "options-monitor-trade-intake.service",
                        "check": "is-active",
                        "ok": True,
                        "stdout": "active",
                        "returncode": 0,
                    }
                ],
                "failed_checks": [],
            },
        },
    )

    # Seed multi-generation legacy committed manifests mirroring production upgrade_staging/.
    _write_legacy_committed_manifest(runtime, "4.6.124-to-4.6.125", [us_cfg])
    _write_legacy_committed_manifest(runtime, "4.6.106-to-4.6.105", [us_cfg])
    _write_legacy_committed_manifest(runtime, "4.6.126-to-4.6.127", [us_cfg])

    # 1. service_upgrade preview succeeds without pending_upgrade_recovery_required.
    monkeypatch.setattr(
        su,
        "service_upgrade_check",
        lambda **_kw: {
            "ok": True,
            "status": "checked",
            "current_version": "4.6.127",
            "latest_version": "4.6.129",
            "release_tag": "v4.6.129",
            "upgrade_available": True,
        },
    )
    preview = su.service_upgrade(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        target_version="4.6.129",
        confirm=False,
        restart_services=False,
        run_cmd=_fake_upgrade_release_runner(tags=("4.6.126", "4.6.127", "4.6.129"), version="4.6.129", materialize=False),
    )
    assert preview["status"] != "pending_upgrade_recovery_required", preview
    assert preview["ok"] is True, preview
    assert preview["status"] == "dry_run", preview

    # 2. update verify passes cleanly on 4.6.127.
    ver_before = su.service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert ver_before["ok"] is True, ver_before
    assert ver_before["status"] == "ok", ver_before
    assert not ver_before.get("pending_manifests")

    # 3. service_cleanup preview & apply pass cleanly on 4.6.127.
    clean_preview = sc.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        confirm=False,
    )
    assert clean_preview["ok"] is True, clean_preview
    assert clean_preview["status"] != "pending_upgrade_recovery_required"

    # 4. After switching current -> 4.6.129, 4.6.126-to-4.6.127 also becomes superseded history and verify/cleanup pass.
    current.unlink()
    current.symlink_to(env["release_dirs"]["4.6.129"], target_is_directory=True)
    cfg_doc["_generated"]["version"] = "4.6.129"
    us_cfg.write_text(json.dumps(cfg_doc), encoding="utf-8")
    su.write_upgrade_status(
        runtime_root=runtime,
        payload={
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "current_version": "4.6.127",
            "target_version": "4.6.129",
            "service_health": {
                "ok": True,
                "status": "ok",
                "checks": [
                    {
                        "service": "options-monitor-trade-intake.service",
                        "check": "is-active",
                        "ok": True,
                        "stdout": "active",
                        "returncode": 0,
                    }
                ],
                "failed_checks": [],
            },
        },
    )
    ver_after = su.service_upgrade_verify(repo_root=current, runtime_root=runtime, check_latest=False)
    assert ver_after["ok"] is True, ver_after
    assert not ver_after.get("pending_manifests")

    clean_after = sc.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        confirm=True,
    )
    assert clean_after["ok"] is True, clean_after
    assert clean_after["status"] != "pending_upgrade_recovery_required"


# ---------------------------------------------------------------------------
# Linux live systemd prefetch without LoadState & uncached drift reads
# ---------------------------------------------------------------------------


def test_live_linux_build_drift_retired_units_not_false_positive_without_load_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_drift as sd
    from src.application.service_deploy import RETIRED_AUTO_UPGRADE_UNITS

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()

    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    (runtime / "service.profile.json").write_text(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle, systemd_root)

    retired_systemd_units = sorted(
        name for name in RETIRED_AUTO_UPGRADE_UNITS if name.endswith((".timer", ".service"))
    )
    seen_probe_units: list[list[str]] = []
    show_calls: list[list[str]] = []

    def _fake_systemd_properties(names: list[str], **_kwargs: Any) -> dict[str, dict[str, str]]:
        seen_probe_units.append(list(names))
        result: dict[str, dict[str, str]] = {}
        for name in names:
            if name in retired_systemd_units:
                # Matches real Linux _SYSTEMD_STATUS_FIELDS (Id,ActiveState,UnitFileState,Result,ExecMainStatus):
                # LoadState is intentionally absent.
                result[name] = {
                    "Id": name,
                    "ActiveState": "inactive",
                    "UnitFileState": "",
                    "Result": "success",
                    "ExecMainStatus": "0",
                }
            else:
                result[name] = {
                    "Id": name,
                    "ActiveState": "active",
                    "UnitFileState": "enabled",
                    "Result": "success",
                    "ExecMainStatus": "0",
                }
        return result

    def _fake_subprocess_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(part) for part in command]
        show_calls.append(cmd)
        assert cmd[:4] == [
            "systemctl",
            "show",
            "--property=LoadState,UnitFileState,ActiveState",
            "--",
        ], cmd
        assert cmd[4] in retired_systemd_units
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="LoadState=not-found\nUnitFileState=\nActiveState=inactive\n",
            stderr="",
        )

    monkeypatch.setattr(sd, "_live_systemctl_enabled", lambda _ctx: True)
    monkeypatch.setattr(sd, "_systemd_properties", _fake_systemd_properties)
    monkeypatch.setattr(sd.subprocess, "run", _fake_subprocess_run)

    # Do NOT pass run_cmd so run_cmd_injected=False exercises the real Linux prefetch path.
    out = sd.service_drift(
        repo_root=repo,
        runtime_root=runtime,
        systemd_unit_root=systemd_root,
        confirm=False,
    )
    assert out["retired_still_loaded_units"] == [], out
    assert out["summary"]["ok"] is True, out
    assert len(seen_probe_units) == 1
    assert not (set(seen_probe_units[0]) & set(retired_systemd_units))
    assert sorted(cmd[4] for cmd in show_calls) == retired_systemd_units


def test_retired_unit_still_loaded_falls_back_when_prefetched_properties_lack_load_state() -> None:
    from src.application.service_drift import _retired_unit_still_loaded_in_manager

    unit_name = "options-monitor-upgrade.timer"
    base_ctx = {
        "profile": {},
        "systemd_properties": {
            unit_name: {
                "Id": unit_name,
                "ActiveState": "inactive",
                "UnitFileState": "",
                "Result": "success",
                "ExecMainStatus": "0",
            }
        },
    }

    # 1. Missing LoadState in prefetched dict falls back to systemctl show and allows absent unit.
    calls: list[list[str]] = []

    def _not_found_runner(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(part) for part in command]
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="LoadState=not-found\nUnitFileState=\nActiveState=inactive\n",
            stderr="",
        )

    assert _retired_unit_still_loaded_in_manager(base_ctx, unit_name, run_cmd=_not_found_runner) is False
    assert calls == [["systemctl", "show", "--property=LoadState,UnitFileState,ActiveState", "--", unit_name]]

    # 2. Fallback strictly blocks loaded/error/masked/bad-setting/stub/missing/empty LoadState.
    blocking_outputs = [
        "LoadState=loaded\nUnitFileState=disabled\nActiveState=inactive\n",
        "LoadState=error\nUnitFileState=\nActiveState=inactive\n",
        "LoadState=masked\nUnitFileState=masked\nActiveState=inactive\n",
        "LoadState=bad-setting\nUnitFileState=\nActiveState=inactive\n",
        "LoadState=stub\nUnitFileState=\nActiveState=inactive\n",
        "UnitFileState=\nActiveState=inactive\n",
        "LoadState=\nUnitFileState=\nActiveState=inactive\n",
    ]
    for stdout in blocking_outputs:
        blocking_calls: list[list[str]] = []

        def _blocking_runner(
            command: list[str],
            *,
            _stdout: str = stdout,
            _log: list[list[str]] = blocking_calls,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            cmd = [str(part) for part in command]
            _log.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=_stdout, stderr="")

        assert _retired_unit_still_loaded_in_manager(base_ctx, unit_name, run_cmd=_blocking_runner) is True, stdout
        assert blocking_calls == [
            ["systemctl", "show", "--property=LoadState,UnitFileState,ActiveState", "--", unit_name]
        ]

    # 3. Explicitly injected dict WITH LoadState is honored without invoking systemctl.
    def _never_called(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"unexpected subprocess call: {command}")

    assert (
        _retired_unit_still_loaded_in_manager(
            {
                "profile": {},
                "systemd_properties": {
                    unit_name: {"LoadState": "not-found", "UnitFileState": "", "ActiveState": "inactive"}
                },
            },
            unit_name,
            run_cmd=_never_called,
        )
        is False
    )
    assert (
        _retired_unit_still_loaded_in_manager(
            {
                "profile": {},
                "systemd_properties": {
                    unit_name: {"LoadState": "", "UnitFileState": "", "ActiveState": "inactive"}
                },
            },
            unit_name,
            run_cmd=_never_called,
        )
        is True
    )


def test_build_drift_requests_uncached_systemd_properties(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.application.service_deploy as sdep
    import src.application.service_drift as sd

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    systemd_root.mkdir()

    bundle = _render_bundle(repo, runtime, accounts=["lx"], markets=["us"])
    (runtime / "service.profile.json").write_text(
        next(item["content"] for item in bundle["files"] if item["relative_path"] == "service.profile.json"),
        encoding="utf-8",
    )
    _write_systemd_units_from_bundle(bundle, systemd_root)

    target_timer = "options-monitor-tick-us.timer"
    unit_states: dict[str, dict[str, str]] = {
        target_timer: {"UnitFileState": "disabled", "ActiveState": "inactive", "LoadState": "loaded"},
    }
    stateful_runner = _stateful_systemd_runner(unit_states=unit_states, unit_root=systemd_root)

    def _batch_show_runner(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(part) for part in command]
        sep_idx = cmd.index("--")
        names = cmd[sep_idx + 1 :]
        sections: list[str] = []
        for name in names:
            st = unit_states.get(name, {"UnitFileState": "enabled", "ActiveState": "active"})
            sections.append(
                "\n".join(
                    [
                        f"Id={name}",
                        f"ActiveState={st.get('ActiveState', 'active')}",
                        f"UnitFileState={st.get('UnitFileState', 'enabled')}",
                        "Result=success",
                        "ExecMainStatus=0",
                    ]
                )
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="\n\n".join(sections) + "\n", stderr="")

    recorded_kwargs: list[dict[str, Any]] = []
    real_systemd_properties = sdep._systemd_properties

    def _spy_systemd_properties(names: list[str], **kwargs: Any) -> dict[str, dict[str, str]]:
        recorded_kwargs.append(dict(kwargs))
        return real_systemd_properties(names, run_cmd=_batch_show_runner, **kwargs)

    monkeypatch.setattr(sd, "_live_systemctl_enabled", lambda _ctx: True)
    monkeypatch.setattr(sd, "_systemd_properties", _spy_systemd_properties)
    monkeypatch.setattr(sd.subprocess, "run", stateful_runner)

    # Inside an active _service_status_read_scope, after=_build_drift(initial) must NOT reuse stale before cache.
    with sdep._service_status_read_scope():
        out = sd.service_drift(
            repo_root=repo,
            runtime_root=runtime,
            systemd_unit_root=systemd_root,
            confirm=True,
        )

    assert len(recorded_kwargs) >= 2
    assert all(call.get("use_cache") is False for call in recorded_kwargs), recorded_kwargs
    assert out["before"]["activation_states"][target_timer] == "disabled"
    assert out["activation_states"][target_timer] == "enabled"
    assert out["active_states"][target_timer] == "active"
    assert out["summary"]["ok"] is True, out
