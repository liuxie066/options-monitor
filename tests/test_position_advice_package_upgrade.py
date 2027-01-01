"""Ruling B Position Advice built-in migration, old-controller safety, rollback, and core_risk independence tests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest
import yaml

from src.application import service_upgrade as upgrade
from src.application.config_features import feature_document
from src.application.config_yaml import resolve_yaml_runtime_config
from src.application.plugin_runtime import PLUGINS
from tests.service_deploy_test_support import _write_runtime_target_with_server_deps
from tests.test_pm_package_upgrade import OfflineRuntime, _upgrade, transition


ROOT = Path(__file__).resolve().parents[1]

_REAL_PREPARE_CONFIGS = upgrade._prepare_runtime_configs_for_release
_REAL_COMMIT_CONFIGS = upgrade._commit_prepared_runtime_configs
_REAL_VALIDATE_CONFIGS = upgrade._validate_committed_runtime_configs


def _enable_real_config_pipeline(monkeypatch) -> None:
    monkeypatch.setattr(upgrade, "_prepare_runtime_configs_for_release", _REAL_PREPARE_CONFIGS)
    monkeypatch.setattr(upgrade, "_commit_prepared_runtime_configs", _REAL_COMMIT_CONFIGS)
    monkeypatch.setattr(upgrade, "_validate_committed_runtime_configs", _REAL_VALIDATE_CONFIGS)


def _make_builtin_release(release_dir: Path) -> None:
    """Populate a release directory with the current built-in position-advice layout."""
    for rel in (
        "src/__init__.py",
        "src/application/__init__.py",
        "src/application/plugin_runtime.py",
        "src/application/position_advice_plugin.py",
        "src/application/config_defaults.py",
        "configs/system.json",
        "domain/__init__.py",
        "domain/domain/__init__.py",
        "domain/domain/close_advice.py",
        "domain/domain/close_advice_contracts.py",
        "domain/domain/option_position_identity.py",
        "domain/domain/trade_contract_identity.py",
        "domain/domain/symbol_identity.py",
        "domain/domain/money.py",
        "domain/domain/expiration_dates.py",
    ):
        dst = release_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
    shutil.copytree(
        ROOT / "domain/domain/position_advice",
        release_dir / "domain/domain/position_advice",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        ROOT / "src/application/plugins",
        release_dir / "src/application/plugins",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )


def _make_old_external_release(release_dir: Path) -> None:
    """Populate a self-contained offline external-plugin release layout (no git history required)."""
    for rel in (
        "src/application/__init__.py",
        "domain/__init__.py",
        "domain/domain/__init__.py",
    ):
        dst = release_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("", encoding="utf-8")

    # Old src/__init__.py registers managed-store site paths on import (like real OM)
    (release_dir / "src/__init__.py").write_text(
        "from src.application.plugin_runtime import install_plugin_finder\n"
        "install_plugin_finder()\n",
        encoding="utf-8",
    )

    # Old plugin_runtime.py with external position-advice entry (ast.literal_eval-safe PLUGINS)
    old_plugin_runtime = release_dir / "src/application/plugin_runtime.py"
    old_plugin_runtime.write_text(
        '''"""Synthetic pre-builtin external-plugin runtime for offline tests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

PLUGINS = {
    "pm": {
        "distribution": "om-pm-plugin",
        "module": "om_pm_plugin",
        "source": "plugins/pm",
        "requires": (),
        "vendor_requires": (),
    },
    "position-advice": {
        "distribution": "om-position-advice-plugin",
        "module": "om_position_advice_plugin",
        "source": "plugins/position-advice",
        "requires": (),
        "vendor_requires": (),
    },
    "market-opend": {
        "distribution": "om-market-opend-plugin",
        "module": "om_market_opend",
        "source": "plugins/market-opend",
        "kind": "market",
        "requires": (),
        "vendor_requires": (),
    },
    "broker-futu": {
        "distribution": "om-broker-futu-plugin",
        "module": "om_broker_futu",
        "source": "plugins/broker-futu",
        "kind": "broker",
        "requires": (),
        "vendor_requires": (),
    },
    "broker-longbridge": {
        "distribution": "om-broker-longbridge-plugin",
        "module": "om_broker_longbridge",
        "source": "plugins/broker-longbridge",
        "kind": "broker",
        "requires": (),
        "vendor_requires": (),
    },
}


def plugin_store(repo_root: Path) -> Path:
    resolved = repo_root.resolve()
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:24]
    return resolved.parent / ".om-plugins" / key


def read_managed_plugin(repo_root: Path, plugin_id: str) -> dict | None:
    if plugin_id not in PLUGINS:
        return None
    target = plugin_store(repo_root) / plugin_id
    receipt_path = target / "receipt.json"
    if not receipt_path.is_file():
        return None
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    if data.get("plugin_id") != plugin_id:
        raise ValueError("plugin_id mismatch")
    if data.get("repo_root") != str(repo_root.resolve()):
        raise ValueError("repo_root mismatch")
    site = target / "site"
    for rel, expected in (data.get("files") or {}).items():
        actual = hashlib.sha256((site / rel).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"digest mismatch: {rel}")
    return data


def source_plugin_store(repo_root: Path) -> Path:
    return repo_root.resolve() / ".om-source-plugins"


def read_source_plugin(repo_root: Path, plugin_id: str) -> dict | None:
    if plugin_id not in PLUGINS:
        return None
    target = source_plugin_store(repo_root) / plugin_id
    receipt_path = target / "receipt.json"
    if not receipt_path.is_file():
        return None
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    if data.get("plugin_id") != plugin_id:
        raise ValueError("plugin_id mismatch")
    return data


def install_plugin_finder() -> None:
    root = Path(__file__).resolve().parents[2].resolve()
    store = plugin_store(root)
    for plugin_id in PLUGINS:
        site = store / plugin_id / "site"
        if site.is_dir() and str(site) not in sys.path:
            sys.path.insert(0, str(site))


def plugin_installed(plugin_id: str, repo_root: Path | None = None) -> bool:
    root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    return read_managed_plugin(root, plugin_id) is not None
''',
        encoding="utf-8",
    )

    old_pkg_dir = release_dir / "plugins/position-advice"
    (old_pkg_dir / "src/om_position_advice_plugin").mkdir(parents=True, exist_ok=True)
    (old_pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "om-position-advice-plugin"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (old_pkg_dir / "src/om_position_advice_plugin/__init__.py").write_text(
        "def evaluate_close_advice(*args, **kwargs): return {}\n"
        "def format_close_advice_reason(*args, **kwargs): return ''\n",
        encoding="utf-8",
    )
    (release_dir / "domain/domain/close_advice.py").write_text(
        "import importlib\n"
        "def require_position_advice_plugin(): return importlib.import_module('om_position_advice_plugin')\n",
        encoding="utf-8",
    )
    (release_dir / "src/application/position_advice_plugin.py").write_text(
        "from domain.domain.close_advice import require_position_advice_plugin\n",
        encoding="utf-8",
    )


def _seed_managed_old_advice(release_dir: Path, *, om_version: str = "1.0.0", corrupt_receipt: bool = False) -> Path:
    """Write a valid (or deliberately corrupt) managed old om-position-advice-plugin store."""
    target = upgrade._legacy_plugin_store_path(release_dir) / "position-advice"
    site = target / "site" / "om_position_advice_plugin"
    site.mkdir(parents=True, exist_ok=True)
    src_pkg = release_dir / "plugins/position-advice/src/om_position_advice_plugin"
    files = {}
    for py in src_pkg.glob("*.py"):
        dst = site / py.name
        dst.write_bytes(py.read_bytes())
        files[f"om_position_advice_plugin/{py.name}"] = hashlib.sha256(dst.read_bytes()).hexdigest()
    receipt_path = target / "receipt.json"
    if corrupt_receipt:
        receipt_path.write_text("{corrupt")
    else:
        receipt = {
            "schema_version": 1,
            "plugin_id": "position-advice",
            "repo_root": str(release_dir.resolve()),
            "om_version": om_version,
            "version": om_version,
            "distribution": "om-position-advice-plugin",
            "module": "om_position_advice_plugin",
            "wheel_sha256": "a" * 64,
            "files": files,
        }
        receipt_path.write_text(json.dumps(receipt, indent=2))
    return target


class MigrationRuntime(OfflineRuntime):
    def __init__(self, previous: Path, *, probe_payload: dict | None = None, probe_rc: int = 0):
        super().__init__(previous, installed=False)
        self.probe_output = json.dumps([False, False, False])
        self.advice_probe_payload = probe_payload
        self.advice_probe_rc = probe_rc
        self.rebuilt_calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        if "-c" in command:
            snippet = command[command.index("-c") + 1]
            if "plugin_installed" in snippet and "position-advice" in snippet:
                if self.advice_probe_payload is None:
                    return subprocess.run([sys.executable, *command[1:]], **kwargs)
                return subprocess.CompletedProcess(
                    command, self.advice_probe_rc,
                    json.dumps(self.advice_probe_payload) if isinstance(self.advice_probe_payload, dict) else str(self.advice_probe_payload),
                    "" if self.advice_probe_rc == 0 else "probe failed",
                )
            if "om-pm-plugin" in snippet and "longbridge" in snippet:
                return subprocess.CompletedProcess(command, 0, self.probe_output, "")
            if "om-market-opend-plugin" in snippet:
                return subprocess.CompletedProcess(command, 0, json.dumps(["market-opend"]), "")
            if "om-feishu-channel-plugin" in snippet or "om-wechat-channel-plugin" in snippet:
                return subprocess.CompletedProcess(command, 0, "[]", "")
        if command[:4] == ["./om", "config", "build", "--source"]:
            self.rebuilt_calls.append(list(command))
            market = command[command.index("--market") + 1]
            yaml_path = Path(command[command.index("--config-yaml") + 1])
            out_path = Path(command[command.index("--output") + 1])
            cfg, _ = resolve_yaml_runtime_config(repo_root=ROOT, market=market, config_path=yaml_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        if command[:4] == ["./om", "config", "build-bot", "--source"]:
            out_path = Path(command[command.index("--output") + 1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps({"bot": {"enabled": False}}), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        if command[:3] == ["./om", "config", "validate"]:
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        return super().__call__(command, **kwargs)


def _sample_yaml(close_advice_block: dict | None = None, *, us_override: dict | None = None, hk_override: dict | None = None) -> dict:
    doc = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "notifications": {"enabled": False},
        "markets": {
            "us": {"accounts": ["lx"], "symbols": ["NVDA"]},
            "hk": {"accounts": ["lx"], "symbols": ["0700.HK"]},
        },
    }
    if close_advice_block is not None:
        doc["features"] = {"close_advice": close_advice_block}
    if us_override is not None:
        doc["markets"]["us"]["features"] = {"close_advice": us_override}
    if hk_override is not None:
        doc["markets"]["hk"]["features"] = {"close_advice": hk_override}
    return doc


# ---------------------------------------------------------------------------
# 1. Offline catalog compatibility & release-kind contract (no git history dependency)
# ---------------------------------------------------------------------------

def test_schema_v3_catalog_declares_all_seven_builtin_and_excludes_group_query():
    from src.application.plugin_runtime import (
        PLUGIN_CATALOG,
        PLUGIN_CATALOG_SCHEMA_VERSION,
        builtin_plugin_ids,
        external_plugin_ids,
    )

    assert PLUGIN_CATALOG_SCHEMA_VERSION == 3
    assert PLUGIN_CATALOG["schema_version"] == 3
    assert external_plugin_ids() == ()
    assert set(builtin_plugin_ids()) == {
        "pm",
        "position-advice",
        "feishu",
        "wechat",
        "market-opend",
        "broker-futu",
        "broker-longbridge",
    }
    assert "group-query-bot" not in PLUGINS


def test_release_kind_classification_distinguishes_external_legacy_builtin_and_builtin_v2(tmp_path):
    """_position_advice_release_kind accurately separates external_plugin, legacy_builtin, and builtin_v2."""
    ext = tmp_path / "external"
    ext.mkdir()
    _make_old_external_release(ext)
    assert upgrade._position_advice_release_kind(ext) == "external_plugin"

    legacy = tmp_path / "legacy"
    (legacy / "domain/domain").mkdir(parents=True)
    (legacy / "domain/domain/close_advice.py").write_text(
        "def evaluate_close_advice(inp): return {}\n", encoding="utf-8"
    )
    assert upgrade._position_advice_release_kind(legacy) == "legacy_builtin"

    v2 = tmp_path / "builtin-v2"
    v2.mkdir()
    _make_builtin_release(v2)
    assert upgrade._position_advice_release_kind(v2) == "builtin_v3"


# ---------------------------------------------------------------------------
# 2. New controller Ruling B preview (zero side effects) + apply + rebuild parity
# ---------------------------------------------------------------------------

def test_new_controller_migrates_external_installed_preserves_per_market_enablement_without_rebound(
    transition, monkeypatch,
):
    previous, target, current, events = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    # YAML omits close_advice.enabled (relied on old DEFAULT_CONFIG True for US, explicit False for HK)
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(hk_override={"enabled": False}), sort_keys=False),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    hk_cfg.write_text(json.dumps({"close_advice": {"enabled": False}}))
    profile = runtime / "service.profile.json"
    profile.write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us", "hk"],
        "config_paths": {"us": str(us_cfg), "hk": str(hk_cfg)},
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us", "hk"]},
    }))

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = MigrationRuntime(previous, probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None})
    before_yaml = yaml_path.read_bytes()
    before_us = us_cfg.read_bytes()
    before_hk = hk_cfg.read_bytes()

    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    mig = preview["position_advice_migration"]
    assert mig["needed"] is True
    assert mig["previous_kind"] == "external_plugin"
    assert mig["availability"]["usable"] is True
    assert mig["markets"]["us"]["desired_enabled"] is True
    assert mig["markets"]["us"]["action"] == "preserve_enabled"
    assert mig["markets"]["hk"]["desired_enabled"] is False
    assert mig["markets"]["hk"]["action"] == "preserve_disabled"
    assert yaml_path.read_bytes() == before_yaml
    assert us_cfg.read_bytes() == before_us
    assert hk_cfg.read_bytes() == before_hk
    assert current.resolve() == previous

    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and applied["status"] == "upgraded", applied
    assert current.resolve() == target
    assert json.loads(us_cfg.read_text())["close_advice"]["enabled"] is True
    assert json.loads(hk_cfg.read_text())["close_advice"]["enabled"] is False
    # Second compile from migrated config.yaml must NOT rebound!
    recompiled_us, _ = resolve_yaml_runtime_config(repo_root=ROOT, market="us", config_path=yaml_path)
    recompiled_hk, _ = resolve_yaml_runtime_config(repo_root=ROOT, market="hk", config_path=yaml_path)
    assert recompiled_us["close_advice"]["enabled"] is True
    assert recompiled_hk["close_advice"]["enabled"] is False


@pytest.mark.parametrize("probe", [
    {"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    {"installed": True, "loadable": False, "dist_version": "0.1.0", "load_error": "ImportError: broken"},
])
def test_new_controller_disables_unavailable_or_uninstalled_advice_even_if_yaml_explicit_true(
    transition, monkeypatch, probe,
):
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(close_advice_block={"enabled": True}), sort_keys=False),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    hk_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us", "hk"],
        "config_paths": {"us": str(us_cfg), "hk": str(hk_cfg)},
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us", "hk"]},
    }))

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = MigrationRuntime(previous, probe_payload=probe)
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    assert preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is False
    assert preview["position_advice_migration"]["markets"]["us"]["action"] == "disable_unavailable"

    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text())["close_advice"]["enabled"] is False
    assert json.loads(hk_cfg.read_text())["close_advice"]["enabled"] is False
    # Rebuilding YAML never rebounds to True
    recompiled_us, _ = resolve_yaml_runtime_config(repo_root=ROOT, market="us", config_path=yaml_path)
    assert recompiled_us["close_advice"]["enabled"] is False

    # User explicitly re-enables close_advice later -> compiles to True and stays True on repeated upgrade!
    reenabled_doc = feature_document(yaml.safe_load(yaml_path.read_text()), feature="close-advice", enabled=True)
    yaml_path.write_text(yaml.safe_dump(reenabled_doc, sort_keys=False), encoding="utf-8")
    recompiled_after, _ = resolve_yaml_runtime_config(repo_root=ROOT, market="us", config_path=yaml_path)
    assert recompiled_after["close_advice"]["enabled"] is True

    # Repeated upgrade from builtin_v2 -> newer builtin_v2 preserves explicit re-enable!
    next_target = target.parent / "1.0.2"
    _write_runtime_target_with_server_deps(next_target)
    (next_target / "VERSION").write_text("1.0.2\n")
    _make_builtin_release(next_target)
    monkeypatch.setattr(upgrade, "service_upgrade_check", lambda **_: {"ok": True, "latest_version": "1.0.2", "release_tag": "v1.0.2"})
    repeated = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.2", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert repeated["ok"] and current.resolve() == next_target, repeated
    assert repeated["position_advice_migration"]["needed"] is False
    assert json.loads(us_cfg.read_text())["close_advice"]["enabled"] is True


def test_fail_closed_on_unreadable_state_and_post_switch_failure_restores_yaml(transition, monkeypatch):
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    us_cfg.write_text('{"close_advice": {"enabled": "not-a-bool"}}')

    runner = MigrationRuntime(previous, probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None})
    bad_cfg = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert not bad_cfg["ok"] and bad_cfg["status"] == "position_advice_migration_blocked"

    # Corrupt managed receipt also blocks fail-closed via previous_dir -I -B probe
    us_cfg.write_text('{"close_advice": {"enabled": true}}')
    bad_store = _seed_managed_old_advice(previous, om_version="1.0.0", corrupt_receipt=True)
    corrupt_probe = MigrationRuntime(
        previous,
        probe_payload={"error_kind": "corrupt_managed", "error": "corrupt managed plugin receipt"},
    )
    bad_receipt = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=corrupt_probe,
    )
    assert not bad_receipt["ok"] and bad_receipt["status"] in {"managed_plugin_invalid", "position_advice_migration_blocked"}
    shutil.rmtree(bad_store)

    # Probe subprocess error also blocks fail-closed
    failing_probe = MigrationRuntime(previous, probe_payload="not json", probe_rc=1)
    bad_probe = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=failing_probe,
    )
    assert not bad_probe["ok"] and bad_probe["status"] == "position_advice_migration_blocked"
    assert current.resolve() == previous

    # Post-switch failure restores both current symlink AND original standalone JSON!
    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"summary": {"ok": False, "errors": ["boom"]}})
    before_bytes = us_cfg.read_bytes()
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "config_paths": {"us": str(us_cfg)},
    }))
    failed = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert not failed["ok"]
    assert current.resolve() == previous
    assert us_cfg.read_bytes() == before_bytes


def test_rollback_to_old_external_release_validates_old_managed_advice_and_preserves_rollback_dirs(
    transition, monkeypatch,
):
    """Rolling back from new builtin_v2 to old external-plugin release validates old managed position-advice without deleting rollback stores."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    old_store = _seed_managed_old_advice(previous, om_version="1.0.0")
    old_inventory = {
        p.relative_to(old_store).as_posix(): p.read_bytes()
        for p in old_store.rglob("*") if p.is_file()
    }
    # Simulate active release is already new builtin_v2 (1.0.1), rolling back to 1.0.0
    current.unlink()
    current.symlink_to(target, target_is_directory=True)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    (runtime / "config.us.json").write_text(json.dumps({"close_advice": {"enabled": True}}))

    # Create a python proxy for previous release so isolated validation actually executes old release loader
    prev_py = previous / ".venv/bin/python"
    prev_py.parent.mkdir(parents=True, exist_ok=True)
    prev_py.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
    prev_py.chmod(0o755)

    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})

    validated_targets = []

    def run(command, **kwargs):
        if "-I" in command and "-B" in command and "-c" in command:
            validated_targets.append(command[-1])
            return subprocess.CompletedProcess(command, 0, '{"ok": true}\n', "")
        return subprocess.CompletedProcess(command, 0, "", "")

    res = upgrade.service_rollback(
        repo_root=current, runtime_root=runtime, releases_root=previous.parent,
        to_version="1.0.0", confirm=True, restart_services=False, run_cmd=run,
    )
    assert res["ok"] and res["status"] == "rolled_back", res
    assert current.resolve() == previous
    assert validated_targets
    # Old managed store was preserved byte-for-byte
    assert {
        p.relative_to(old_store).as_posix(): p.read_bytes()
        for p in old_store.rglob("*") if p.is_file()
    } == old_inventory


def test_legacy_pre_plugin_builtin_preserves_enablement_and_blocks_missing_config(transition, monkeypatch):
    previous, target, current, _ = transition
    _make_builtin_release(target)
    # Pre-plugin legacy builtin: has domain/domain/close_advice.py, NO plugin_runtime.py, NO plugins/position-advice
    (previous / "src/application/plugin_runtime.py").unlink(missing_ok=True)
    (previous / "domain/domain").mkdir(parents=True, exist_ok=True)
    (previous / "domain/domain/close_advice.py").write_text("def evaluate_close_advice(inp): return {}\n")
    runtime = current.parent / "runtime"
    runtime.mkdir()

    runner = MigrationRuntime(previous, probe_payload={"installed": False, "loadable": False})
    blocked = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert not blocked["ok"] and blocked["status"] == "position_advice_migration_blocked"

    (runtime / "config.us.json").write_text(json.dumps({"close_advice": {"enabled": True}}))
    (runtime / "config.hk.json").write_text(json.dumps({"close_advice": {"enabled": False}}))
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["position_advice_migration"]["previous_kind"] == "legacy_builtin"
    assert preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is True
    assert preview["position_advice_migration"]["markets"]["hk"]["desired_enabled"] is False


def test_builtin_target_validation_rejects_residual_external_dist_in_shared_venv(tmp_path):
    """A stale om-position-advice-plugin distribution in a target venv must be rejected without mutating site."""
    target = tmp_path / "target"
    target.mkdir()
    (target / "VERSION").write_text("1.0.1\n")
    _make_builtin_release(target)

    site = tmp_path / "shared-site"
    site.mkdir()
    rogue = site / "om_position_advice_plugin"
    rogue.mkdir()
    (rogue / "__init__.py").write_text("raise AssertionError('stale dist hijacked built-in!')\n")
    dist_info = site / "om_position_advice_plugin-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Name: om-position-advice-plugin\nVersion: 0.1.0\n")

    def run_fixture_python(command, **kwargs):
        code = (
            "import sys\n"
            "sys.path[:] = [p for p in sys.path if 'site-packages' not in p]\n"
            f"sys.path.insert(0, {str(site)!r})\n" + command[4]
        )
        return subprocess.run([sys.executable, "-I", "-B", "-c", code, *command[5:]], **kwargs)

    operations = []
    with pytest.raises(RuntimeError):
        upgrade._validate_builtin_and_sdk_runtime(
            target_dir=target, include_feishu=False, include_longbridge=False,
            run_cmd=run_fixture_python, operations=operations,
        )
    assert "retired_plugin_distribution_residual" in (operations[-1].get("stderr") or "")
    # Shared site directory was never deleted or mutated
    assert (site / "om_position_advice_plugin/__init__.py").is_file()


def test_core_risk_enabled_remains_runtime_independent_without_expanding_config_contract(tmp_path):
    """core_risk_enabled is rejected by authoring/config validator, while runtime supports all 4 combinations."""
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.close_advice_required_data import build_close_advice_required_data_plan
    from src.application.config_validator import validate_config
    from datetime import datetime, timezone

    # 1. Config authoring & validator reject core_risk_enabled (contract NOT expanded)
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(close_advice_block={"enabled": False, "core_risk_enabled": False})),
        encoding="utf-8",
    )
    with pytest.raises(AgentToolError):
        resolve_yaml_runtime_config(repo_root=ROOT, market="us", config_path=yaml_path)

    with pytest.raises(SystemExit):
        validate_config({
            "accounts": ["lx"],
            "portfolio": {"account": "lx", "broker": "富途"},
            "symbols": [{"symbol": "NVDA", "broker": "US", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}}],
            "close_advice": {"enabled": False, "core_risk_enabled": False},
        })

    # 2. Runtime layer honors all 4 combinations of (enabled, core_risk_enabled)
    base_cfg = {
        "accounts": ["lx"],
        "portfolio": {"account": "lx", "broker": "富途"},
        "symbols": [{"symbol": "NVDA", "broker": "US", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}}],
    }
    manual_pos = [{
        "input_source": "user_provided", "input_id": "m-1", "input_as_of_utc": "2026-06-01T14:30:00Z",
        "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "put", "side": "short",
        "expiration": "2026-06-19", "strike": 100.0, "contracts_open": 1, "multiplier": 100, "currency": "USD", "premium": 2.0,
    }]
    now = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
    for enabled, core_risk, expect_status, expect_req_count in (
        (False, False, "not_applicable", 0),
        (False, True, "ready", 1),
        (True, False, "ready", 1),
        (True, True, "ready", 1),
    ):
        cfg = {**base_cfg, "close_advice": {"enabled": enabled, "core_risk_enabled": core_risk}}
        plan = build_close_advice_required_data_plan(
            run_id=f"run-{enabled}-{core_risk}",
            run_started_at_utc=now,
            account_configs={"lx": cfg},
            base_config=cfg,
            markets_to_run=["US"],
            position_records_by_account={},
            manual_positions_by_account={"lx": manual_pos},
        )
        acct = plan["accounts"]["lx"]
        assert acct["status"] == expect_status
        assert len(acct["requirements"]) == expect_req_count
        if not enabled and core_risk:
            assert acct["requirements"][0]["requirement_purpose"] == "core_risk_only"


def test_corrupt_profile_decoy_config_mixed_market_invalid_missing_python_block_preview_and_apply(
    transition, monkeypatch,
):
    """Counterexamples: corrupt profile + decoy config, HK true + US corrupt, missing interpreter all block preview & apply."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    runner = MigrationRuntime(previous, probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None})

    # 1. Corrupt service.profile.json + readable decoy config.us.json must NOT swallow profile into {}
    (runtime / "service.profile.json").write_text("{corrupt-profile")
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous

    # 2. HK enabled=True + US invalid config must NOT early-exit on HK
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["hk", "us"],
        "config_paths": {"hk": str(hk_cfg), "us": str(us_cfg)},
    }))
    hk_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    us_cfg.write_text("{invalid-us-json")
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous

    # 3. Missing previous interpreter must block both preview and apply (never guess not_installed)
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    prev_py = previous / ".venv/bin/python"
    prev_py.unlink()
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous


def test_no_profile_standalone_runtime_json_migrates_without_skipping_staging(transition, monkeypatch):
    """Valid no-profile deployment (standalone config.us.json) still stages & commits disable_unavailable."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    assert not (runtime / "service.profile.json").exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = MigrationRuntime(previous, probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None})
    before = us_cfg.read_bytes()
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    assert preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is False
    assert preview["position_advice_migration"]["markets"]["us"]["action"] == "disable_unavailable"
    assert us_cfg.read_bytes() == before

    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text())["close_advice"]["enabled"] is False


# ---------------------------------------------------------------------------
# 3. Versioned PLUGIN_CATALOG v2 pre-switch block & R9 Astra P1/P2 regressions
# ---------------------------------------------------------------------------

def test_versioned_plugin_catalog_blocks_old_ast_literal_parser_and_supports_v1_v2_v3_fail_closed(tmp_path):
    """v3 PLUGIN_CATALOG fails legacy AST-literal PLUGINS check while new parser supports v1/v2/v3 and rejects unknown schemas."""
    import ast
    from src.application.plugin_runtime import (
        PLUGIN_CATALOG,
        PLUGIN_CATALOG_SCHEMA_VERSION,
        PLUGINS,
        parse_release_plugin_catalog,
    )

    assert PLUGIN_CATALOG_SCHEMA_VERSION == 3
    assert PLUGIN_CATALOG["schema_version"] == 3
    assert PLUGINS is PLUGIN_CATALOG["plugins"]

    # 1. Exact historical AST-literal check used by all provider-era release controllers:
    #    assigning PLUGINS = PLUGIN_CATALOG["plugins"] is an ast.Subscript, NOT a literal dict -> raises ValueError!
    runtime_src = ROOT / "src/application/plugin_runtime.py"
    tree = ast.parse(runtime_src.read_text(encoding="utf-8"))
    old_literal_plugins = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PLUGINS" for t in node.targets):
            with pytest.raises(ValueError):
                old_literal_plugins = ast.literal_eval(node.value)
    assert old_literal_plugins is None

    # 2. New unified parser accepts v3 PLUGIN_CATALOG, v2 PLUGIN_CATALOG, and legacy v1 PLUGINS
    ver_v3, parsed_v3 = parse_release_plugin_catalog(runtime_src)
    assert ver_v3 == 3 and parsed_v3 == PLUGINS

    v1_rel = tmp_path / "v1"
    _make_old_external_release(v1_rel)
    ver_v1, parsed_v1 = parse_release_plugin_catalog(v1_rel / "src/application/plugin_runtime.py")
    assert ver_v1 == 1 and "market-opend" in parsed_v1 and "position-advice" in parsed_v1

    # 3. Unknown schema_version or malformed catalog fails closed
    bad_v99 = tmp_path / "v99"
    (bad_v99 / "src/application").mkdir(parents=True)
    (bad_v99 / "src/application/plugin_runtime.py").write_text(
        'PLUGIN_CATALOG = {"schema_version": 99, "plugins": {"market-opend": {"kind": "market"}}}\n'
        'PLUGINS = PLUGIN_CATALOG["plugins"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported PLUGIN_CATALOG schema_version"):
        parse_release_plugin_catalog(bad_v99 / "src/application/plugin_runtime.py")

    bad_shape = tmp_path / "bad_shape"
    (bad_shape / "src/application").mkdir(parents=True)
    (bad_shape / "src/application/plugin_runtime.py").write_text(
        'PLUGIN_CATALOG = {"schema_version": 3, "plugins": ["not-a-dict"]}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="plugins must be a dict"):
        parse_release_plugin_catalog(bad_shape / "src/application/plugin_runtime.py")


@pytest.mark.parametrize("old_usable,yaml_block,expected_us,expected_hk", [
    (True, None, True, False),
    (False, {"enabled": True}, False, False),
])
def test_no_profile_runtime_config_yaml_owned_migrated_and_verified_by_real_cli_build(
    transition, monkeypatch, old_usable, yaml_block, expected_us, expected_hk,
):
    """No-profile deployment with runtime/config.yaml migrates config.yaml + JSONs cleanly; real CLI rebuild never rebounds."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    if old_usable:
        _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            _sample_yaml(close_advice_block=yaml_block, hk_override={"enabled": False}),
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    hk_cfg.write_text(json.dumps({"close_advice": {"enabled": False}}))
    assert not (runtime / "service.profile.json").exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    probe = (
        {"installed": True, "loadable": True, "dist_version": None, "load_error": None}
        if old_usable
        else {"installed": False, "loadable": False, "dist_version": None, "load_error": None}
    )
    runner = MigrationRuntime(previous, probe_payload=probe)
    before_yaml = yaml_path.read_bytes()
    before_us = us_cfg.read_bytes()

    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    assert preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is expected_us
    assert preview["position_advice_migration"]["markets"]["hk"]["desired_enabled"] is expected_hk
    assert yaml_path.read_bytes() == before_yaml
    assert us_cfg.read_bytes() == before_us

    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text())["close_advice"]["enabled"] is expected_us
    assert json.loads(hk_cfg.read_text())["close_advice"]["enabled"] is expected_hk

    # Verify with REAL CLI `python -m src.interfaces.cli.main config build --source yaml`!
    rebuilt_us = runtime / "rebuilt.us.json"
    rebuilt_hk = runtime / "rebuilt.hk.json"
    for market, out_file, expected in (("us", rebuilt_us, expected_us), ("hk", rebuilt_hk, expected_hk)):
        proc = subprocess.run(
            [
                sys.executable, "-m", "src.interfaces.cli.main",
                "config", "build", "--source", "yaml",
                "--config-yaml", str(yaml_path),
                "--market", market,
                "--output", str(out_file),
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert json.loads(out_file.read_text())["close_advice"]["enabled"] is expected


def test_no_profile_yaml_blocks_missing_declared_market_snapshot_and_unreadable_yaml(transition):
    """No-profile runtime/config.yaml fails closed if YAML is corrupt or a declared market snapshot is missing."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    runner = MigrationRuntime(previous, probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None})

    # 1. Corrupt runtime/config.yaml blocks preview & confirm
    yaml_path.write_text("accounts: [broken\n", encoding="utf-8")
    (runtime / "config.us.json").write_text(json.dumps({"close_advice": {"enabled": True}}))
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous

    # 2. Valid config.yaml declaring us+hk, but config.hk.json is missing -> blocks fail closed!
    yaml_path.write_text(yaml.safe_dump(_sample_yaml(), sort_keys=False), encoding="utf-8")
    assert not (runtime / "config.hk.json").exists()
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous


def test_yaml_migration_avoids_redundant_market_overrides_and_ignores_policy_only_blocks():
    """Migrating US=True + HK explicit False sets global True without adding a redundant US override."""
    doc = _sample_yaml(
        us_override={"policy_version": "v3"},  # policy_version ONLY — NOT an enabled override!
        hk_override={"enabled": False, "policy_version": "v4"},
    )
    migrated = upgrade._apply_position_advice_yaml_migration(doc, {"us": True, "hk": False})
    assert migrated["close_advice"]["enabled"] is True
    # US must NOT acquire a redundant enabled override, while keeping policy_version: v3
    assert "enabled" not in migrated["markets"]["us"].get("features", {}).get("close_advice", {})
    assert "enabled" not in migrated["markets"]["us"].get("close_advice", {})
    assert migrated["markets"]["us"]["features"]["close_advice"]["policy_version"] == "v3"
    # HK retains its explicit False override and policy_version: v4
    assert migrated["markets"]["hk"]["features"]["close_advice"]["enabled"] is False
    assert migrated["markets"]["hk"]["features"]["close_advice"]["policy_version"] == "v4"
    # Must NOT invent root features.close_advice.enabled
    assert "enabled" not in (migrated.get("features") or {}).get("close_advice", {})


def test_explicit_null_close_advice_blocks_while_missing_key_defaults_false(transition):
    """Explicit close_advice: null is malformed and blocks fail-closed; absent key cleanly defaults to False."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    runner = MigrationRuntime(previous, probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None})

    us_cfg.write_text(json.dumps({"close_advice": None}))
    for confirm in (False, True):
        blocked = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not blocked["ok"] and blocked["status"] == "position_advice_migration_blocked", blocked

    us_cfg.write_text(json.dumps({"accounts": ["lx"]}))
    ok_preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert ok_preview["ok"] and ok_preview["status"] == "dry_run", ok_preview
    assert ok_preview["position_advice_migration"]["markets"]["us"]["old_effective_enabled"] is False
    assert ok_preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is False


def test_migration_preserves_0600_permissions_under_umask_022_and_rolls_back_on_final_manifest_failure(
    transition, monkeypatch,
):
    """Staging/backup/commit/restore preserve 0o600 under umask 022, and failure on final committed manifest rolls back everything."""
    import os
    import stat

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(hk_override={"enabled": False}), sort_keys=False),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    us_cfg.write_text(json.dumps({"close_advice": {"enabled": True}}))
    hk_cfg.write_text(json.dumps({"close_advice": {"enabled": False}}))
    yaml_path.chmod(0o600)
    us_cfg.chmod(0o600)
    hk_cfg.chmod(0o600)
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us", "hk"],
        "config_paths": {"us": str(us_cfg), "hk": str(hk_cfg)},
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us", "hk"]},
    }))

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = MigrationRuntime(previous, probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None})
    before_yaml = yaml_path.read_bytes()
    before_us = us_cfg.read_bytes()
    before_hk = hk_cfg.read_bytes()

    # Part A: inject write failure ONLY on final manifest["state"] == "committed" write!
    real_write_json = upgrade._write_json_atomic_file

    def fail_on_committed_manifest(path: Path, payload: dict) -> None:
        if path.name == "manifest.json" and payload.get("state") == "committed":
            raise OSError("injected committed manifest write failure")
        return real_write_json(path, payload)

    old_umask = os.umask(0o022)
    try:
        monkeypatch.setattr(upgrade, "_write_json_atomic_file", fail_on_committed_manifest)
        failed = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not failed["ok"]
        assert current.resolve() == previous
        assert yaml_path.read_bytes() == before_yaml
        assert us_cfg.read_bytes() == before_us
        assert hk_cfg.read_bytes() == before_hk
        assert stat.S_IMODE(yaml_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(us_cfg.stat().st_mode) == 0o600
        assert stat.S_IMODE(hk_cfg.stat().st_mode) == 0o600

        # Part B: normal apply under umask 022 preserves 0o600 on live, staged, and backup files!
        monkeypatch.setattr(upgrade, "_write_json_atomic_file", real_write_json)
        applied = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert applied["ok"] and current.resolve() == target, applied
        assert stat.S_IMODE(yaml_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(us_cfg.stat().st_mode) == 0o600
        assert stat.S_IMODE(hk_cfg.stat().st_mode) == 0o600
        staging_root = runtime / "upgrade_staging"
        assert staging_root.is_dir()
        for staged_file in staging_root.rglob("*"):
            if staged_file.is_file():
                assert stat.S_IMODE(staged_file.stat().st_mode) == 0o600, staged_file
            elif staged_file.is_dir() and staged_file != staging_root:
                assert stat.S_IMODE(staged_file.stat().st_mode) == 0o700, staged_file
    finally:
        os.umask(old_umask)


# ---------------------------------------------------------------------------
# 4. R10 Real end-to-end metadata retargeting, 3-case conflict/preservation,
#    no-profile unchanged/custom YAML rebuild, and real isolated probes
# ---------------------------------------------------------------------------

class RealBuildMigrationRuntime(MigrationRuntime):
    """Executes real build_yaml_runtime_config_file / build_yaml_bot_config_file / validate_config against target_dir."""

    def __call__(self, command, **kwargs):
        from src.application.config_yaml import (
            build_yaml_bot_config_file,
            build_yaml_runtime_config_file,
        )

        cwd = Path(kwargs.get("cwd") or ROOT)
        if command[:4] == ["./om", "config", "build", "--source"]:
            self.rebuilt_calls.append(list(command))
            market = command[command.index("--market") + 1]
            yaml_path = Path(command[command.index("--config-yaml") + 1])
            out_path = Path(command[command.index("--output") + 1])
            build_yaml_runtime_config_file(
                repo_root=cwd,
                market=market,
                config_path=yaml_path,
                output_config_path=out_path,
            )
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        if command[:4] == ["./om", "config", "build-bot", "--source"]:
            self.rebuilt_calls.append(list(command))
            yaml_path = Path(command[command.index("--config-yaml") + 1])
            out_path = Path(command[command.index("--output") + 1])
            build_yaml_bot_config_file(
                repo_root=cwd,
                config_path=yaml_path,
                output_config_path=out_path,
            )
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        if command[:3] == ["./om", "config", "validate"]:
            cfg_path = Path(command[command.index("--config-path") + 1])
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["_generated"]["source_format"] == "yaml"
            return subprocess.CompletedProcess(command, 0, "ok\n", "")
        return super().__call__(command, **kwargs)


def _write_real_old_generated_configs(
    *,
    yaml_path: Path,
    us_cfg: Path | None = None,
    hk_cfg: Path | None = None,
    bot_cfg: Path | None = None,
    old_version: str = "1.0.0",
    old_us_enabled: bool = True,
    old_hk_enabled: bool = True,
) -> None:
    """Build realistic old-release generated JSON snapshots (with old version & stale inline system SHA)."""
    from src.application.config_yaml import (
        build_yaml_bot_config_file,
        build_yaml_runtime_config_file,
    )

    for market, out_path, enabled in (("us", us_cfg, old_us_enabled), ("hk", hk_cfg, old_hk_enabled)):
        if out_path is None:
            continue
        build_yaml_runtime_config_file(
            repo_root=ROOT,
            market=market,
            config_path=yaml_path,
            output_config_path=out_path,
        )
        data = json.loads(out_path.read_text(encoding="utf-8"))
        data["close_advice"]["enabled"] = enabled
        data["_generated"]["version"] = old_version
        for src_entry in data["_generated"].get("sources") or []:
            if isinstance(src_entry, dict) and src_entry.get("role") == "system":
                src_entry["sha256"] = "0" * 64  # simulates old DEFAULT_CONFIG inline SHA before default change
        out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if bot_cfg is not None:
        build_yaml_bot_config_file(
            repo_root=ROOT,
            config_path=yaml_path,
            output_config_path=bot_cfg,
        )
        bdata = json.loads(bot_cfg.read_text(encoding="utf-8"))
        for src_entry in bdata["_generated"].get("sources") or []:
            if isinstance(src_entry, dict) and src_entry.get("role") == "system":
                src_entry["sha256"] = "0" * 64
        bot_cfg.write_text(json.dumps(bdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_real_build_retargets_market_and_bot_resolved_metadata_after_removing_staging(
    transition, monkeypatch,
):
    """P1 #1: Real build + build-bot retargets BOTH _generated and _resolved; removing temp staging preserves freshness and Bot symbol discovery."""
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.symbol_operations import (
        _build_yaml_operation_payload,
        _discover_config_yaml_path,
        _preview_operation,
    )
    from src.application.runtime_config_freshness import (
        check_runtime_config_freshness,
        check_runtime_config_identity,
    )

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(hk_override={"enabled": False}), sort_keys=False),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    bot_cfg = runtime / "config.bot.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg, bot_cfg=bot_cfg,
        old_version="1.0.0", old_us_enabled=True, old_hk_enabled=False,
    )
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us", "hk"],
        "config_paths": {"us": str(us_cfg), "hk": str(hk_cfg)},
        "bot_config_path": str(bot_cfg),
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us", "hk"]},
    }))

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None},
    )
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied

    # Remove ONLY the synthetic temporary upgrade_staging dir, then verify every committed artifact!
    staging_dir = runtime / "upgrade_staging"
    assert staging_dir.is_dir()
    shutil.rmtree(staging_dir)

    live_yaml_resolved = str(yaml_path.resolve())
    for market, path, expected_enabled in (("us", us_cfg, True), ("hk", hk_cfg, False)):
        raw_text = path.read_text(encoding="utf-8")
        assert "upgrade_staging" not in raw_text
        data = json.loads(raw_text)
        assert data["close_advice"]["enabled"] is expected_enabled
        assert Path(data["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()
        assert check_runtime_config_identity(data, explicit_market=market, runtime_config_path=path)["ok"] is True
        assert check_runtime_config_freshness(data, repo_root=target, market=market, runtime_config_path=path)["ok"] is True
        verify = upgrade._runtime_config_verify_summary(
            market=market, runtime_root=runtime, profile={}, repo_root=target, current_version="1.0.1",
        )
        assert verify["ok"] is True and verify["version_ok"] is True and verify["freshness_ok"] is True

    bot_raw = bot_cfg.read_text(encoding="utf-8")
    assert "upgrade_staging" not in bot_raw
    bot_data = json.loads(bot_raw)
    assert Path(bot_data["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()
    assert live_yaml_resolved in bot_data["_generated"]["rebuild_command"]

    # Downstream Bot symbol operations discover live config.yaml and preview cleanly after staging deletion!
    req = BotInboundRequest(
        text="add TSLA", sender_id="tester", channel="local",
        bot_config_path=str(bot_cfg), config_path=str(us_cfg), config_key="us",
    )
    discovered = _discover_config_yaml_path(req)
    assert discovered is not None and discovered.resolve() == yaml_path.resolve()
    op_payload = _build_yaml_operation_payload(
        "symbol_add",
        {"symbol": "TSLA", "sell_put_enabled": True, "sell_put_max_strike": 200.0},
        request=req,
    )
    op_preview = _preview_operation(op_payload)
    assert Path(op_preview["config_path"]).resolve() == yaml_path.resolve()


@pytest.mark.parametrize("authoring_mode,expected_us,expected_hk", [
    ("global_explicit_false", False, False),
    ("hk_market_explicit_false_us_omitted", True, False),
])
def test_old_json_true_with_authoring_explicit_false_and_usable_plugin_succeeds_and_preserves_disabled(
    transition, monkeypatch, authoring_mode, expected_us, expected_hk,
):
    """Lead 3-case rule: old JSON=true + authoring YAML explicitly false + usable old plugin MUST preview, apply, and readback as disabled (including market overrides)."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    if authoring_mode == "global_explicit_false":
        yaml_doc = _sample_yaml(close_advice_block={"enabled": False})
    else:
        yaml_doc = _sample_yaml(hk_override={"enabled": False})
    yaml_path.write_text(yaml.safe_dump(yaml_doc, sort_keys=False), encoding="utf-8")

    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    # Old JSONs STILL have enabled=True (operator edited YAML to false before upgrade without rebuilding!)
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg,
        old_version="1.0.0", old_us_enabled=True, old_hk_enabled=True,
    )
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us", "hk"],
        "config_paths": {"us": str(us_cfg), "hk": str(hk_cfg)},
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us", "hk"]},
    }))

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None},
    )
    before_yaml = yaml_path.read_bytes()
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    assert preview["position_advice_migration"]["markets"]["us"]["desired_enabled"] is expected_us
    assert preview["position_advice_migration"]["markets"]["hk"]["desired_enabled"] is expected_hk
    assert preview["position_advice_migration"]["markets"]["hk"]["action"] == "preserve_authoring_disabled"
    assert yaml_path.read_bytes() == before_yaml

    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is expected_us
    assert json.loads(hk_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is expected_hk
    # Readback from YAML confirms disabled is preserved (including HK market override)
    rebuilt_us, _ = resolve_yaml_runtime_config(repo_root=target, market="us", config_path=yaml_path)
    rebuilt_hk, _ = resolve_yaml_runtime_config(repo_root=target, market="hk", config_path=yaml_path)
    assert rebuilt_us["close_advice"]["enabled"] is expected_us
    assert rebuilt_hk["close_advice"]["enabled"] is expected_hk


def test_wrong_market_snapshot_identity_blocks_migration_fail_closed(transition):
    """Swapped HK/US generated snapshots fail closed on both preview and confirm (never guessed)."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(yaml.safe_dump(_sample_yaml(), sort_keys=False), encoding="utf-8")
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    _write_real_old_generated_configs(yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg, old_version="1.0.0")
    # Deliberately swap HK payload into config.us.json!
    us_cfg.write_bytes(hk_cfg.read_bytes())

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": True, "loadable": True, "dist_version": None, "load_error": None},
    )
    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert current.resolve() == previous


@pytest.mark.parametrize("explicit_enabled", [False, True])
def test_no_profile_unchanged_switch_and_repeated_builtin_upgrade_still_rebuild_fresh_configs(
    transition, monkeypatch, explicit_enabled,
):
    """P1 #2: Even when close_advice.enabled does not change (and on repeated builtin_v2 upgrade), no-profile YAML snapshots are rebuilt and pass freshness + version verify."""
    from src.application.runtime_config_freshness import check_runtime_config_freshness

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    if explicit_enabled:
        _seed_managed_old_advice(previous, om_version="1.0.0")

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(_sample_yaml(close_advice_block={"enabled": explicit_enabled}), sort_keys=False),
        encoding="utf-8",
    )
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    bot_cfg = runtime / "config.bot.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg, bot_cfg=bot_cfg,
        old_version="1.0.0", old_us_enabled=explicit_enabled, old_hk_enabled=explicit_enabled,
    )
    assert not (runtime / "service.profile.json").exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    probe = (
        {"installed": True, "loadable": True, "dist_version": None, "load_error": None}
        if explicit_enabled
        else {"installed": False, "loadable": False, "dist_version": None, "load_error": None}
    )
    runner = RealBuildMigrationRuntime(previous, probe_payload=probe)

    # 1. First migration (switch unchanged!) -> MUST rebuild and refresh inline SHA + version!
    first = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert first["ok"] and current.resolve() == target, first
    assert first["position_advice_migration"]["config_yaml_changes"] == []
    for market, cfg_p in (("us", us_cfg), ("hk", hk_cfg)):
        data = json.loads(cfg_p.read_text(encoding="utf-8"))
        assert data["close_advice"]["enabled"] is explicit_enabled
        assert check_runtime_config_freshness(data, repo_root=target, market=market, runtime_config_path=cfg_p)["ok"] is True
        v = upgrade._runtime_config_verify_summary(
            market=market, runtime_root=runtime, profile={}, repo_root=target, current_version="1.0.1",
        )
        assert v["ok"] is True and v["version_ok"] is True and v["freshness_ok"] is True

    # 2. Repeated builtin_v2 -> 1.0.2 upgrade (migration needed=False!) -> MUST STILL rebuild & update version!
    next_target = target.parent / "1.0.2"
    _write_runtime_target_with_server_deps(next_target)
    (next_target / "VERSION").write_text("1.0.2\n", encoding="utf-8")
    _make_builtin_release(next_target)
    monkeypatch.setattr(upgrade, "service_upgrade_check", lambda **_: {"ok": True, "latest_version": "1.0.2", "release_tag": "v1.0.2"})
    second = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.2", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert second["ok"] and current.resolve() == next_target, second
    assert second["position_advice_migration"]["needed"] is False
    for market, cfg_p in (("us", us_cfg), ("hk", hk_cfg)):
        v2 = upgrade._runtime_config_verify_summary(
            market=market, runtime_root=runtime, profile={}, repo_root=next_target, current_version="1.0.2",
        )
        assert v2["ok"] is True and v2["generated_version"] == "1.0.2" and v2["freshness_ok"] is True


def test_no_profile_custom_yaml_ownership_migrates_safely_and_blocks_conflicts(transition, monkeypatch):
    """P1 #4: Snapshot generated from /other/author.yaml (no runtime/config.yaml) is discovered & migrated; conflicting adjacent runtime/config.yaml blocks fail-closed."""
    from src.application.runtime_config_freshness import check_runtime_config_freshness

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    other_dir = current.parent / "external_authoring"
    other_dir.mkdir()
    custom_yaml = other_dir / "author.yaml"
    custom_yaml.write_text(
        yaml.safe_dump(_sample_yaml(close_advice_block={"enabled": True}), sort_keys=False),
        encoding="utf-8",
    )

    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    _write_real_old_generated_configs(
        yaml_path=custom_yaml, us_cfg=us_cfg, hk_cfg=hk_cfg,
        old_version="1.0.0", old_us_enabled=True, old_hk_enabled=True,
    )
    assert not (runtime / "config.yaml").exists()
    assert not (runtime / "service.profile.json").exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )

    # First prove conflicting adjacent runtime/config.yaml blocks fail-closed without overwriting it!
    decoy_yaml = runtime / "config.yaml"
    decoy_yaml.write_text(yaml.safe_dump(_sample_yaml(), sort_keys=False), encoding="utf-8")
    decoy_before = decoy_yaml.read_bytes()
    conflict = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert not conflict["ok"] and conflict["status"] == "position_advice_migration_blocked", conflict
    assert decoy_yaml.read_bytes() == decoy_before
    decoy_yaml.unlink()

    # Without conflict, custom /other/author.yaml is discovered, migrated to disabled, and rebuild never rebounds!
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is False
    rebuilt_us, _ = resolve_yaml_runtime_config(repo_root=target, market="us", config_path=custom_yaml)
    assert rebuilt_us["close_advice"]["enabled"] is False
    assert check_runtime_config_freshness(
        json.loads(us_cfg.read_text(encoding="utf-8")),
        repo_root=target, market="us", runtime_config_path=us_cfg,
    )["ok"] is True


def test_real_isolated_previous_position_advice_probe_managed_source_venv_and_uninstalled(tmp_path):
    """Execute real _probe_previous_position_advice_availability without mocking probe_payload across all 4 install sources."""
    from src.application.plugin_runtime import PLUGINS as _UNUSED_P  # noqa: F401

    def make_prev(name: str) -> Path:
        rel = tmp_path / name / "releases" / "1.0.0"
        rel.mkdir(parents=True)
        (rel / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        _make_old_external_release(rel)
        py = rel / ".venv/bin/python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
        py.chmod(0o755)
        return rel

    # 1. Uninstalled
    prev_none = make_prev("none")
    res_none = upgrade._probe_previous_position_advice_availability(
        previous_dir=prev_none, run_cmd=subprocess.run, operations=[],
    )
    assert res_none["usable"] is False and res_none["install_source"] == "not_installed"

    # 2. Managed (.om-plugins)
    prev_managed = make_prev("managed")
    _seed_managed_old_advice(prev_managed, om_version="1.0.0")
    res_managed = upgrade._probe_previous_position_advice_availability(
        previous_dir=prev_managed, run_cmd=subprocess.run, operations=[],
    )
    assert res_managed["usable"] is True and res_managed["install_source"] == "managed" and res_managed["managed"] is True

    # 3. Release source (.om-source-plugins)
    prev_src = make_prev("source")
    src_target = upgrade._legacy_source_plugin_store_path(prev_src) / "position-advice"
    site = src_target / "site"
    pkg = site / "om_position_advice_plugin"
    pkg.mkdir(parents=True)
    init_py = pkg / "__init__.py"
    init_py.write_text(
        "def evaluate_close_advice(*args, **kwargs): return {}\n"
        "def format_close_advice_reason(*args, **kwargs): return ''\n",
        encoding="utf-8",
    )
    dist_info = site / "om_position_advice_plugin-1.0.0.dist-info"
    dist_info.mkdir()
    meta_file = dist_info / "METADATA"
    meta_file.write_text("Metadata-Version: 2.1\nName: om-position-advice-plugin\nVersion: 1.0.0\n", encoding="utf-8")
    files = {
        "om_position_advice_plugin/__init__.py": hashlib.sha256(init_py.read_bytes()).hexdigest(),
        "om_position_advice_plugin-1.0.0.dist-info/METADATA": hashlib.sha256(meta_file.read_bytes()).hexdigest(),
    }
    (src_target / "receipt.json").write_text(json.dumps({
        "schema_version": 1,
        "plugin_id": "position-advice",
        "distribution": "om-position-advice-plugin",
        "version": "1.0.0",
        "source_sha256": "b" * 64,
        "files": files,
    }, indent=2), encoding="utf-8")

    # Add source site to old interpreter wrapper via PYTHONPATH-equivalent wrapper script
    def run_with_site(site_dir: Path):
        def _runner(cmd, **kwargs):
            code_idx = cmd.index("-c") + 1
            code = f"import sys; sys.path.insert(0, {str(site_dir)!r})\n" + cmd[code_idx]
            return subprocess.run([sys.executable, "-I", "-B", "-c", code, *cmd[code_idx + 1 :]], **kwargs)
        return _runner

    # Note: old release's synthetic plugin_runtime.py reads managed/dist metadata; with site on sys.path, dist_version=1.0.0 is discovered cleanly!
    (prev_src / "src/application/plugin_runtime.py").write_text(
        (prev_src / "src/application/plugin_runtime.py").read_text(encoding="utf-8").replace(
            "def plugin_installed(plugin_id: str, repo_root: Path | None = None) -> bool:\n"
            "    root = (repo_root or Path(__file__).resolve().parents[2]).resolve()\n"
            "    return read_managed_plugin(root, plugin_id) is not None",
            "def plugin_installed(plugin_id: str, repo_root: Path | None = None) -> bool:\n"
            "    import importlib.metadata as m\n"
            "    root = (repo_root or Path(__file__).resolve().parents[2]).resolve()\n"
            "    if read_managed_plugin(root, plugin_id) is not None: return True\n"
            "    try: m.distribution(PLUGINS[plugin_id]['distribution']); return True\n"
            "    except m.PackageNotFoundError: return False",
        ),
        encoding="utf-8",
    )
    res_src = upgrade._probe_previous_position_advice_availability(
        previous_dir=prev_src, run_cmd=run_with_site(site), operations=[],
    )
    assert res_src["usable"] is True and res_src["install_source"] == "release_source" and res_src["release_source"] is True

    # 4. Python environment (venv site-packages only, no managed or source store)
    prev_venv = make_prev("venv_only")
    (prev_venv / "src/application/plugin_runtime.py").write_text(
        (prev_src / "src/application/plugin_runtime.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    res_venv = upgrade._probe_previous_position_advice_availability(
        previous_dir=prev_venv, run_cmd=run_with_site(site), operations=[],
    )
    assert res_venv["usable"] is True and res_venv["install_source"] == "python_environment" and res_venv["probe"]["dist_version"] == "1.0.0"


# ---------------------------------------------------------------------------
# 5. R11 Targeted regressions (default/coexisting Bot, multi-source consistency,
#    custom YAML declared market completeness)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("with_legacy_bot_copy", [False, True])
def test_no_profile_default_bot_and_coexisting_copy_refresh_on_first_and_repeated_upgrade(
    transition, monkeypatch, with_legacy_bot_copy,
):
    """P1 #1: No-profile canonical resolved/config.bot.json (alone or with legacy config.bot.json) refreshes on first migration and repeated upgrade, matching setup/check.py after staging removal."""
    from src.application.bot.control.config_loader import load_bot_config
    from src.application.config_yaml import resolve_yaml_bot_config
    from src.application.setup.check import _bot_snapshot_matches_expected

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    doc = _sample_yaml(close_advice_block={"enabled": False})
    doc["bot"] = {
        "enabled": True,
        "active_model": "local",
        "models": {
            "local": {
                "provider": "ollama",
                "model": "fixture-model",
                "context_window_tokens": 24000,
                "max_output_tokens": 2048,
            },
        },
    }
    yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    canonical_bot = runtime / "resolved" / "config.bot.json"
    legacy_bot = runtime / "config.bot.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg, bot_cfg=canonical_bot,
        old_version="1.0.0", old_us_enabled=False, old_hk_enabled=False,
    )
    bot_paths = [canonical_bot]
    if with_legacy_bot_copy:
        _write_real_old_generated_configs(yaml_path=yaml_path, bot_cfg=legacy_bot, old_version="1.0.0")
        bot_paths.append(legacy_bot)
    assert not (runtime / "service.profile.json").exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )

    # 1. First migration (switch unchanged, Bot enabled!)
    first = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert first["ok"] and current.resolve() == target, first
    shutil.rmtree(runtime / "upgrade_staging")
    expected_bot, _ = resolve_yaml_bot_config(repo_root=target, config_path=yaml_path)
    for bp in bot_paths:
        assert "upgrade_staging" not in bp.read_text(encoding="utf-8")
        _, loaded = load_bot_config(config_path=bp, repo_root=target)
        assert _bot_snapshot_matches_expected(loaded, expected_bot, include_channels=True) is True
        assert Path(loaded["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()

    # 2. Repeated builtin_v2 -> 1.0.2 upgrade refreshes ALL existing Bot copies too!
    next_target = target.parent / "1.0.2"
    _write_runtime_target_with_server_deps(next_target)
    (next_target / "VERSION").write_text("1.0.2\n", encoding="utf-8")
    _make_builtin_release(next_target)
    monkeypatch.setattr(upgrade, "service_upgrade_check", lambda **_: {"ok": True, "latest_version": "1.0.2", "release_tag": "v1.0.2"})
    second = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.2", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert second["ok"] and current.resolve() == next_target, second
    shutil.rmtree(runtime / "upgrade_staging")
    expected_bot2, _ = resolve_yaml_bot_config(repo_root=next_target, config_path=yaml_path)
    for bp in bot_paths:
        assert "upgrade_staging" not in bp.read_text(encoding="utf-8")
        _, loaded2 = load_bot_config(config_path=bp, repo_root=next_target)
        assert _bot_snapshot_matches_expected(loaded2, expected_bot2, include_channels=True) is True
        assert Path(loaded2["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()


def test_same_snapshot_conflicting_yaml_sources_block_while_same_target_different_refs_succeed(
    transition, monkeypatch,
):
    """P1 #2: Conflicting _resolved vs _generated.sources YAML paths within one snapshot block preview & confirm leaving both files untouched; identical target via symlink/absolute succeeds."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    ext_dir = current.parent / "custom_sources"
    ext_dir.mkdir()
    yaml_a = ext_dir / "author_a.yaml"
    yaml_b = ext_dir / "author_b.yaml"
    single_us = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "notifications": {"enabled": False},
        "features": {"close_advice": {"enabled": True}},
        "markets": {"us": {"accounts": ["lx"], "symbols": ["NVDA"]}},
    }
    yaml_a.write_text(yaml.safe_dump(single_us, sort_keys=False), encoding="utf-8")
    yaml_b.write_text(yaml.safe_dump(single_us, sort_keys=False), encoding="utf-8")
    before_a = yaml_a.read_bytes()
    before_b = yaml_b.read_bytes()

    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    _write_real_old_generated_configs(yaml_path=yaml_a, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True)
    # Tamper _generated.sources[market_user].path to point to yaml_b while _resolved points to yaml_a!
    data = json.loads(us_cfg.read_text(encoding="utf-8"))
    for src_item in data["_generated"]["sources"]:
        if src_item.get("role") == "market_user":
            src_item["path"] = str(yaml_b.resolve())
    us_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )
    for confirm in (False, True):
        blocked = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not blocked["ok"] and blocked["status"] == "position_advice_migration_blocked", blocked
        assert yaml_a.read_bytes() == before_a
        assert yaml_b.read_bytes() == before_b
        assert current.resolve() == previous

    # Same canonical file referenced via symlink vs realpath -> MUST succeed!
    alias_a = ext_dir / "author_a_link.yaml"
    alias_a.symlink_to(yaml_a)
    for src_item in data["_generated"]["sources"]:
        if src_item.get("role") == "market_user":
            src_item["path"] = str(alias_a)
    us_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is False


def test_custom_yaml_declared_market_completeness_blocks_missing_sibling_snapshot(transition, monkeypatch):
    """P1 #3: Custom /other/author.yaml declaring US+HK blocks preview & confirm if config.hk.json is missing; once both exist, migrates both markets cleanly."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    ext_dir = current.parent / "custom_dual"
    ext_dir.mkdir()
    custom_yaml = ext_dir / "author.yaml"
    custom_yaml.write_text(
        yaml.safe_dump(_sample_yaml(hk_override={"enabled": True}), sort_keys=False),
        encoding="utf-8",
    )
    before_yaml = custom_yaml.read_bytes()

    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    # Build ONLY US snapshot; HK snapshot is missing!
    _write_real_old_generated_configs(yaml_path=custom_yaml, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True)
    assert not hk_cfg.exists()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )
    for confirm in (False, True):
        blocked = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not blocked["ok"] and blocked["status"] == "position_advice_migration_blocked", blocked
        assert custom_yaml.read_bytes() == before_yaml
        assert current.resolve() == previous

    # Once HK snapshot also exists, both US and HK migrate cleanly!
    _write_real_old_generated_configs(yaml_path=custom_yaml, hk_cfg=hk_cfg, old_version="1.0.0", old_hk_enabled=True)
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is False
    assert json.loads(hk_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is False
    rebuilt_hk, _ = resolve_yaml_runtime_config(repo_root=target, market="hk", config_path=custom_yaml)
    assert rebuilt_hk["close_advice"]["enabled"] is False


@pytest.mark.parametrize("metadata_mode", ["relative_only", "mixed_relative_and_runtime_abs"])
def test_relative_metadata_yaml_missing_in_previous_dir_never_falls_back_to_runtime_decoy(
    transition, monkeypatch, metadata_mode,
):
    """Missing relative YAML in previous_dir must never fall back to a same-named decoy YAML in runtime_root."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    decoy_yaml = runtime / "author.yaml"
    single_us = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "notifications": {"enabled": False},
        "features": {"close_advice": {"enabled": True}},
        "markets": {"us": {"accounts": ["lx"], "symbols": ["NVDA"]}},
    }
    decoy_yaml.write_text(yaml.safe_dump(single_us, sort_keys=False), encoding="utf-8")
    assert not (previous / "author.yaml").exists()

    us_cfg = runtime / "config.us.json"
    _write_real_old_generated_configs(yaml_path=decoy_yaml, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True)
    data = json.loads(us_cfg.read_text(encoding="utf-8"))
    data["_resolved"]["config_yaml_path"] = "author.yaml"
    for src_item in data["_generated"]["sources"]:
        if src_item.get("role") == "market_user":
            src_item["path"] = "author.yaml" if metadata_mode == "relative_only" else str(decoy_yaml.resolve())
    us_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    before_decoy = decoy_yaml.read_bytes()
    before_snapshot = us_cfg.read_bytes()

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )
    for confirm in (False, True):
        blocked = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not blocked["ok"] and blocked["status"] == "position_advice_migration_blocked", blocked
        assert decoy_yaml.read_bytes() == before_decoy
        assert us_cfg.read_bytes() == before_snapshot
        assert current.resolve() == previous


@pytest.mark.parametrize("case", ["valid_absolute", "valid_relative_in_previous", "same_target_relative_and_alias"])
def test_metadata_yaml_preserves_valid_absolute_valid_relative_and_same_target_alias(
    transition, monkeypatch, case,
):
    """Valid absolute path, valid relative path inside previous_dir, and same-target alias all continue to migrate cleanly."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    single_us = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "notifications": {"enabled": False},
        "features": {"close_advice": {"enabled": True}},
        "markets": {"us": {"accounts": ["lx"], "symbols": ["NVDA"]}},
    }
    runtime = current.parent / "runtime"
    runtime.mkdir()
    us_cfg = runtime / "config.us.json"

    if case == "valid_absolute":
        ext_dir = current.parent / "abs_authoring"
        ext_dir.mkdir()
        author_yaml = ext_dir / "author.yaml"
        author_yaml.write_text(yaml.safe_dump(single_us, sort_keys=False), encoding="utf-8")
        _write_real_old_generated_configs(yaml_path=author_yaml, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True)
    else:
        author_yaml = previous / "author.yaml"
        author_yaml.write_text(yaml.safe_dump(single_us, sort_keys=False), encoding="utf-8")
        _write_real_old_generated_configs(yaml_path=author_yaml, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True)
        data = json.loads(us_cfg.read_text(encoding="utf-8"))
        data["_resolved"]["config_yaml_path"] = "author.yaml"
        if case == "valid_relative_in_previous":
            src_ref = "author.yaml"
        else:
            alias_link = current.parent / "author_alias.yaml"
            alias_link.symlink_to(author_yaml)
            src_ref = str(alias_link)
        for src_item in data["_generated"]["sources"]:
            if src_item.get("role") == "market_user":
                src_item["path"] = src_ref
        us_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})

    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert json.loads(us_cfg.read_text(encoding="utf-8"))["close_advice"]["enabled"] is False
    rebuilt_us, _ = resolve_yaml_runtime_config(repo_root=target, market="us", config_path=author_yaml)
    assert rebuilt_us["close_advice"]["enabled"] is False


# ---------------------------------------------------------------------------
# 6. R2 Targeted regressions (single-market profile vs multi-market YAML,
#    cross-boundary rollback guard, unproven config.assistant.json protection)
# ---------------------------------------------------------------------------

def test_single_market_profile_with_multi_market_yaml_blocks_preview_and_confirm(
    transition, monkeypatch,
):
    """R2 #2: A single-market profile (us) referencing a shared us+hk YAML must block preview & confirm without writing."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    doc = _sample_yaml(
        close_advice_block={"enabled": True},
        hk_override={"enabled": True},
    )
    yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg,
        old_version="1.0.0", old_us_enabled=True, old_hk_enabled=True,
    )
    (runtime / "service.profile.json").write_text(json.dumps({
        "service_provider": "systemd",
        "markets": ["us"],
        "config_paths": {"us": str(us_cfg)},
        "config_authoring": {"source": "yaml", "config_yaml": str(yaml_path), "markets": ["us"]},
    }))

    yaml_before = yaml_path.read_bytes()
    us_before = us_cfg.read_bytes()
    hk_before = hk_cfg.read_bytes()
    runner = MigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )

    for confirm in (False, True):
        res = upgrade.service_upgrade(
            repo_root=current, runtime_root=runtime, releases_root=target.parent,
            cache_root=current.parent / "cache", target_version="1.0.1", confirm=confirm,
            cleanup_after_upgrade=False, run_cmd=runner,
        )
        assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
        assert "outside managed targets" in str(res.get("error") or "")
        assert current.resolve() == previous
        assert yaml_path.read_bytes() == yaml_before
        assert us_cfg.read_bytes() == us_before
        assert hk_cfg.read_bytes() == hk_before

    # Counter-check: single-market profile + single-market YAML (declaring ONLY us) succeeds cleanly!
    single_doc = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "notifications": {"enabled": False},
        "features": {"close_advice": {"enabled": True}},
        "markets": {"us": {"accounts": ["lx"], "symbols": ["NVDA"]}},
    }
    yaml_path.write_text(yaml.safe_dump(single_doc, sort_keys=False), encoding="utf-8")
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, old_version="1.0.0", old_us_enabled=True,
    )
    ok_preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert ok_preview["ok"] and ok_preview["status"] == "dry_run", ok_preview


@pytest.mark.parametrize("confirm", [False, True])
def test_rollback_blocks_entering_builtin_v2_from_pre_builtin_and_blocks_current_legacy_group_query(
    transition, confirm,
):
    """R2 #3: service_rollback must block pre-builtin -> builtin_v2 (bypassing migration) and current legacy group-query residue."""
    assert not hasattr(upgrade, "_managed_plugin_selection")

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)
    (target / "src/application/bot").mkdir(parents=True, exist_ok=True)
    (target / "src/application/bot/runtime.py").write_text("# bot\n", encoding="utf-8")
    (target / "src/application/bot/om_chat.scene.json").write_text("{}\n", encoding="utf-8")
    (target / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (target / ".venv/bin/python").symlink_to(sys.executable)
    runtime = current.parent / "runtime"
    runtime.mkdir()

    # 1. pre-builtin (previous) -> builtin_v2 (target) via rollback must block!
    res = upgrade.service_rollback(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        to_version="1.0.1", confirm=confirm, restart_services=False,
    )
    assert not res["ok"] and res["status"] == "position_advice_migration_blocked", res
    assert "om update apply" in str(res.get("error") or "")
    assert current.resolve() == previous

    # 2. Legacy group-query-bot plugin residue in CURRENT (repo) release blocks rollback even to another builtin release!
    other_v2 = target.parent / "1.0.2"
    _write_runtime_target_with_server_deps(other_v2)
    (other_v2 / "VERSION").write_text("1.0.2\n", encoding="utf-8")
    _make_builtin_release(other_v2)
    current.unlink()
    current.symlink_to(target, target_is_directory=True)
    gq_dir = upgrade._legacy_plugin_store_path(target) / "group-query-bot"
    gq_dir.mkdir(parents=True)
    res_gq = upgrade.service_rollback(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        to_version="1.0.2", confirm=confirm, restart_services=False,
    )
    assert not res_gq["ok"] and res_gq["status"] == "group_query_manual_review_required", res_gq
    assert current.resolve() == target


def test_unproven_config_assistant_json_is_not_overwritten_while_proven_copy_is_refreshed(
    transition, monkeypatch,
):
    """R2 #4: Metadata-less config.assistant.json is preserved untouched; proven YAML-generated copy is refreshed."""
    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    doc = _sample_yaml(close_advice_block={"enabled": False})
    doc["bot"] = {
        "enabled": True,
        "active_model": "local",
        "models": {
            "local": {
                "provider": "ollama",
                "model": "fixture-model",
                "context_window_tokens": 24000,
                "max_output_tokens": 2048,
            },
        },
    }
    yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg,
        old_version="1.0.0", old_us_enabled=False, old_hk_enabled=False,
    )
    assistant_path = runtime / "config.assistant.json"
    handwritten = '{"assistant": {"enabled": true, "custom_note": "keep-me"}}\n'
    assistant_path.write_text(handwritten, encoding="utf-8")

    _, bot_targets = upgrade._discover_no_profile_authoring_targets(
        previous_dir=previous, runtime_root=runtime, profile={},
    )
    assert not any(Path(item["config_path"]).resolve() == assistant_path.resolve() for item in bot_targets)

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})
    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    # Hand-written metadata-less config.assistant.json was NOT overwritten!
    assert assistant_path.read_text(encoding="utf-8") == handwritten

    # Proven YAML-generated config.assistant.json IS recognized AND actually rebuilt on confirm!
    from src.application.bot.control.config_loader import load_bot_config
    from src.application.config_yaml import resolve_yaml_bot_config
    from src.application.setup.check import _bot_snapshot_matches_expected

    _write_real_old_generated_configs(yaml_path=yaml_path, bot_cfg=assistant_path, old_version="1.0.0")
    _, bot_targets_proven = upgrade._discover_no_profile_authoring_targets(
        previous_dir=target, runtime_root=runtime, profile={},
    )
    assert any(Path(item["config_path"]).resolve() == assistant_path.resolve() for item in bot_targets_proven)
    next_target = target.parent / "1.0.2"
    _write_runtime_target_with_server_deps(next_target)
    (next_target / "VERSION").write_text("1.0.2\n", encoding="utf-8")
    _make_builtin_release(next_target)
    monkeypatch.setattr(upgrade, "service_upgrade_check", lambda **_: {"ok": True, "latest_version": "1.0.2", "release_tag": "v1.0.2"})
    second = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.2", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert second["ok"] and current.resolve() == next_target, second
    shutil.rmtree(runtime / "upgrade_staging")
    expected_bot2, _ = resolve_yaml_bot_config(repo_root=next_target, config_path=yaml_path)
    assert "upgrade_staging" not in assistant_path.read_text(encoding="utf-8")
    _, loaded_asst = load_bot_config(config_path=assistant_path, repo_root=next_target)
    assert _bot_snapshot_matches_expected(loaded_asst, expected_bot2, include_channels=True) is True
    assert Path(loaded_asst["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()


@pytest.mark.parametrize("counter_case", ["market_schema_and_market", "json_source_format", "market_user_role"])
def test_bot_or_assistant_copy_with_non_bot_or_non_yaml_counter_evidence_is_protected_while_real_bot_rebuilds(
    transition, monkeypatch, counter_case,
):
    """R3 #4: Counter-evidence in _resolved/_generated blocks overwrite in preview & confirm while valid Bot & legacy Bot copies rebuild."""
    from src.application.bot.control.config_loader import load_bot_config
    from src.application.config_yaml import resolve_yaml_bot_config
    from src.application.setup.check import _bot_snapshot_matches_expected

    previous, target, current, _ = transition
    _make_old_external_release(previous)
    _make_builtin_release(target)

    runtime = current.parent / "runtime"
    runtime.mkdir()
    yaml_path = runtime / "config.yaml"
    doc = _sample_yaml(close_advice_block={"enabled": False})
    doc["bot"] = {
        "enabled": True,
        "active_model": "local",
        "models": {
            "local": {
                "provider": "ollama",
                "model": "fixture-model",
                "context_window_tokens": 24000,
                "max_output_tokens": 2048,
            },
        },
    }
    yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    us_cfg = runtime / "config.us.json"
    hk_cfg = runtime / "config.hk.json"
    canonical_bot = runtime / "resolved" / "config.bot.json"
    _write_real_old_generated_configs(
        yaml_path=yaml_path, us_cfg=us_cfg, hk_cfg=hk_cfg, bot_cfg=canonical_bot,
        old_version="1.0.0", old_us_enabled=False, old_hk_enabled=False,
    )

    # Plant a config.assistant.json carrying explicit non-Bot / non-YAML counter-evidence
    assistant_path = runtime / "config.assistant.json"
    if counter_case == "market_schema_and_market":
        payload = {
            "assistant": {"enabled": True},
            "_resolved": {
                "source_format": "yaml",
                "config_yaml_path": str(yaml_path),
                "runtime_schema": "config-json-v1",
                "market": "us",
            },
        }
    elif counter_case == "json_source_format":
        other_yaml = current.parent / "other.yaml"
        other_yaml.write_text("markets: {}\n", encoding="utf-8")
        payload = {
            "assistant": {"enabled": True},
            "_resolved": {
                "source_format": "json",
                "config_yaml_path": str(other_yaml),
            },
        }
    else:
        payload = {
            "assistant": {"enabled": True},
            "_generated": {
                "source_format": "yaml",
                "sources": [{"role": "market_user", "path": str(yaml_path)}],
            },
        }
    original_assistant = json.dumps(payload, indent=2) + "\n"
    assistant_path.write_text(original_assistant, encoding="utf-8")

    # Also plant a genuine legacy YAML Bot copy at config.bot.json WITHOUT modern runtime_schema field!
    legacy_bot = runtime / "config.bot.json"
    _write_real_old_generated_configs(yaml_path=yaml_path, bot_cfg=legacy_bot, old_version="1.0.0")
    legacy_data = json.loads(legacy_bot.read_text(encoding="utf-8"))
    legacy_data.get("_resolved", {}).pop("runtime_schema", None)
    legacy_bot.write_text(json.dumps(legacy_data, indent=2) + "\n", encoding="utf-8")

    _, bot_targets = upgrade._discover_no_profile_authoring_targets(
        previous_dir=previous, runtime_root=runtime, profile={},
    )
    targeted_paths = {Path(item["config_path"]).resolve() for item in bot_targets}
    assert assistant_path.resolve() not in targeted_paths
    assert canonical_bot.resolve() in targeted_paths
    assert legacy_bot.resolve() in targeted_paths

    _enable_real_config_pipeline(monkeypatch)
    monkeypatch.setattr(upgrade, "_reconcile_services_from_current_release", lambda **_: {"checked": True, "supported": True, "summary": {"ok": True}})
    monkeypatch.setattr(upgrade, "_restart_services_from_loaded_profile", lambda **_: [])
    monkeypatch.setattr(upgrade, "_post_upgrade_service_health", lambda **_: {"ok": True})
    monkeypatch.setattr(upgrade, "_cleanup_upgrade_venvs", lambda **_: {"status": "skipped"})
    runner = RealBuildMigrationRuntime(
        previous,
        probe_payload={"installed": False, "loadable": False, "dist_version": None, "load_error": None},
    )

    # Preview protects all files
    preview = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=False,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert preview["ok"] and preview["status"] == "dry_run", preview
    assert assistant_path.read_text(encoding="utf-8") == original_assistant

    # Confirm preserves counter-evidence assistant file byte-for-byte AND actually rebuilds canonical + legacy Bot copies!
    applied = upgrade.service_upgrade(
        repo_root=current, runtime_root=runtime, releases_root=target.parent,
        cache_root=current.parent / "cache", target_version="1.0.1", confirm=True,
        cleanup_after_upgrade=False, run_cmd=runner,
    )
    assert applied["ok"] and current.resolve() == target, applied
    assert assistant_path.read_text(encoding="utf-8") == original_assistant
    shutil.rmtree(runtime / "upgrade_staging")
    expected_bot, _ = resolve_yaml_bot_config(repo_root=target, config_path=yaml_path)
    for bp in (canonical_bot, legacy_bot):
        assert "upgrade_staging" not in bp.read_text(encoding="utf-8")
        _, loaded = load_bot_config(config_path=bp, repo_root=target)
        assert _bot_snapshot_matches_expected(loaded, expected_bot, include_channels=True) is True
        assert Path(loaded["_resolved"]["config_yaml_path"]).resolve() == yaml_path.resolve()
