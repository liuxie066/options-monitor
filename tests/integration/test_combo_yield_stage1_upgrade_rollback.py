"""Isolated dual-market + Bot service_upgrade / rollback / verify tests for combo_yield Stage 1 transition."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

from src.application import service_upgrade as upgrade
from src.application.config_switch_migration import migrate_yaml_switches


REPO_ROOT = Path(__file__).resolve().parents[2]
OLD_VERSION = "4.6.83"
TARGET_VERSION = "4.6.84"


def _make_isolated_release(releases_root: Path, version: str) -> Path:
    """Create a lightweight isolated release dir pointing at real source code with an isolated VERSION."""
    rel = releases_root / version
    rel.mkdir(parents=True, exist_ok=True)
    (rel / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    for name in ("src", "domain", "configs", "scripts", "plugins"):
        target = REPO_ROOT / name
        if target.exists():
            os.symlink(target, rel / name)
    # Create an executable ./om wrapper that invokes the real CLI bound to this isolated release dir.
    om_bin = rel / "om"
    om_bin.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        "from src.application import runtime_paths\n"
        "from src.interfaces.cli import main as cli_main\n"
        f"release_dir = Path({str(rel)!r}).resolve()\n"
        "runtime_paths.repo_base = lambda: release_dir\n"
        "cli_main.repo_base = lambda: release_dir\n"
        "raise SystemExit(cli_main.main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    om_bin.chmod(0o755)
    return rel


def _real_run_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120, **kwargs: Any) -> subprocess.CompletedProcess[str]:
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


def _inert_stage1_yaml() -> dict[str, Any]:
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
    old_release = _make_isolated_release(releases, OLD_VERSION)
    new_release = _make_isolated_release(releases, TARGET_VERSION)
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
                    "_generated": {"source_format": "yaml", "version": "4.6.83", "market": market},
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


def test_stage1_dual_market_and_bot_upgrade_verify_then_migrate_and_rollback(tmp_path: Path) -> None:
    env = _seed_isolated_install(tmp_path, yaml_doc=_inert_stage1_yaml())
    operations: list[dict[str, Any]] = []

    # 1. pre_switch staged rebuild & validate for us, hk, and Bot against target release.
    prepared = upgrade._prepare_runtime_configs_for_release(
        previous_dir=env["old_release"],
        target_dir=env["new_release"],
        runtime_root=env["runtime"],
        releases_root=env["releases"],
        run_cmd=_real_run_cmd,
        operations=operations,
    )
    assert prepared["status"] == "prepared"
    assert len(prepared["artifacts"]) == 3  # us, hk, bot

    # 2. Switch symlink, commit staged configs, and post_switch validate.
    upgrade._switch_current_symlink(current_link=env["current"], target_dir=env["new_release"])
    commit = upgrade._commit_prepared_runtime_configs(prepared=prepared, operations=operations)
    assert commit["status"] == "committed"
    post = upgrade._validate_committed_runtime_configs(
        prepared=prepared,
        cwd=env["current"],
        run_cmd=_real_run_cmd,
        operations=operations,
    )
    assert len(post) == 2
    assert {item["market"] for item in post} == {"us", "hk"}

    # 3. Independently verify active version, identity, freshness, and absence of combo_yield / combo_reconciliation.
    verify = upgrade.service_upgrade_verify(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        check_latest=False,
    )
    assert verify["ok"] is True
    for market in ("us", "hk"):
        assert verify["config"][market]["ok"] is True
        assert verify["config"][market]["identity_ok"] is True
        assert verify["config"][market]["freshness_ok"] is True
        assert verify["config"][market]["version_ok"] is True
        payload = json.loads((env["runtime"] / f"config.{market}.json").read_text(encoding="utf-8"))
        assert all("combo_yield" not in item for item in payload["symbols"])
        assert "combo_reconciliation" not in payload.get("trade_intake", {})

    # 4. Run om config migrate-switches preview + double-hash apply on config.yaml.
    preview = migrate_yaml_switches(
        repo_root=env["new_release"],
        config_path=env["config_yaml"],
        runtime_root=env["runtime"],
    )
    assert preview["changed"] is True
    cli_apply = _real_run_cmd(
        [
            "./om",
            "config",
            "migrate-switches",
            "--config-yaml",
            str(env["config_yaml"]),
            "--runtime-root",
            str(env["runtime"]),
            "--apply",
            "--confirm",
            "--expected-source-sha256",
            preview["source_revision"]["before_sha256"],
            "--expected-preview-sha256",
            preview["preview_sha256"],
        ],
        cwd=env["new_release"],
    )
    assert cli_apply.returncode == 0, cli_apply.stderr
    applied_payload = json.loads(cli_apply.stdout)
    assert applied_payload["write_applied"] is True
    migrated_yaml = yaml.safe_load(env["config_yaml"].read_text(encoding="utf-8"))
    assert "combo_reconciliation" not in migrated_yaml.get("trade_intake", {})
    assert "combo_yield" not in migrated_yaml["markets"]["us"]["overrides"]["NVDA"]
    assert "combo_yield" not in migrated_yaml["markets"]["hk"]["overrides"]["0700.HK"]

    # 5. Rollback to v4.6.83 using the cleaned config.yaml: pre_switch rebuild -> switch -> commit -> post_switch -> verify.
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
    rb_verify = upgrade.service_upgrade_verify(
        repo_root=env["current"],
        runtime_root=env["runtime"],
        check_latest=False,
    )
    assert rb_verify["ok"] is True
    assert rb_verify["version"]["current"] == "4.6.83"
    for market in ("us", "hk"):
        assert rb_verify["config"][market]["identity_ok"] is True
        assert rb_verify["config"][market]["freshness_ok"] is True
        assert rb_verify["config"][market]["version_ok"] is True


def test_stage1_upgrade_blocks_active_combo_yield_in_pre_switch_with_zero_live_mutation(tmp_path: Path) -> None:
    bad_yaml = _inert_stage1_yaml()
    bad_yaml["markets"]["us"]["overrides"]["NVDA"]["combo_yield"] = True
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
