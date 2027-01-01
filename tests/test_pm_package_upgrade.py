"""Built-in PM & config-driven Longbridge SDK upgrade boundary tests (offline)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from src.application import runtime_bundle
from src.application import service_upgrade as upgrade
from tests.service_deploy_test_support import (
    _create_fake_venv_python_at,
    _fake_dependency_wheel,
    _write_runtime_target_with_server_deps,
)


ROOT = Path(__file__).resolve().parents[1]


class OfflineRuntime:
    def __init__(self, previous: Path, installed: bool = False, longbridge: bool = False):
        self.previous = previous
        self.installed = installed
        self.commands: list[list[str]] = []
        self.feishu_installs: list[list[str]] = []
        self.lb_installs: list[list[str]] = []
        self.pm_validation_fails = False
        self.lb_validation_fails = False
        self.feishu_validation_fails = False
        self.probe_output = json.dumps({"available": installed, "source": "managed" if installed else None})
        self.uv_fails = False

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        stdout, status = "ok\n", 0
        if command[0] == str(self.previous / ".venv/bin/python"):
            stdout = self.probe_output
        elif command[:3] == [sys.executable, "-m", "venv"] or command[:2] == ["uv", "venv"]:
            _create_fake_venv_python_at(Path(command[-1]))
        elif "wheel" in command and "--wheel-dir" in command:
            if "requirements/feishu.txt" in command:
                self.feishu_installs.append(list(command))
            if "requirements/longbridge.txt" in command:
                self.lb_installs.append(list(command))
            _fake_dependency_wheel(command)
        elif "install" in command:
            if "requirements/feishu.txt" in command:
                self.feishu_installs.append(list(command))
            if "requirements/longbridge.txt" in command:
                self.lb_installs.append(list(command))
            if command[0] == "uv" and self.uv_fails:
                status = 1
        elif command[1:3] == ["-m", "ensurepip"] or ("pip" in command and command[-1] == "check"):
            pass
        elif command == ["sh", "-lc", "command -v uv"]:
            stdout = "/offline/uv\n"
        elif "-c" in command:
            code = command[command.index("-c") + 1]
            if "detect_retired_plugin_distributions" in code:
                status = int(self.pm_validation_fails or self.lb_validation_fails or self.feishu_validation_fails)
        elif command in (["./om", "--version", "--json"], ["./om", "--schema"]) or command[1:2] == ["scripts/release_check.py"]:
            pass
        else:
            pytest.fail(f"Unexpected external command: {command}")
        return subprocess.CompletedProcess(command, status, stdout=stdout, stderr="offline failure" if status else "")


@pytest.fixture
def transition(monkeypatch, tmp_path):
    previous, target = tmp_path / "releases/1.0.0", tmp_path / "releases/1.0.1"
    for release in (previous, target):
        _write_runtime_target_with_server_deps(release)
        (release / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (previous / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _create_fake_venv_python_at(previous / ".venv")
    current = tmp_path / "current"
    current.symlink_to(previous, target_is_directory=True)
    monkeypatch.setenv("OM_UPGRADE_INSTALLER", "pip")
    monkeypatch.setattr(upgrade, "service_upgrade_check", lambda **_: {
        "ok": True, "latest_version": "1.0.1", "release_tag": "v1.0.1",
    })
    monkeypatch.setattr(upgrade, "_materialize_release_from_git_cache", lambda **_: {"method": "fixture"})
    events = []
    monkeypatch.setattr(upgrade, "_prepare_runtime_configs_for_release", lambda **_: events.append("configs") or {})
    monkeypatch.setattr(upgrade, "_commit_prepared_runtime_configs", lambda **_: {})
    monkeypatch.setattr(upgrade, "_validate_committed_runtime_configs", lambda **_: [])
    monkeypatch.setattr(
        upgrade,
        "_reconcile_services_from_current_release",
        lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}},
    )
    return previous, target, current, events


def _upgrade(transition, runner):
    previous, target, current, events = transition
    return upgrade.service_upgrade(
        repo_root=current, runtime_root=current.parent / "runtime", releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        restart_services=False, run_cmd=runner,
    )


def _write_longbridge_config(current: Path, *, enabled: bool) -> Path:
    runtime = current.parent / "runtime"
    runtime.mkdir(exist_ok=True)
    cfg = runtime / "config.yaml"
    if enabled:
        cfg.write_text(
            "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
            encoding="utf-8",
        )
    else:
        cfg.write_text(
            "accounts:\n  lx:\n    type: futu\nmarkets:\n  us:\n    accounts: [lx]\n",
            encoding="utf-8",
        )
    return cfg


def _bundled_runtime(release: Path) -> None:
    python = release / runtime_bundle.PYTHON
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    (release / "om").write_text("#!/bin/sh\nexit 0\n")
    (release / "SKILL.md").write_text("# OM Skill\n")
    version = (release / "VERSION").read_text().strip()
    platform_name = runtime_bundle.current_platform()
    manifest = {
        "schema_version": 1, "kind": "options-monitor-runtime", "version": version,
        "tag": f"v{version}", "commit": "a" * 40, "repository": runtime_bundle.REPOSITORY,
        "platform": platform_name, "minimum_system": runtime_bundle.MINIMUM_SYSTEMS[platform_name],
        "python": {
            "executable": runtime_bundle.PYTHON, "version": "3.12.12", "sha256": "b" * 64,
            "source_url": "https://github.com/astral-sh/python-build-standalone/releases/download/test/python.tar.gz",
        },
        "dependencies": {"fixture": "1.0.0"},
        "files": {path.relative_to(release).as_posix(): runtime_bundle.sha256(path)
                  for path in release.rglob("*") if path.is_file()},
    }
    (release / runtime_bundle.MANIFEST).write_text(json.dumps(manifest))


@pytest.mark.parametrize("pm_enabled", [False, True])
def test_builtin_pm_never_triggers_external_wheel_install(transition, pm_enabled):
    previous, target, current, _ = transition
    runtime = current.parent / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "config.yaml").write_text(
        f"accounts:\n  lx:\n    type: futu\nmarkets:\n  us:\n    accounts: [lx]\nportfolio_management:\n  enabled: {str(pm_enabled).lower()}\n",
        encoding="utf-8",
    )
    runner = OfflineRuntime(previous)
    result = _upgrade(transition, runner)
    assert result["ok"], result
    assert current.resolve() == target
    assert not any("plugins/" in " ".join(cmd) for cmd in runner.commands)
    assert runner.lb_installs == []
    assert runner.feishu_installs == []


@pytest.mark.parametrize("mode,uv_fails", [("pip", False), ("uv", False), ("auto", True)])
@pytest.mark.parametrize("lb_enabled", [False, True])
def test_config_driven_longbridge_reaches_each_installer_and_fallback(monkeypatch, transition, mode, uv_fails, lb_enabled):
    monkeypatch.setenv("OM_UPGRADE_INSTALLER", mode)
    previous, target, current, _ = transition
    cfg = _write_longbridge_config(current, enabled=lb_enabled)
    before = cfg.read_bytes()
    runner = OfflineRuntime(previous)
    runner.uv_fails = uv_fails
    result = _upgrade(transition, runner)
    assert result["ok"], result.get("error", result)
    assert current.resolve() == target
    assert bool(runner.lb_installs) is lb_enabled
    assert result["runtime_prepare"]["optional_sdk_selection"]["include_longbridge"] is lb_enabled
    assert cfg.read_bytes() == before


def test_longbridge_selection_and_requirement_pin_are_cache_inputs(transition):
    _, target, _, _ = transition
    base = upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=False)
    with_lb = upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=True)
    assert base != with_lb
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.1\n", encoding="utf-8")
    assert with_lb != upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=True)
    assert base == upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=False)


def test_disabling_longbridge_does_not_reuse_longbridge_sdk_cache(transition):
    previous, target, current, _ = transition
    runner = OfflineRuntime(previous)
    cached = upgrade._ensure_release_runtime(
        target_dir=target, cache_root=current.parent / "cache",
        include_feishu=False, include_longbridge=True, run_cmd=runner, operations=[],
    )
    _write_longbridge_config(current, enabled=False)
    runner.lb_installs.clear()
    result = _upgrade(transition, runner)
    assert result["ok"], result
    assert runner.lb_installs == []
    assert result["runtime_prepare"]["dependency_hash"] != cached["dependency_hash"]
    assert Path(cached["shared_venv_path"]).is_dir()


@pytest.mark.parametrize("reused", [False, True])
def test_validation_failure_blocks_before_configs_and_current_switch(transition, reused):
    previous, target, current, events = transition
    _write_longbridge_config(current, enabled=True)
    runner = OfflineRuntime(previous)
    cached = None
    if reused:
        cached = upgrade._ensure_release_runtime(
            target_dir=target, cache_root=current.parent / "cache",
            include_feishu=False, include_longbridge=True, run_cmd=runner, operations=[],
        )
    runner.lb_validation_fails = True
    result = _upgrade(transition, runner)
    assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
    assert current.resolve() == previous
    assert events == []
    if cached:
        assert result["runtime_prepare"]["dependency_hash"] == cached["dependency_hash"]


def test_unchanged_selected_sdks_reuse_cache_and_still_validate(transition):
    previous, target, current, _ = transition
    _write_longbridge_config(current, enabled=True)
    runner = OfflineRuntime(previous)
    first = upgrade._ensure_release_runtime(
        target_dir=previous, cache_root=current.parent / "cache",
        include_feishu=False, include_longbridge=True, run_cmd=runner, operations=[],
    )
    runner.commands.clear()
    result = _upgrade(transition, runner)
    assert result["ok"], result
    assert result["runtime_prepare"]["venv_reused"] is True
    assert result["runtime_prepare"]["dependency_hash"] == first["dependency_hash"]
    assert any("-c" in cmd and "detect_retired_plugin_distributions" in cmd[cmd.index("-c") + 1] for cmd in runner.commands)


def test_corrupt_config_blocks_before_venv_creation_or_switch(transition):
    previous, target, current, events = transition
    runtime = current.parent / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "config.yaml").write_text("accounts: [broken\n", encoding="utf-8")
    runner = OfflineRuntime(previous)
    result = _upgrade(transition, runner)
    assert not result["ok"] and result["status"] == "optional_sdk_selection_blocked"
    assert not result["symlink_switched"] and current.resolve() == previous
    assert events == [] and not (current.parent / "cache/venvs").exists()


@pytest.mark.parametrize("expected,installed,broken,ok", [
    (False, False, False, True),
    (True, True, False, True),
    (True, False, False, False),
    (True, True, True, False),
])
def test_longbridge_pre_switch_check_uses_only_offline_imports(transition, monkeypatch, expected, installed, broken, ok):
    _, target, current, _ = transition
    site = current.parent / "lb-site"
    site.mkdir()
    if installed:
        pkg = site / "longbridge"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        if broken:
            (pkg / "openapi.py").write_text("raise ImportError('broken longbridge')\n", encoding="utf-8")
        else:
            (pkg / "openapi.py").write_text("class Config: pass\nclass TradeContext: pass\n", encoding="utf-8")
        meta = site / "longbridge-5.3.0.dist-info"
        meta.mkdir()
        (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: longbridge\nVersion: 5.3.0\n", encoding="utf-8")

    monkeypatch.setattr(upgrade, "_release_python", lambda _root: target / ".venv/bin/python")

    def runner(command, **kwargs):
        assert command[:4] == [str(target / ".venv/bin/python"), "-I", "-B", "-c"]
        # Isolate site-packages to `site` + runtime deps (excluding ambient lark_oapi/longbridge)
        base_site = current.parent / "base-site"
        if not base_site.exists():
            base_site.mkdir()
            wt_site = next(Path(p) for p in sys.path if Path(p).name == "site-packages" and Path(p).is_dir())
            for item in wt_site.iterdir():
                low = item.name.lower().replace("-", "_")
                if low.startswith(("lark", "longbridge")):
                    continue
                (base_site / item.name).symlink_to(item, target_is_directory=item.is_dir())
        code = (
            "import sys\n"
            "sys.path[:] = [p for p in sys.path if 'site-packages' not in p]\n"
            f"sys.path.insert(0, {str(base_site)!r})\n"
            f"sys.path.insert(0, {str(site)!r})\n" + command[4]
        )
        return subprocess.run([sys.executable, "-I", "-B", "-c", code, *command[5:]], **kwargs)

    if ok:
        upgrade._validate_builtin_and_sdk_runtime(
            target_dir=ROOT, include_feishu=False, include_longbridge=expected,
            run_cmd=runner, operations=[],
        )
    else:
        with pytest.raises(RuntimeError):
            upgrade._validate_builtin_and_sdk_runtime(
                target_dir=ROOT, include_feishu=False, include_longbridge=expected,
                run_cmd=runner, operations=[],
            )
