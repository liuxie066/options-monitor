"""Built-in message capabilities and config-driven Feishu SDK upgrade tests (offline)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from src.application import service_upgrade as upgrade
from tests.test_pm_package_upgrade import OfflineRuntime, _upgrade, transition  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


def _runtime_config(current: Path, config: dict, profile: dict | None = None) -> Path:
    runtime = current.parent / "runtime"
    runtime.mkdir(exist_ok=True)
    path = runtime / "config.bot.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    prof = {"service_provider": "systemd", "bot_config_path": str(path), **(profile or {})}
    (runtime / "service.profile.json").write_text(json.dumps(prof), encoding="utf-8")
    return path


@pytest.mark.parametrize("mode,uv_fails", [("pip", False), ("uv", False), ("auto", True)])
@pytest.mark.parametrize("feishu_receive", [False, True])
def test_feishu_sdk_selection_reaches_installers_only_when_receive_enabled(
    monkeypatch, transition, mode, uv_fails, feishu_receive,
):
    monkeypatch.setenv("OM_UPGRADE_INSTALLER", mode)
    previous, target, current, _ = transition
    config = _runtime_config(
        current,
        {
            "channels": {
                "feishu": {
                    "enabled": True,
                    "notify_enabled": True,
                    "receive_enabled": feishu_receive,
                },
                "wechat_clawbot": {
                    "enabled": True,
                    "notify_enabled": True,
                    "receive_enabled": True,
                },
            },
            "notifications": {"enabled": True},
        },
    )
    before = config.read_bytes()
    runner = OfflineRuntime(previous)
    runner.uv_fails = uv_fails
    result = _upgrade(transition, runner)
    assert result["ok"], result.get("error", result)
    assert current.resolve() == target
    assert bool(runner.feishu_installs) is feishu_receive
    assert result["runtime_prepare"]["optional_sdk_selection"]["include_feishu"] is feishu_receive
    assert not any("plugins/" in " ".join(cmd) for cmd in runner.commands)
    assert config.read_bytes() == before


def test_disabling_feishu_receive_does_not_reuse_feishu_sdk_cache(transition):
    previous, target, current, _ = transition
    _runtime_config(
        current,
        {"channels": {"feishu": {"enabled": True, "receive_enabled": False, "notify_enabled": True}}},
    )
    runner = OfflineRuntime(previous)
    cached = upgrade._ensure_release_runtime(
        target_dir=target, include_feishu=True, include_longbridge=False,
        cache_root=current.parent / "cache", run_cmd=runner, operations=[],
    )
    runner.feishu_installs.clear()
    result = _upgrade(transition, runner)
    assert result["ok"], result.get("error", result)
    assert not runner.feishu_installs
    assert result["runtime_prepare"]["dependency_hash"] != cached["dependency_hash"]
    assert Path(cached["shared_venv_path"]).is_dir()


def test_legacy_profile_feishu_ws_selects_feishu_sdk_when_no_channels_section(transition):
    previous, target, current, _ = transition
    _runtime_config(current, {"notifications": {"enabled": False}}, profile={"feishu_ws": {"enabled": True}})
    runner = OfflineRuntime(previous)
    result = _upgrade(transition, runner)
    assert result["ok"], result.get("error", result)
    assert bool(runner.feishu_installs) is True
    assert result["runtime_prepare"]["optional_sdk_selection"]["include_feishu"] is True


def test_corrupt_profile_blocks_without_compensation_or_state_changes(transition, monkeypatch):
    previous, target, current, events = transition
    runtime = current.parent / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "service.profile.json").write_text("{corrupt", encoding="utf-8")
    service_calls = []
    monkeypatch.setattr(upgrade, "_compensate_service_transition", lambda **_: service_calls.append("compensate"))
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: service_calls.append("reconcile"))
    runner = OfflineRuntime(previous)
    result = _upgrade(transition, runner)
    assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
    assert result["status"] == "optional_sdk_selection_blocked"
    assert current.resolve() == previous
    assert events == [] and service_calls == []
    assert not (current.parent / "cache/venvs").exists()


@pytest.mark.parametrize("reused", [False, True])
def test_invalid_feishu_sdk_validation_blocks_before_configs_services_and_switch(transition, monkeypatch, reused):
    previous, target, current, events = transition
    path = _runtime_config(current, {"channels": {"feishu": {"enabled": True, "receive_enabled": True}}})
    before = path.read_bytes()
    runner = OfflineRuntime(previous)
    cached = None
    if reused:
        cached = upgrade._ensure_release_runtime(
            target_dir=target, include_feishu=True, include_longbridge=False,
            cache_root=current.parent / "cache", run_cmd=runner, operations=[],
        )
    service_calls = []
    monkeypatch.setattr(upgrade, "_compensate_service_transition", lambda **_: service_calls.append("compensate"))
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: service_calls.append("reconcile"))
    runner.feishu_validation_fails = True
    result = _upgrade(transition, runner)
    assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
    assert current.resolve() == previous and path.read_bytes() == before
    assert events == [] and service_calls == []
    assert Path(result["runtime_prepare"]["shared_venv_path"]).exists() is reused
    if cached:
        assert result["runtime_prepare"]["dependency_hash"] == cached["dependency_hash"]


def test_feishu_requirement_and_server_constraint_are_cache_inputs(transition):
    _, target, _, _ = transition
    base = upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=False)
    selected = upgrade._dependency_hash(target, include_server=False, include_feishu=True, include_longbridge=False)
    assert base != selected
    (target / "requirements/feishu.txt").write_text("lark-oapi>=1.6.5\n", encoding="utf-8")
    assert selected != upgrade._dependency_hash(target, include_server=False, include_feishu=True, include_longbridge=False)
    assert base == upgrade._dependency_hash(target, include_server=False, include_feishu=False, include_longbridge=False)


@pytest.mark.parametrize("expected,installed,broken,ok", [
    (False, False, False, True),
    (True, True, False, True),
    (True, False, False, False),
    (True, True, True, False),
])
def test_actual_feishu_sdk_validation_in_isolated_target_python(transition, monkeypatch, expected, installed, broken, ok):
    _, target, current, _ = transition
    site = current.parent / "isolated-site"
    site.mkdir()
    if installed:
        pkg = site / "lark_oapi"
        pkg.mkdir()
        if broken:
            (pkg / "__init__.py").write_text("raise ImportError('broken lark_oapi fixture')\n", encoding="utf-8")
        else:
            (pkg / "__init__.py").write_text(
                "from . import ws\nclass EventDispatcherHandler:\n    @staticmethod\n    def builder(*a, **kw): return None\n",
                encoding="utf-8",
            )
            (pkg / "ws.py").write_text("class Client:\n    pass\n", encoding="utf-8")
            (pkg / "core").mkdir()
            (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "core" / "enum.py").write_text("class LogLevel:\n    INFO = 1\n", encoding="utf-8")
        meta = site / "lark_oapi-1.6.5.dist-info"
        meta.mkdir()
        (meta / "METADATA").write_text("Metadata-Version: 2.1\nName: lark-oapi\nVersion: 1.6.5\n", encoding="utf-8")

    monkeypatch.setattr(upgrade, "_release_python", lambda _root: target / ".venv/bin/python")

    def runner(command, **kwargs):
        assert command[:4] == [str(target / ".venv/bin/python"), "-I", "-B", "-c"]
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
            target_dir=ROOT, include_feishu=expected, include_longbridge=False,
            run_cmd=runner, operations=[],
        )
    else:
        with pytest.raises(RuntimeError):
            upgrade._validate_builtin_and_sdk_runtime(
                target_dir=ROOT, include_feishu=expected, include_longbridge=False,
                run_cmd=runner, operations=[],
            )
