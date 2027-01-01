"""Isolated dual-market + Bot service_upgrade / rollback / verify tests for combo_yield Stage-2 hard-lock."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from typing import Any

import pytest
import yaml

from src.application import service_upgrade as upgrade


REPO_ROOT = Path(__file__).resolve().parents[2]
OLD_BASELINE_COMMIT = "854a4b1232bd8c9bd159eea4adc78229275bd7fb"
OLD_VERSION = "4.6.83"
TARGET_VERSION = "4.6.84"
_EXPORT_PATHS = ("VERSION", "src", "domain", "configs", "scripts", "plugins")


def _write_isolated_om_wrapper(rel: Path, *, is_archived: bool) -> None:
    """Create an executable ./om wrapper bound strictly to this release's own code and config tree."""
    om_bin = rel / "om"
    isolation_block = (
        f"repo_root = Path({str(REPO_ROOT.resolve())!r}).resolve()\n"
        "sys.path = [p for p in sys.path if Path(p or '.').resolve() != repo_root]\n"
        "sys.path.insert(0, str(release_dir))\n"
        "from src.application import runtime_paths\n"
        "from src.interfaces.cli import main as cli_main\n"
        "loaded_path = Path(runtime_paths.__file__).resolve()\n"
        "if not loaded_path.is_relative_to(release_dir):\n"
        "    raise RuntimeError(f'release isolation violated: {loaded_path} not under {release_dir}')\n"
        if is_archived
        else (
            "sys.path.insert(0, str(release_dir))\n"
            "from src.application import runtime_paths\n"
            "from src.interfaces.cli import main as cli_main\n"
        )
    )
    om_bin.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"release_dir = Path({str(rel.resolve())!r}).resolve()\n"
        f"{isolation_block}"
        "runtime_paths.repo_base = lambda: release_dir\n"
        "cli_main.repo_base = lambda: release_dir\n"
        "raise SystemExit(cli_main.main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    om_bin.chmod(0o755)


def _export_git_commit_release(releases_root: Path, *, commit: str, version: str) -> Path:
    """Export the real historical release source tree and default configs from a fixed git commit offline."""
    rel = releases_root / version
    rel.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", commit, *_EXPORT_PATHS],
        capture_output=True,
        check=True,
        timeout=60,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
        tar.extractall(path=rel, filter="data")
    actual_version = (rel / "VERSION").read_text(encoding="utf-8").strip()
    assert actual_version == version, f"expected {version} at {commit}, got {actual_version}"
    _write_isolated_om_wrapper(rel, is_archived=True)
    return rel


def _make_current_release(releases_root: Path, *, version: str) -> Path:
    """Create an isolated target release directory pointing at the current working tree source."""
    rel = releases_root / version
    rel.mkdir(parents=True, exist_ok=True)
    (rel / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    for name in _EXPORT_PATHS:
        if name == "VERSION":
            continue
        target = REPO_ROOT / name
        if target.exists():
            os.symlink(target, rel / name)
    _write_isolated_om_wrapper(rel, is_archived=False)
    return rel


def _real_run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 120,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if cwd is not None:
        env["PYTHONPATH"] = str(cwd)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _run_release_verify_subprocess(*, release_dir: Path, current_link: Path, runtime_root: Path) -> dict[str, Any]:
    """Execute service_upgrade_verify using the exact Python code inside release_dir."""
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"release_dir = Path({str(release_dir.resolve())!r}).resolve()\n"
        f"repo_root = Path({str(REPO_ROOT.resolve())!r}).resolve()\n"
        "if release_dir != repo_root:\n"
        "    sys.path = [p for p in sys.path if Path(p or '.').resolve() != repo_root]\n"
        "sys.path.insert(0, str(release_dir))\n"
        "from src.application import service_upgrade as su\n"
        "loaded = Path(su.__file__).resolve()\n"
        "assert loaded.is_relative_to(release_dir), f'wrong module loaded: {loaded}'\n"
        "res = su.service_upgrade_verify(\n"
        f"    repo_root=Path({str(current_link)!r}),\n"
        f"    runtime_root=Path({str(runtime_root)!r}),\n"
        "    check_latest=False,\n"
        ")\n"
        "print(json.dumps(res, ensure_ascii=False))\n"
    )
    proc = _real_run_cmd([sys.executable, "-c", script], cwd=release_dir)
    assert proc.returncode == 0, f"verify subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _inert_legacy_yaml() -> dict[str, Any]:
    return {
        "notifications": {"enabled": False},
        "accounts": {
            "lx": {
                "type": "futu",
                "futu": {"trd_env": "REAL"},
                "futu_account_id": "12345678",
            }
        },
        "trade_intake": {
            "combo_reconciliation": {
                "accounts": {"lx": "off"},
            }
        },
        "markets": {
            "us": {
                "accounts": ["lx"],
                "symbols": ["NVDA"],
                "overrides": {
                    "NVDA": {
                        "sell_put": {"enabled": True, "dte": [20, 45], "strike": [80, 120]},
                        "combo_yield": {"enabled": False},
                    }
                },
            },
            "hk": {
                "accounts": ["lx"],
                "symbols": ["0700.HK"],
                "overrides": {
                    "0700.HK": {
                        "sell_put": {"enabled": True, "dte": [20, 60], "strike": [300, 400]},
                        "combo_yield": False,
                    }
                },
            },
        },
        "bot": {
            "enabled": False,
            "context_window_messages": 8,
        },
    }


def _seed_isolated_install(tmp_path: Path, *, yaml_doc: dict[str, Any]) -> dict[str, Path]:
    releases = tmp_path / "releases"
    old_release = _export_git_commit_release(
        releases,
        commit=OLD_BASELINE_COMMIT,
        version=OLD_VERSION,
    )
    new_release = _make_current_release(releases, version=TARGET_VERSION)
    current_link = tmp_path / "current"
    os.symlink(old_release, current_link)

    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    config_yaml = runtime / "config.yaml"
    config_yaml.write_text(yaml.safe_dump(yaml_doc, sort_keys=False), encoding="utf-8")

    # Seed v4.6.83-era live runtime JSONs (including legacy combo_yield: {enabled: false}) & Bot config.
    us_live = runtime / "config.us.json"
    hk_live = runtime / "config.hk.json"
    bot_live = runtime / "resolved" / "config.bot.json"
    bot_live.parent.mkdir(parents=True, exist_ok=True)
    for market, path, sym in (("us", us_live, "NVDA"), ("hk", hk_live, "0700.HK")):
        path.write_text(
            json.dumps(
                {
                    "accounts": ["lx"],
                    "symbols": [{"symbol": sym, "combo_yield": {"enabled": False}}],
                    "_generated": {"source_format": "yaml", "version": OLD_VERSION, "market": market},
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
    bot_live.write_text(json.dumps({"bot": {"enabled": False}}, ensure_ascii=False) + "\n", encoding="utf-8")

    (runtime / "service.profile.json").write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "repo_root": str(current_link),
                "markets": ["us", "hk"],
                "config_authoring": {
                    "source": "yaml",
                    "config_yaml": str(config_yaml),
                    "markets": ["us", "hk"],
                },
                "config_paths": {"us": str(us_live), "hk": str(hk_live)},
                "bot_config_path": str(bot_live),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return {
        "releases": releases,
        "old_release": old_release,
        "new_release": new_release,
        "current": current_link,
        "runtime": runtime,
        "config_yaml": config_yaml,
        "us_live": us_live,
        "hk_live": hk_live,
        "bot_live": bot_live,
    }


def _clean_stage2_yaml() -> dict[str, Any]:
    doc = _inert_legacy_yaml()
    doc.pop("trade_intake", None)
    doc["markets"]["us"]["overrides"]["NVDA"].pop("combo_yield", None)
    doc["markets"]["hk"]["overrides"]["0700.HK"].pop("combo_yield", None)
    return doc


def test_stage2_blocks_unmigrated_inert_yaml_then_migrate_upgrade_verify_and_rollback(tmp_path: Path) -> None:
    env = _seed_isolated_install(tmp_path, yaml_doc=_inert_legacy_yaml())
    operations: list[dict[str, Any]] = []

    # Sanity-check that old_release is genuinely v4.6.83 (854a4b123) with legacy combo_yield defaults,
    # while new_release has retired combo_yield defaults.
    old_system = json.loads((env["old_release"] / "configs" / "system.json").read_text(encoding="utf-8"))
    new_system = json.loads((env["new_release"] / "configs" / "system.json").read_text(encoding="utf-8"))
    for market in ("us", "hk"):
        assert "combo_yield" in old_system["markets"][market]["symbol_defaults"]
        assert "combo_yield" not in new_system["markets"][market]["symbol_defaults"]

    # 1. Stage-2 hard-blocks even inert combo_yield / combo_reconciliation during pre_switch with zero live mutation.
    before_us = env["us_live"].read_bytes()
    before_hk = env["hk_live"].read_bytes()
    before_bot = env["bot_live"].read_bytes()
    before_link = env["current"].resolve()
    with pytest.raises(upgrade.RuntimeConfigPrepareError, match="pre_switch"):
        upgrade._prepare_runtime_configs_for_release(
            previous_dir=env["old_release"],
            target_dir=env["new_release"],
            runtime_root=env["runtime"],
            releases_root=env["releases"],
            run_cmd=_real_run_cmd,
            operations=operations,
        )
    assert env["current"].resolve() == before_link == env["old_release"].resolve()
    assert env["us_live"].read_bytes() == before_us
    assert env["hk_live"].read_bytes() == before_hk
    assert env["bot_live"].read_bytes() == before_bot

    # 2. Remove inert legacy keys explicitly from config.yaml and re-verify staged upgrade.
    raw_yaml = yaml.safe_load(env["config_yaml"].read_text(encoding="utf-8"))
    raw_yaml.get("trade_intake", {}).pop("combo_reconciliation", None)
    raw_yaml["markets"]["us"]["overrides"]["NVDA"].pop("combo_yield", None)
    raw_yaml["markets"]["hk"]["overrides"]["0700.HK"].pop("combo_yield", None)
    env["config_yaml"].write_text(yaml.safe_dump(raw_yaml, sort_keys=False, allow_unicode=True), encoding="utf-8")
    migrated_yaml = yaml.safe_load(env["config_yaml"].read_text(encoding="utf-8"))
    assert "combo_reconciliation" not in migrated_yaml.get("trade_intake", {})
    assert "combo_yield" not in migrated_yaml["markets"]["us"]["overrides"]["NVDA"]
    assert "combo_yield" not in migrated_yaml["markets"]["hk"]["overrides"]["0700.HK"]

    # 3. After migration, pre_switch staged rebuild & validate for us, hk, and Bot succeeds.
    upgrade_ops: list[dict[str, Any]] = []
    prepared = upgrade._prepare_runtime_configs_for_release(
        previous_dir=env["old_release"],
        target_dir=env["new_release"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        run_cmd=_real_run_cmd,
        operations=upgrade_ops,
    )
    assert prepared["status"] == "prepared"
    assert len(prepared["artifacts"]) == 3  # us, hk, bot

    # 4. Switch symlink, commit staged configs, and post_switch validate.
    upgrade._switch_current_symlink(current_link=env["current"], target_dir=env["new_release"])
    commit = upgrade._commit_prepared_runtime_configs(prepared=prepared, operations=upgrade_ops)
    assert commit["status"] == "committed"
    post = upgrade._validate_committed_runtime_configs(
        prepared=prepared,
        cwd=env["current"],
        run_cmd=_real_run_cmd,
        operations=upgrade_ops,
    )
    assert len(post) == 2
    assert {item["market"] for item in post} == {"us", "hk"}
    upgrade._update_manifest_state(commit.get("manifest_path"), state="completed")
    upgrade.write_upgrade_status(
        runtime_root=env["runtime"],
        payload={
            "ok": True,
            "status": "upgraded",
            "current_version": OLD_VERSION,
            "target_version": TARGET_VERSION,
            "symlink_switched": True,
            "config_rebuilt": True,
            "service_health": {
                "ok": True,
                "status": "ok",
                "checked": 1,
                "active": 1,
                "failed": 0,
                "checks": [
                    {"service": "options-monitor-trade-intake.service", "check": "is-active", "ok": True},
                ],
            },
        },
    )

    # 5. Independently verify active version, identity, freshness, and absence of combo_yield / combo_reconciliation.
    verify = upgrade.service_upgrade_verify(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        check_latest=False,
    )
    assert verify["ok"] is True
    assert verify["version"]["current"] == TARGET_VERSION
    for market in ("us", "hk"):
        assert verify["config"][market]["ok"] is True
        assert verify["config"][market]["identity_ok"] is True
        assert verify["config"][market]["freshness_ok"] is True
        assert verify["config"][market]["version_ok"] is True
        payload = json.loads((env["runtime"] / f"config.{market}.json").read_text(encoding="utf-8"))
        assert all("combo_yield" not in item for item in payload["symbols"])
        assert "combo_reconciliation" not in payload.get("trade_intake", {})

    # 6. Rollback to REAL v4.6.83 (854a4b123) using the cleaned config.yaml:
    #    pre_switch rebuild (old parser + old system.json) -> switch -> commit -> post_switch -> old verify.
    rb_ops: list[dict[str, Any]] = []
    rb_prepared = upgrade._prepare_runtime_configs_for_release(
        previous_dir=env["new_release"],
        target_dir=env["old_release"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        run_cmd=_real_run_cmd,
        operations=rb_ops,
    )
    assert rb_prepared["status"] == "prepared"
    upgrade._switch_current_symlink(current_link=env["current"], target_dir=env["old_release"])
    rb_commit = upgrade._commit_prepared_runtime_configs(prepared=rb_prepared, operations=rb_ops)
    assert rb_commit["status"] == "committed"
    rb_post = upgrade._validate_committed_runtime_configs(
        prepared=rb_prepared,
        cwd=env["current"],
        run_cmd=_real_run_cmd,
        operations=rb_ops,
    )
    assert len(rb_post) == 2
    assert {item["market"] for item in rb_post} == {"us", "hk"}

    # Verify via the real archived v4.6.83 verify implementation.
    rb_verify_old = _run_release_verify_subprocess(
        release_dir=env["old_release"],
        current_link=env["current"],
        runtime_root=env["runtime"],
    )
    assert rb_verify_old["ok"] is True, rb_verify_old
    assert rb_verify_old["version"]["current"] == OLD_VERSION
    for market in ("us", "hk"):
        assert rb_verify_old["config"][market]["ok"] is True
        assert rb_verify_old["config"][market]["identity_ok"] is True
        assert rb_verify_old["config"][market]["freshness_ok"] is True
        assert rb_verify_old["config"][market]["version_ok"] is True
        # Prove the real v4.6.83 parser + v4.6.83 configs/system.json rebuilt the runtime JSONs:
        # v4.6.83 injects legacy combo_yield defaults onto each symbol even when cleaned config.yaml omits them.
        rebuilt_old = json.loads((env["runtime"] / f"config.{market}.json").read_text(encoding="utf-8"))
        assert rebuilt_old["symbols"]
        for sym_cfg in rebuilt_old["symbols"]:
            assert isinstance(sym_cfg.get("combo_yield"), dict), sym_cfg
            assert sym_cfg["combo_yield"].get("enabled") is False
            assert sym_cfg["combo_yield"].get("structure_mode") == "same_expiry_pair"
            assert sym_cfg["combo_yield"].get("variant") == "sp_lc"


@pytest.mark.parametrize(
    "mutate_yaml",
    [
        pytest.param(
            lambda doc: doc["markets"]["us"]["overrides"]["NVDA"].__setitem__("combo_yield", {"enabled": False}),
            id="inert_combo_yield_dict",
        ),
        pytest.param(
            lambda doc: doc["markets"]["hk"]["overrides"]["0700.HK"].__setitem__("combo_yield", False),
            id="inert_combo_yield_bool",
        ),
        pytest.param(
            lambda doc: doc["markets"]["us"]["overrides"]["NVDA"].__setitem__("combo_yield", True),
            id="active_combo_yield",
        ),
        pytest.param(
            lambda doc: doc.__setitem__(
                "trade_intake", {"combo_reconciliation": {"accounts": {"lx": "off"}}}
            ),
            id="inert_combo_reconciliation_off",
        ),
        pytest.param(
            lambda doc: doc.__setitem__(
                "trade_intake", {"combo_reconciliation": {"accounts ": {"lx": "auto"}}}
            ),
            id="trailing_space_accounts_key",
        ),
    ],
)
def test_stage2_upgrade_blocks_any_combo_config_in_pre_switch_with_zero_live_mutation(
    tmp_path: Path,
    mutate_yaml: Any,
) -> None:
    bad_yaml = _clean_stage2_yaml()
    mutate_yaml(bad_yaml)
    env = _seed_isolated_install(tmp_path, yaml_doc=bad_yaml)
    before_us = env["us_live"].read_bytes()
    before_hk = env["hk_live"].read_bytes()
    before_bot = env["bot_live"].read_bytes()
    before_link = env["current"].resolve()
    operations: list[dict[str, Any]] = []

    with pytest.raises(upgrade.RuntimeConfigPrepareError, match="pre_switch"):
        upgrade._prepare_runtime_configs_for_release(
            previous_dir=env["old_release"],
            target_dir=env["new_release"],
            runtime_root=env["runtime"],
            releases_root=env["releases"],
            run_cmd=_real_run_cmd,
            operations=operations,
        )

    assert env["current"].resolve() == before_link == env["old_release"].resolve()
    assert env["us_live"].read_bytes() == before_us
    assert env["hk_live"].read_bytes() == before_hk
    assert env["bot_live"].read_bytes() == before_bot
