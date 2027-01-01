"""WU-1 offline regression suite: built-in consolidation, migration, cleanup, rollback, and SDK selection."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import textwrap

import pytest

from src.application import plugin_runtime, service_cleanup, service_upgrade
from src.application.optional_sdk_selection import (
    OptionalSdkSelectionError,
    resolve_install_effective_sdk_selection,
    resolve_optional_sdk_selection,
)
from src.application.plugin_runtime import (
    PLUGINS,
    PLUGIN_CATALOG,
    PLUGIN_CATALOG_SCHEMA_VERSION,
    RETIRED_EXTERNAL_DISTRIBUTIONS,
    builtin_plugin_available,
    detect_retired_plugin_distributions,
    list_plugins,
    require_plugin,
    validate_plugin_import,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def _active_test_venv_dir() -> Path:
    repo_venv = REPO_ROOT / ".venv"
    if (repo_venv / "bin" / "python").is_file():
        return repo_venv
    return Path(sys.prefix)


def _legacy_identity(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:24]


def _make_fake_dist_info(site_dir: Path, dist_name: str, version: str = "0.1.0") -> Path:
    norm = dist_name.replace("-", "_")
    dist_info = site_dir / f"{norm}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    return dist_info


def test_catalog_schema_v3_all_seven_builtin_and_zero_meta_path_aliases() -> None:
    assert PLUGIN_CATALOG_SCHEMA_VERSION == 3
    assert PLUGIN_CATALOG["schema_version"] == 3
    assert set(PLUGINS) == {
        "pm",
        "position-advice",
        "feishu",
        "wechat",
        "market-opend",
        "broker-futu",
        "broker-longbridge",
    }
    assert all(item["delivery"] == "builtin" for item in PLUGINS.values())
    assert plugin_runtime.external_plugin_ids() == ()
    assert len(plugin_runtime.builtin_plugin_ids()) == 7

    # Cold-start isolated process must not register any legacy finder or import SDKs or om_* aliases.
    probe = (
        "import importlib.util, json, sys\n"
        "sys.dont_write_bytecode = True\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import src\n"
        "import src.application.plugin_runtime as pr\n"
        "finders = [type(f).__name__ for f in sys.meta_path]\n"
        "legacy_mods = ['om_pm_plugin', 'om_position_advice_plugin', 'om_feishu_channel', "
        "'om_wechat_channel', 'om_market_opend', 'om_broker_futu', 'om_broker_longbridge']\n"
        "legacy_specs = {m: (importlib.util.find_spec(m) is not None) for m in legacy_mods}\n"
        "sdks = {s: (s in sys.modules) for s in ('futu', 'lark_oapi', 'longbridge')}\n"
        "print(json.dumps({'finders': finders, 'legacy_specs': legacy_specs, 'sdks': sdks}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(proc.stdout)
    assert not any("OfficialPlugin" in f or "BuiltinLegacyAlias" in f for f in data["finders"])
    assert not any(data["legacy_specs"].values())
    assert data["sdks"] == {"futu": False, "lark_oapi": False, "longbridge": False}


def test_builtin_plugin_available_guards_symlinks_and_allows_symlinked_release_root(tmp_path: Path) -> None:
    real_release = tmp_path / "releases" / "4.6.125"
    (real_release / "src/application").mkdir(parents=True)
    (real_release / "src/application/plugin_runtime.py").write_text(
        (REPO_ROOT / "src/application/plugin_runtime.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (real_release / "VERSION").write_text("4.6.125\n", encoding="utf-8")
    feishu_dir = real_release / "src/adapters/feishu"
    feishu_dir.mkdir(parents=True)
    (feishu_dir / "__init__.py").write_text("", encoding="utf-8")
    (feishu_dir / "bot.py").write_text("", encoding="utf-8")
    (feishu_dir / "ws_client.py").write_text("", encoding="utf-8")

    # Symlinked release root (current -> releases/4.6.125) is allowed.
    current_link = tmp_path / "current"
    current_link.symlink_to(real_release)
    assert builtin_plugin_available("feishu", repo_root=current_link) is True

    # Symlinked submodule escaping tree must be rejected.
    outside = tmp_path / "outside_ws.py"
    outside.write_text("# escaped\n", encoding="utf-8")
    (feishu_dir / "ws_client.py").unlink()
    (feishu_dir / "ws_client.py").symlink_to(outside)
    assert builtin_plugin_available("feishu", repo_root=current_link) is False

    # Restore file and test symlinked package dir escaping tree.
    (feishu_dir / "ws_client.py").unlink()
    (feishu_dir / "ws_client.py").write_text("", encoding="utf-8")
    assert builtin_plugin_available("feishu", repo_root=current_link) is True

    outside_pkg = tmp_path / "outside_feishu"
    outside_pkg.mkdir()
    (outside_pkg / "__init__.py").write_text("", encoding="utf-8")
    (outside_pkg / "bot.py").write_text("", encoding="utf-8")
    (outside_pkg / "ws_client.py").write_text("", encoding="utf-8")
    for f in feishu_dir.iterdir():
        f.unlink()
    feishu_dir.rmdir()
    feishu_dir.symlink_to(outside_pkg)
    assert builtin_plugin_available("feishu", repo_root=current_link) is False


def test_list_plugins_read_only_sdk_status_and_retired_distribution_warning(tmp_path: Path, monkeypatch) -> None:
    fake_site = tmp_path / "fake_site"
    fake_site.mkdir()
    _make_fake_dist_info(fake_site, "om-market-opend-plugin", "4.6.124")
    _make_fake_dist_info(fake_site, "om-pm-plugin", "0.1.0")

    detected = detect_retired_plugin_distributions(search_path=[str(fake_site)])
    assert [row["distribution"] for row in detected] == ["om-market-opend-plugin", "om-pm-plugin"]

    # Missing optional SDK (e.g. longbridge) must NOT mark built-in capability invalid.
    monkeypatch.setattr(
        plugin_runtime,
        "detect_retired_plugin_distributions",
        lambda: detected,
    )
    payload = list_plugins(repo_root=REPO_ROOT)
    assert payload["ok"] is True
    assert len(payload["plugins"]) == 7
    assert all(row["status"] == "builtin" and row["installed"] is True and row["compatible"] is True for row in payload["plugins"])
    lb_row = next(row for row in payload["plugins"] if row["id"] == "broker-longbridge")
    assert lb_row["sdk_distribution"] == "longbridge"
    assert lb_row["sdk_requirement"] == "requirements/longbridge.txt"
    assert lb_row["status"] == "builtin"
    assert payload["retired_distributions"] == detected
    assert payload["warnings"] and "om-market-opend-plugin" in payload["warnings"][0]

    # All 7 built-in modules load via require_plugin and validate_plugin_import(require_optional_sdk=False).
    for pid in PLUGINS:
        mod = require_plugin(pid)
        assert mod is not None
        validate_plugin_import(pid, require_optional_sdk=False)


def test_optional_sdk_selection_matrix_and_fail_closed(tmp_path: Path) -> None:
    # 1. All disabled
    rt1 = tmp_path / "rt_off"
    rt1.mkdir()
    (rt1 / "config.yaml").write_text(
        textwrap.dedent(
            """\
            accounts:
              lx:
                type: futu
            markets:
              us:
                accounts: [lx]
            channels:
              feishu:
                enabled: true
                notify_enabled: true
                receive_enabled: false
            """
        ),
        encoding="utf-8",
    )
    res1 = resolve_optional_sdk_selection(runtime_root=rt1)
    assert res1["include_feishu"] is False
    assert res1["include_longbridge"] is False

    # 2. Feishu WS enabled only
    rt2 = tmp_path / "rt_feishu"
    rt2.mkdir()
    (rt2 / "config.yaml").write_text(
        textwrap.dedent(
            """\
            accounts:
              lx:
                type: futu
            markets:
              us:
                accounts: [lx]
            channels:
              feishu:
                enabled: true
                receive_enabled: true
            """
        ),
        encoding="utf-8",
    )
    res2 = resolve_optional_sdk_selection(runtime_root=rt2)
    assert res2["include_feishu"] is True
    assert res2["include_longbridge"] is False

    # 3. Longbridge single-string & mixed-case account in YAML
    rt3 = tmp_path / "rt_lb_str"
    rt3.mkdir()
    (rt3 / "config.yaml").write_text(
        textwrap.dedent(
            """\
            accounts:
              LB:
                type: LongBridge
            markets:
              hk:
                accounts: "LB"
            """
        ),
        encoding="utf-8",
    )
    res3 = resolve_optional_sdk_selection(runtime_root=rt3)
    assert res3["include_feishu"] is False
    assert res3["include_longbridge"] is True

    # 4. Bare runtime JSON with list accounts + legacy profile feishu_ws (no channels section)
    rt4 = tmp_path / "rt_legacy_profile"
    rt4.mkdir()
    (rt4 / "service.profile.json").write_text(
        json.dumps({"feishu_ws": {"enabled": True}}),
        encoding="utf-8",
    )
    (rt4 / "config.us.json").write_text(
        json.dumps(
            {
                "accounts": ["LX", "LB"],
                "account_settings": {
                    "lx": {"type": "futu"},
                    "lb": {"type": "longbridge", "longbridge": {"account_id": "LB-1", "region": "ap", "trd_env": "REAL", "credentials_env_prefix": "OM_LB"}},
                },
            }
        ),
        encoding="utf-8",
    )
    res4 = resolve_optional_sdk_selection(runtime_root=rt4)
    assert res4["include_feishu"] is True
    assert res4["include_longbridge"] is True

    # 5. Corrupt config fails closed
    rt5 = tmp_path / "rt_corrupt"
    rt5.mkdir()
    (rt5 / "config.yaml").write_text("accounts: [broken\n", encoding="utf-8")
    with pytest.raises(OptionalSdkSelectionError):
        resolve_optional_sdk_selection(runtime_root=rt5)


def test_install_effective_sdk_selection_env_file_local_env_and_isolation(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    release_dir = prefix / "releases" / "v4.6.125"
    release_dir.mkdir(parents=True)
    iso_home = tmp_path / "home"
    iso_home.mkdir()

    # Synthetic runtime root with Longbridge enabled, pointed to by synthetic OM_ENV_FILE.
    env_rt = tmp_path / "env_runtime"
    env_rt.mkdir()
    (env_rt / "config.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    synth_env_file = tmp_path / "synthetic.env"
    synth_env_file.write_text(f"OM_RUNTIME_ROOT={env_rt}\n", encoding="utf-8")

    # Ordinary --install-cli honors OM_ENV_FILE.
    res_env_file = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=release_dir,
        install_cli=True,
        environ={"OM_ENV_FILE": str(synth_env_file)},
        user_home=iso_home,
    )
    assert res_env_file["include_longbridge"] is True
    assert res_env_file["runtime_root"] == str(env_rt.resolve())
    assert res_env_file["runtime_root_source"] == "env:OM_RUNTIME_ROOT"

    # --no-install-cli ignores OM_ENV_FILE and isolates strictly to <prefix>/runtime.
    res_isolated = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=release_dir,
        install_cli=False,
        environ={"OM_ENV_FILE": str(synth_env_file), "OM_RUNTIME_ROOT": str(env_rt)},
        user_home=iso_home,
    )
    assert res_isolated["include_longbridge"] is False
    assert res_isolated["runtime_root"] == str((prefix / "runtime").resolve())
    assert res_isolated["runtime_root_source"] == "isolated_prefix_runtime"

    # Release-local .env/options-monitor.env is also honored by ordinary --install-cli.
    local_env_rt = tmp_path / "local_env_runtime"
    local_env_rt.mkdir()
    (local_env_rt / "config.yaml").write_text(
        "channels:\n  feishu:\n    enabled: true\n    receive_enabled: true\n",
        encoding="utf-8",
    )
    (release_dir / ".env").mkdir()
    (release_dir / ".env/options-monitor.env").write_text(
        f"OM_RUNTIME_ROOT={local_env_rt}\n",
        encoding="utf-8",
    )
    res_local_env = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=release_dir,
        install_cli=True,
        environ={},
        user_home=iso_home,
    )
    assert res_local_env["include_feishu"] is True
    assert res_local_env["runtime_root"] == str(local_env_rt.resolve())
    (release_dir / ".env/options-monitor.env").unlink()

    # Side <prefix>/runtime with Longbridge must NOT be implicitly picked by ordinary --install-cli when no env/record.
    (prefix / "runtime").mkdir(parents=True)
    (prefix / "runtime/config.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    res_repo_default = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=release_dir,
        install_cli=True,
        environ={},
        user_home=iso_home,
    )
    assert res_repo_default["include_longbridge"] is False
    assert res_repo_default["runtime_root_source"] == "repo_default"
    assert res_repo_default["runtime_root"] == str(release_dir.resolve())

    # Whereas --no-install-cli DOES read <prefix>/runtime.
    res_no_cli_side = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=release_dir,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    assert res_no_cli_side["include_longbridge"] is True


def test_service_cleanup_legacy_om_plugins_paired_orphan_and_guards(tmp_path: Path, monkeypatch) -> None:
    apps = tmp_path / "apps"
    releases = apps / "releases"
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)

    def _mk_release(ver: str) -> Path:
        r = releases / ver
        (r / "src/application/bot").mkdir(parents=True)
        (r / "src/application/bot/runtime.py").write_text("# bot\n", encoding="utf-8")
        (r / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
        return r

    r_old_delete = _mk_release("4.6.120")
    r_old_fail = _mk_release("4.6.121")
    r_keep = _mk_release("4.6.124")
    r_active = _mk_release("4.6.125")
    current = apps / "current"
    current.symlink_to(r_active)

    legacy_root = releases / ".om-plugins"
    legacy_root.mkdir()

    def _write_store(release_path: Path, plugin_id: str, *, add_lock: bool = True) -> Path:
        ident = _legacy_identity(release_path)
        sdir = legacy_root / ident
        pdir = sdir / plugin_id
        (pdir / "site").mkdir(parents=True)
        (pdir / "receipt.json").write_text(
            json.dumps({"schema_version": 1, "plugin_id": plugin_id, "repo_root": str(release_path.resolve())}),
            encoding="utf-8",
        )
        if add_lock:
            (sdir / ".lock").write_bytes(b"")
        return sdir

    store_delete = _write_store(r_old_delete, "pm")
    store_fail = _write_store(r_old_fail, "pm")
    store_keep = _write_store(r_keep, "market-opend")

    # Verified orphan (release 4.6.119 no longer exists) with realistic .lock file.
    gone_release = releases / "4.6.119"
    store_orphan = _write_store(gone_release, "feishu", add_lock=True)

    # Guard 1: .lock-only 24-hex directory -> MUST skip
    lock_only = legacy_root / ("a" * 24)
    lock_only.mkdir()
    (lock_only / ".lock").write_bytes(b"")

    # Guard 2: symlink .lock inside 24-hex directory -> MUST skip
    gone_sym_lock = releases / "4.6.118"
    store_sym_lock = _write_store(gone_sym_lock, "pm", add_lock=False)
    target_lock = tmp_path / "ext_lock"
    target_lock.write_bytes(b"")
    (store_sym_lock / ".lock").symlink_to(target_lock)

    # Guard 3: group-query-bot residue -> MUST skip
    gone_gq = releases / "4.6.117"
    store_gq = _write_store(gone_gq, "group-query-bot", add_lock=False)

    # Guard 4: unknown file in .om-plugins parent -> MUST preserve & NOT rmdir .om-plugins
    parent_unknown = legacy_root / "custom.txt"
    parent_unknown.write_text("keep me\n", encoding="utf-8")

    # Dry-run lists paired + verified orphan and skips guarded entries.
    dry = service_cleanup.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        keep_releases=2,
        confirm=False,
    )
    assert dry["ok"] is True
    planned_paths = {item["path"] for item in dry["delete_legacy_plugin_stores"]}
    assert str(store_delete) in planned_paths
    assert str(store_fail) in planned_paths
    assert str(store_orphan) in planned_paths
    assert str(store_keep) not in planned_paths
    skipped_paths = {item["path"]: item["reason"] for item in dry["skipped_legacy_plugin_stores"]}
    assert skipped_paths[str(lock_only)] == "no_known_plugin_directories"
    assert skipped_paths[str(store_sym_lock)] == "symlink_child:.lock"
    assert skipped_paths[str(store_gq)] == "group_query_manual_review_required"
    assert skipped_paths[str(parent_unknown)] == "symlink_or_non_dir_entry"

    # Inject delete failure for r_old_fail: its paired store MUST NOT be deleted!
    real_delete = service_cleanup._delete_path_result

    def _patched_delete(path: Path, *, kind: str):
        if path.resolve() == r_old_fail.resolve():
            return {"path": str(path), "kind": kind, "ok": False, "error": "injected failure", "freed_bytes": 0}
        return real_delete(path, kind=kind)

    monkeypatch.setattr(service_cleanup, "_delete_path_result", _patched_delete)

    res = service_cleanup.service_cleanup(
        repo_root=current,
        releases_root=releases,
        runtime_root=runtime,
        keep_releases=2,
        confirm=True,
    )
    assert not r_old_delete.exists()
    assert not store_delete.exists()
    assert not store_orphan.exists()
    # Failed release + its paired store remain untouched!
    assert r_old_fail.exists()
    assert store_fail.exists()
    # Kept release + its store remain untouched!
    assert r_keep.exists()
    assert store_keep.exists()
    # Guarded entries and parent_unknown remain untouched!
    assert lock_only.exists()
    assert store_sym_lock.exists()
    assert store_gq.exists()
    assert parent_unknown.exists()
    assert legacy_root.exists()


def _write_schema3_runtime(release_dir: Path, *, omit: tuple[str, ...] = ()) -> None:
    """Write a static schema-3 plugin_runtime.py into `release_dir` (optionally omitting IDs for negative tests)."""
    (release_dir / "src/application").mkdir(parents=True, exist_ok=True)
    plugins = {k: v for k, v in plugin_runtime.PLUGIN_CATALOG["plugins"].items() if k not in set(omit)}
    catalog = {"schema_version": 3, "plugins": plugins}
    (release_dir / "src/application/plugin_runtime.py").write_text(
        f"PLUGIN_CATALOG = {catalog!r}\nPLUGINS = PLUGIN_CATALOG['plugins']\n",
        encoding="utf-8",
    )


def test_upgrade_target_legacy_cleanup_protects_previous_dir(tmp_path: Path) -> None:
    releases = tmp_path / "releases"
    prev = releases / "4.6.124"
    target = releases / "4.6.125"
    prev.mkdir(parents=True)
    target.mkdir(parents=True)
    (target / "VERSION").write_text("4.6.125\n", encoding="utf-8")
    _write_schema3_runtime(target)
    legacy_root = releases / ".om-plugins"
    prev_store = legacy_root / _legacy_identity(prev)
    target_store = legacy_root / _legacy_identity(target)
    (prev_store / "market-opend").mkdir(parents=True)
    (target_store / "market-opend").mkdir(parents=True)
    (prev / ".om-source-plugins" / "pm").mkdir(parents=True)
    (target / ".om-source-plugins" / "pm").mkdir(parents=True)

    ops: list[dict] = []
    cleaned = service_upgrade._cleanup_target_legacy_plugin_stores(
        target_dir=target,
        releases_root=releases,
        previous_dir=prev,
        expected_version="4.6.125",
        operations=ops,
    )
    assert len(cleaned) == 2
    assert not target_store.exists()
    assert not (target / ".om-source-plugins").exists()
    # previous_dir stores MUST remain completely intact for compensation and rollback!
    assert prev_store.exists()
    assert (prev / ".om-source-plugins" / "pm").exists()


@pytest.mark.parametrize("victim_kind", ["previous", "retained", "outside"])
def test_r1_01_symlinked_upgrade_target_refused_before_cleanup_or_venv_mutation(
    tmp_path: Path, victim_kind: str
) -> None:
    """Finding 01: symlinked releases/<target> pointing to previous/retained/outside MUST fail before any cleanup."""
    releases = tmp_path / "releases"
    prev = releases / "4.6.124"
    retained = releases / "4.6.123"
    outside = tmp_path / "outside-victim"
    for d, ver in ((prev, "4.6.124"), (retained, "4.6.123"), (outside, "4.6.125")):
        d.mkdir(parents=True)
        (d / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
        _write_schema3_runtime(d)
        (d / ".om-source-plugins" / "market-opend").mkdir(parents=True)
        (d / ".om-source-plugins" / "market-opend" / "receipt.json").write_text('{"ok": true}\n', encoding="utf-8")
        store = d.parent / ".om-plugins" / _legacy_identity(d) / "market-opend"
        store.mkdir(parents=True)
        (store / "receipt.json").write_text('{"ok": true}\n', encoding="utf-8")

    victim = {"previous": prev, "retained": retained, "outside": outside}[victim_kind]
    target = releases / "4.6.125"
    target.symlink_to(victim, target_is_directory=True)
    current = tmp_path / "current"
    current.symlink_to(prev, target_is_directory=True)

    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
        service_upgrade._validate_upgrade_target_dir(
            target_dir=target,
            releases_root=releases,
            expected_version="4.6.125",
            previous_dir=prev,
            require_exists=True,
        )
    assert exc_info.value.status == "invalid_target_release"

    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info2:
        service_upgrade._cleanup_target_legacy_plugin_stores(
            target_dir=target,
            releases_root=releases,
            previous_dir=prev,
            expected_version="4.6.125",
            operations=[],
        )
    assert exc_info2.value.status == "invalid_target_release"

    # Victim's .om-plugins, .om-source-plugins, and current symlink MUST remain untouched.
    assert (victim / ".om-source-plugins" / "market-opend" / "receipt.json").is_file()
    assert (victim.parent / ".om-plugins" / _legacy_identity(victim) / "market-opend" / "receipt.json").is_file()
    assert current.resolve() == prev.resolve()


def test_r1_01_wrong_version_target_dir_refused_before_cleanup(tmp_path: Path) -> None:
    """Finding 01: non-symlink target directory with mismatched VERSION fails before cleanup."""
    releases = tmp_path / "releases"
    prev = releases / "4.6.124"
    target = releases / "4.6.125"
    prev.mkdir(parents=True)
    target.mkdir(parents=True)
    (target / "VERSION").write_text("4.6.124\n", encoding="utf-8")
    _write_schema3_runtime(target)
    store = releases / ".om-plugins" / _legacy_identity(target) / "market-opend"
    store.mkdir(parents=True)

    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
        service_upgrade._cleanup_target_legacy_plugin_stores(
            target_dir=target,
            releases_root=releases,
            previous_dir=prev,
            expected_version="4.6.125",
            operations=[],
        )
    assert exc_info.value.status == "invalid_target_release"
    assert store.exists()


@pytest.mark.parametrize("bad_case", ["pre_v3_v2", "schema_4_with_close_advice", "corrupt_syntax", "schema3_missing_pm"])
def test_r1_02_strict_generation_gate_rejects_non_v3_unknown_corrupt_and_incomplete_before_cleanup(
    tmp_path: Path, bad_case: str
) -> None:
    """Finding 02: non-v3, unknown schema, corrupt syntax, or incomplete 6/7 schema-3 targets fail before cleanup."""
    releases = tmp_path / "releases"
    prev = releases / "4.6.124"
    target = releases / "4.6.125"
    prev.mkdir(parents=True)
    target.mkdir(parents=True)
    (target / "VERSION").write_text("4.6.125\n", encoding="utf-8")
    (target / "src/application").mkdir(parents=True)
    if bad_case == "pre_v3_v2":
        (target / "src/application/plugin_runtime.py").write_text(
            "PLUGIN_CATALOG = {'schema_version': 2, 'plugins': {"
            "'position-advice': {'delivery': 'builtin', 'distribution': 'options-monitor', 'module': 'domain.domain.position_advice'},"
            "'market-opend': {'delivery': 'external', 'kind': 'market', 'distribution': 'om-market-opend-plugin', 'module': 'om_market_opend'}"
            "}}\n",
            encoding="utf-8",
        )
    elif bad_case == "schema_4_with_close_advice":
        (target / "src/application/plugin_runtime.py").write_text(
            "PLUGIN_CATALOG = {'schema_version': 4, 'plugins': {}}\n",
            encoding="utf-8",
        )
        (target / "domain/domain").mkdir(parents=True)
        (target / "domain/domain/close_advice.py").write_text("# decoy\n", encoding="utf-8")
    elif bad_case == "corrupt_syntax":
        (target / "src/application/plugin_runtime.py").write_text("PLUGIN_CATALOG = {\n", encoding="utf-8")
    else:
        _write_schema3_runtime(target, omit=("pm",))

    store = releases / ".om-plugins" / _legacy_identity(target) / "market-opend"
    store.mkdir(parents=True)
    (target / ".om-source-plugins" / "pm").mkdir(parents=True)

    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
        service_upgrade._cleanup_target_legacy_plugin_stores(
            target_dir=target,
            releases_root=releases,
            previous_dir=prev,
            expected_version="4.6.125",
            operations=[],
        )
    assert exc_info.value.status == "unsupported_target_release"
    # Pre-existing stores MUST NOT have been deleted!
    assert store.exists()
    assert (target / ".om-source-plugins" / "pm").exists()

    if bad_case in {"schema_4_with_close_advice", "corrupt_syntax", "schema3_missing_pm"}:
        with pytest.raises(service_upgrade.ServiceTransitionError) as kind_exc:
            service_upgrade._position_advice_release_kind(target)
        assert kind_exc.value.status == "position_advice_migration_blocked"


def test_r1_03_optional_sdk_selection_aligns_with_profile_markets_config_sources_and_previous_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 03: SDK selection honors profile.markets, per-market config_sources override, and previous_dir relative paths."""
    # Case 1: Shared YAML has us=futu and hk=longbridge, but profile only deploys markets=['us'] -> include_longbridge=False.
    rt1 = tmp_path / "rt1"
    rt1.mkdir()
    shared_yaml = rt1 / "config.yaml"
    shared_yaml.write_text(
        textwrap.dedent(
            """\
            accounts:
              futu_acct:
                type: futu
              lb_acct:
                type: longbridge
            markets:
              us:
                accounts: [futu_acct]
              hk:
                accounts: [lb_acct]
            """
        ),
        encoding="utf-8",
    )
    us_json = rt1 / "config.us.json"
    us_json.write_text(json.dumps({"accounts": ["futu_acct"]}), encoding="utf-8")
    profile1 = {
        "markets": ["us"],
        "config_paths": {"us": str(us_json)},
        "config_authoring": {"source": "yaml", "config_yaml": str(shared_yaml), "markets": ["us", "hk"]},
    }
    sel1 = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt1, previous_dir=tmp_path / "prev1", profile=profile1
    )
    assert sel1["include_longbridge"] is False
    assert sel1["include_feishu"] is False

    # Case 2: config_authoring.config_yaml has no longbridge, but config_sources.us overrides with other.yaml enabling longbridge.
    other_yaml = rt1 / "other.yaml"
    other_yaml.write_text(
        textwrap.dedent(
            """\
            accounts:
              lb_us:
                type: longbridge
            markets:
              us:
                accounts: [lb_us]
            """
        ),
        encoding="utf-8",
    )
    profile2 = {
        **profile1,
        "config_sources": {"us": {"source": "yaml", "config_yaml": str(other_yaml)}},
    }
    sel2 = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt1, previous_dir=tmp_path / "prev1", profile=profile2
    )
    assert sel2["include_longbridge"] is True
    assert str(other_yaml.resolve()) in sel2["sources"]

    # Case 3: No-profile relative snapshot YAML resolves against previous_dir, NOT decoy file in ambient cwd.
    prev_rel = tmp_path / "releases/4.6.124"
    (prev_rel / "cfg").mkdir(parents=True)
    real_rel_yaml = prev_rel / "cfg/mine.yaml"
    real_rel_yaml.write_text(
        "accounts:\n  lb1:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb1]\n",
        encoding="utf-8",
    )
    decoy_cwd = tmp_path / "decoy-cwd"
    (decoy_cwd / "cfg").mkdir(parents=True)
    (decoy_cwd / "cfg/mine.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    rt3 = tmp_path / "rt3"
    rt3.mkdir()
    (rt3 / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["lb1"],
                "_resolved": {"source_format": "yaml", "config_yaml_path": "cfg/mine.yaml", "market": "US"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(decoy_cwd)
    sel3 = resolve_optional_sdk_selection(runtime_root=rt3, previous_dir=prev_rel)
    assert sel3["include_longbridge"] is True
    assert str(real_rel_yaml.resolve()) in sel3["sources"]


def test_r1_04_rollback_allows_preinstalled_unused_sdk_while_upgrade_enforces_lean_and_rejects_retired(
    tmp_path: Path,
) -> None:
    """Finding 04: rollback allows pre-installed lark-oapi when Feishu WS is disabled; upgrade rejects it; both reject retired dists."""
    # Current worktree .venv has lark-oapi 1.6.5 installed; point a synthetic target at current REPO_ROOT with our .venv.
    target = tmp_path / "v3-target"
    for rel in ("src", "domain", "requirements", "constraints"):
        shutil.copytree(
            REPO_ROOT / rel,
            target / rel,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    (target / "VERSION").write_text("4.6.125\n", encoding="utf-8")
    (target / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)

    # New upgrade build (allow_extra_optional_sdks=False) MUST fail closed when lark-oapi is unexpectedly installed.
    with pytest.raises(RuntimeError, match="lark-oapi unexpectedly installed"):
        service_upgrade._validate_builtin_and_sdk_runtime(
            target_dir=target,
            include_feishu=False,
            include_longbridge=False,
            run_cmd=subprocess.run,
            operations=[],
            allow_extra_optional_sdks=False,
        )

    # Rollback to an existing v3 release (allow_extra_optional_sdks=True) MUST allow pre-installed lark-oapi when disabled!
    ops: list[dict] = []
    service_upgrade._validate_builtin_and_sdk_runtime(
        target_dir=target,
        include_feishu=False,
        include_longbridge=False,
        run_cmd=subprocess.run,
        operations=ops,
        allow_extra_optional_sdks=True,
    )

    # Rollback MUST STILL reject when Longbridge is required (enabled) but missing!
    with pytest.raises(RuntimeError, match="Longbridge SDK missing"):
        service_upgrade._validate_builtin_and_sdk_runtime(
            target_dir=target,
            include_feishu=False,
            include_longbridge=True,
            run_cmd=subprocess.run,
            operations=[],
            allow_extra_optional_sdks=True,
        )


def test_r1_07_longbridge_gateway_validates_pinned_sdk_version_before_trade_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 07: LongbridgeGateway lazy load checks pinned SDK version before constructing TradeContext."""
    import importlib.metadata as importlib_metadata
    import types
    from src.adapters.longbridge import LongbridgeGateway

    constructed = {"config": False, "trade_ctx": False}

    class FakeConfig:
        @staticmethod
        def from_apikey(**_kw):
            constructed["config"] = True
            return object()

    class FakeTradeContext:
        def __init__(self, _cfg):
            constructed["trade_ctx"] = True

    fake_lb = types.ModuleType("longbridge")
    fake_openapi = types.ModuleType("longbridge.openapi")
    fake_openapi.Config = FakeConfig  # type: ignore[attr-defined]
    fake_openapi.TradeContext = FakeTradeContext  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "longbridge", fake_lb)
    monkeypatch.setitem(sys.modules, "longbridge.openapi", fake_openapi)

    orig_version = importlib_metadata.version
    monkeypatch.setattr(
        importlib_metadata,
        "version",
        lambda name: "4.9.0" if name == "longbridge" else orig_version(name),
    )

    settings = {
        "region": "ap",
        "trd_env": "REAL",
        "account_id": "LB-DEMO",
        "credentials_env_prefix": "OM_LB_TEST",
    }
    env = {
        "OM_LB_TEST_APP_KEY": "k",
        "OM_LB_TEST_APP_SECRET": "s",
        "OM_LB_TEST_ACCESS_TOKEN": "t",
    }

    with pytest.raises(RuntimeError, match="requirements/longbridge.txt"):
        LongbridgeGateway(settings, environ=env)
    assert constructed == {"config": False, "trade_ctx": False}

    # Injected context_factory / client offline paths MUST remain unaffected even without pinned SDK.
    seen = {}
    gw = LongbridgeGateway(
        settings,
        environ=env,
        context_factory=lambda **kw: seen.update(kw) or object(),
    )
    assert seen["app_key"] == "k"
    gw.close()


def test_v1_to_v3_probe_detects_corrupt_managed_and_source_without_bytecode(tmp_path: Path) -> None:
    # Simulate both v4.6.9 shape (no read_source_plugin) and v4.6.122 shape (both APIs).
    for label, has_source_api in (("v4.6.9", False), ("v4.6.122", True)):
        prev = tmp_path / f"prev_{label}"
        (prev / "src/application").mkdir(parents=True)
        (prev / "src/__init__.py").write_text("", encoding="utf-8")
        (prev / "src/application/__init__.py").write_text("", encoding="utf-8")
        venv_bin = prev / ".venv/bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").symlink_to(sys.executable)

        runtime_code = [
            "def read_managed_plugin(root, plugin_id):",
            "    raise ValueError('corrupt managed receipt')",
        ]
        if has_source_api:
            runtime_code.extend([
                "def read_source_plugin(root, plugin_id):",
                "    return None",
            ])
        (prev / "src/application/plugin_runtime.py").write_text("\n".join(runtime_code) + "\n", encoding="utf-8")

        with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
            service_upgrade._probe_previous_position_advice_availability(
                previous_dir=prev,
                run_cmd=subprocess.run,
                operations=[],
                record_operations=False,
            )
        assert exc_info.value.status == "position_advice_migration_blocked"
        assert "invalid managed plugin" in str(exc_info.value)
        # Zero __pycache__ bytecode written into previous_dir!
        assert not list(prev.rglob("__pycache__"))

    # Also test corrupt source receipt in v4.6.122 shape.
    prev_src = tmp_path / "prev_corrupt_source"
    (prev_src / "src/application").mkdir(parents=True)
    (prev_src / "src/__init__.py").write_text("", encoding="utf-8")
    (prev_src / "src/application/__init__.py").write_text("", encoding="utf-8")
    (prev_src / ".venv/bin").mkdir(parents=True)
    (prev_src / ".venv/bin/python").symlink_to(sys.executable)
    (prev_src / "src/application/plugin_runtime.py").write_text(
        "def read_managed_plugin(root, plugin_id): return None\n"
        "def read_source_plugin(root, plugin_id): raise ValueError('corrupt source receipt')\n",
        encoding="utf-8",
    )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
        service_upgrade._probe_previous_position_advice_availability(
            previous_dir=prev_src,
            run_cmd=subprocess.run,
            operations=[],
            record_operations=False,
        )
    assert exc_info.value.status == "position_advice_migration_blocked"
    assert "invalid source plugin" in str(exc_info.value)
    assert not list(prev_src.rglob("__pycache__"))


def test_historical_rollback_b3_preview_no_import_and_confirm_zero_bytecode(tmp_path: Path) -> None:
    target = tmp_path / "releases/4.6.124"
    (target / "src/application").mkdir(parents=True)
    (target / "src/__init__.py").write_text("", encoding="utf-8")
    (target / "src/application/__init__.py").write_text("", encoding="utf-8")
    (target / "VERSION").write_text("4.6.124\n", encoding="utf-8")
    (target / ".venv/bin").mkdir(parents=True)
    (target / ".venv/bin/python").symlink_to(sys.executable)

    import_marker = tmp_path / "imported_marker.txt"
    (target / "src/application/plugin_runtime.py").write_text(
        textwrap.dedent(
            f"""\
            PLUGINS = {{
                "market-opend": {{
                    "distribution": "om-market-opend-plugin",
                    "module": "om_market_opend",
                    "kind": "market",
                    "delivery": "external",
                }},
            }}
            def read_managed_plugin(root, plugin_id):
                return None
            def read_source_plugin(root, plugin_id):
                return {{"plugin_id": plugin_id, "version": "0.1.0"}}
            def plugin_installed(plugin_id):
                return True
            def validate_plugin_import(plugin_id):
                from pathlib import Path
                Path({str(import_marker)!r}).write_text("imported", encoding="utf-8")
            """
        ),
        encoding="utf-8",
    )

    # Preview MUST NOT import plugins or write bytecode.
    service_upgrade._validate_historical_rollback_target(
        target_dir=target, confirm=False, run_cmd=subprocess.run, operations=[],
    )
    assert not import_marker.exists()
    assert not list(target.rglob("__pycache__"))

    # Confirm DOES run validate_plugin_import and still writes zero bytecode.
    ops: list[dict] = []
    service_upgrade._validate_historical_rollback_target(
        target_dir=target, confirm=True, run_cmd=subprocess.run, operations=ops,
    )
    assert import_marker.read_text(encoding="utf-8") == "imported"
    assert not list(target.rglob("__pycache__"))

    # Corrupted historical target fails closed before switch.
    (target / "src/application/plugin_runtime.py").write_text(
        textwrap.dedent(
            """\
            PLUGINS = {
                "market-opend": {
                    "distribution": "om-market-opend-plugin",
                    "module": "om_market_opend",
                    "kind": "market",
                    "delivery": "external",
                },
            }
            def read_managed_plugin(root, plugin_id):
                raise ValueError("corrupted receipt")
            """
        ),
        encoding="utf-8",
    )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_info:
        service_upgrade._validate_historical_rollback_target(
            target_dir=target, confirm=False, run_cmd=subprocess.run, operations=[],
        )
    assert exc_info.value.status == "managed_plugin_invalid"


def test_dependency_hash_uses_v3_salt_and_isolates_optional_sdks(tmp_path: Path) -> None:
    target = tmp_path / "rel"
    (target / "requirements").mkdir(parents=True)
    (target / "constraints").mkdir(parents=True)
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "requirements/runtime.txt").write_text("pandas\n", encoding="utf-8")
    (target / "requirements/server.txt").write_text("-r runtime.txt\n", encoding="utf-8")
    (target / "requirements/feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (target / "constraints.txt").write_text("pandas==3.0.2\n", encoding="utf-8")
    (target / "constraints/server.txt").write_text("lark-oapi==1.6.5\n", encoding="utf-8")

    h_base = service_upgrade._dependency_hash(target, include_server=True)
    h_feishu = service_upgrade._dependency_hash(target, include_server=True, include_feishu=True)
    h_lb = service_upgrade._dependency_hash(target, include_server=True, include_longbridge=True)
    h_both = service_upgrade._dependency_hash(
        target, include_server=True, include_feishu=True, include_longbridge=True,
    )
    assert len({h_base, h_feishu, h_lb, h_both}) == 4
    assert len(RETIRED_EXTERNAL_DISTRIBUTIONS) == 7


@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize(
    "bad_kind",
    [
        "unknown_no_catalog",
        "empty_v2_catalog",
        "v2_missing_market_provider",
        "corrupt_syntax_catalog",
        "modern_v3_missing_catalog_with_shared_close_advice",
        "modern_v2_missing_catalog_with_close_advice_shim_only",
    ],
)
def test_r2_02_rollback_refuses_unknown_corrupt_empty_v2_missing_market_and_modern_missing_catalog(
    tmp_path: Path, confirm: bool, bad_kind: str
) -> None:
    """Code R2 Finding 02: rollback preview & confirm MUST refuse before switching current symlink."""
    releases = tmp_path / "releases"
    curr_rel = releases / "4.6.125"
    bad_target = releases / "4.6.124"
    for rel, ver in ((curr_rel, "4.6.125"), (bad_target, "4.6.124")):
        (rel / "src/application/bot").mkdir(parents=True)
        (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
        (rel / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
    _write_schema3_runtime(curr_rel)
    (bad_target / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)

    if bad_kind == "unknown_no_catalog":
        pass
    elif bad_kind == "empty_v2_catalog":
        (bad_target / "src/application/plugin_runtime.py").write_text(
            "PLUGIN_CATALOG = {'schema_version': 2, 'plugins': {}}\nPLUGINS = PLUGIN_CATALOG['plugins']\n",
            encoding="utf-8",
        )
    elif bad_kind == "v2_missing_market_provider":
        (bad_target / "src/application/plugin_runtime.py").write_text(
            "PLUGIN_CATALOG = {'schema_version': 2, 'plugins': {"
            "'position-advice': {'delivery': 'builtin', 'distribution': 'options-monitor', 'module': 'domain.domain.position_advice'}"
            "}}\nPLUGINS = PLUGIN_CATALOG['plugins']\n",
            encoding="utf-8",
        )
    elif bad_kind == "corrupt_syntax_catalog":
        (bad_target / "src/application/plugin_runtime.py").write_text("PLUGIN_CATALOG = {\n", encoding="utf-8")
    elif bad_kind == "modern_v3_missing_catalog_with_shared_close_advice":
        (bad_target / "domain/domain").mkdir(parents=True)
        (bad_target / "domain/domain/close_advice.py").write_text(
            (REPO_ROOT / "domain/domain/close_advice.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (bad_target / "src/application/plugins").mkdir(parents=True)
    elif bad_kind == "modern_v2_missing_catalog_with_close_advice_shim_only":
        # Even if src/application/plugins and position_advice dir are also absent, modern close_advice.py shim is rejected.
        (bad_target / "domain/domain").mkdir(parents=True)
        (bad_target / "domain/domain/close_advice.py").write_text(
            (REPO_ROOT / "domain/domain/close_advice.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    current = tmp_path / "current"
    current.symlink_to(curr_rel, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    out = service_upgrade.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="4.6.124",
        confirm=confirm,
        restart_services=False,
        run_cmd=subprocess.run,
    )
    assert out["ok"] is False, out
    assert out["status"] == "unsupported_target_release", out
    assert out["changed"] is False
    assert current.resolve() == curr_rel.resolve()


@pytest.mark.parametrize("confirm", [False, True])
def test_r2_02_rollback_preserves_evidenced_healthy_v2_and_legacy_builtin_releases(
    tmp_path: Path, confirm: bool
) -> None:
    """Code R2 Finding 02 positive controls: evidenced healthy v2 (with market provider) and pre-plugin v4.6.0 rollback succeed."""
    # Control 1: Genuine pre-plugin legacy_builtin (no plugin_runtime.py, no modern markers, standalone close_advice.py)
    releases_leg = tmp_path / "rel_leg"
    curr_leg = releases_leg / "4.6.125"
    old_leg = releases_leg / "4.6.0"
    for rel, ver in ((curr_leg, "4.6.125"), (old_leg, "4.6.0")):
        (rel / "src/application/bot").mkdir(parents=True)
        (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
        (rel / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
    _write_schema3_runtime(curr_leg)
    (old_leg / "domain/domain").mkdir(parents=True)
    (old_leg / "domain/domain/close_advice.py").write_text(
        "def evaluate_close_advice(inp):\n    return {'recommendation': 'hold'}\n",
        encoding="utf-8",
    )
    current_leg = tmp_path / "current_leg"
    current_leg.symlink_to(curr_leg, target_is_directory=True)
    rt_leg = tmp_path / "rt_leg"
    rt_leg.mkdir()

    res_leg = service_upgrade.service_rollback(
        repo_root=current_leg,
        runtime_root=rt_leg,
        releases_root=releases_leg,
        to_version="4.6.0",
        confirm=confirm,
        restart_services=False,
        run_cmd=subprocess.run,
    )
    assert res_leg["ok"] is True, res_leg
    assert res_leg["status"] == ("rolled_back" if confirm else "dry_run")
    assert current_leg.resolve() == (old_leg.resolve() if confirm else curr_leg.resolve())

    # Control 2: Healthy schema-2 (v2_mixed) release with built-in position-advice and valid managed market-opend
    releases_v2 = tmp_path / "rel_v2"
    curr_v2 = releases_v2 / "4.6.125"
    old_v2 = releases_v2 / "4.6.124"
    for rel, ver in ((curr_v2, "4.6.125"), (old_v2, "4.6.124")):
        (rel / "src/application/bot").mkdir(parents=True)
        (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
        (rel / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
    _write_schema3_runtime(curr_v2)
    (old_v2 / "src/__init__.py").write_text("", encoding="utf-8")
    (old_v2 / "src/application/__init__.py").write_text("", encoding="utf-8")
    site_mod = releases_v2 / ".om-plugins" / _legacy_identity(old_v2) / "market-opend/site/om_market_opend"
    site_mod.mkdir(parents=True)
    (site_mod / "__init__.py").write_text("PROVIDER = 'opend'\n", encoding="utf-8")
    (old_v2 / "src/application/plugin_runtime.py").write_text(
        textwrap.dedent(
            f"""\
            from pathlib import Path
            import sys
            PLUGIN_CATALOG_SCHEMA_VERSION = 2
            PLUGIN_CATALOG = {{
                "schema_version": 2,
                "plugins": {{
                    "position-advice": {{
                        "distribution": "options-monitor",
                        "module": "domain.domain.position_advice",
                        "delivery": "builtin",
                        "kind": "strategy",
                    }},
                    "market-opend": {{
                        "distribution": "om-market-opend-plugin",
                        "module": "om_market_opend",
                        "delivery": "external",
                        "kind": "market",
                    }},
                }},
            }}
            PLUGINS = PLUGIN_CATALOG["plugins"]
            def plugin_store(root):
                return Path({str(releases_v2 / '.om-plugins' / _legacy_identity(old_v2))!r})
            def read_managed_plugin(root, plugin_id):
                if plugin_id == "market-opend":
                    site = str(plugin_store(root) / "market-opend/site")
                    if site not in sys.path:
                        sys.path.insert(0, site)
                    return {{"plugin": "market-opend", "version": "4.6.124"}}
                return None
            def read_source_plugin(root, plugin_id):
                return None
            def validate_plugin_import(plugin_id):
                assert plugin_id == "market-opend"
            """
        ),
        encoding="utf-8",
    )
    (old_v2 / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)
    current_v2 = tmp_path / "current_v2"
    current_v2.symlink_to(curr_v2, target_is_directory=True)
    rt_v2 = tmp_path / "rt_v2"
    rt_v2.mkdir()

    res_v2 = service_upgrade.service_rollback(
        repo_root=current_v2,
        runtime_root=rt_v2,
        releases_root=releases_v2,
        to_version="4.6.124",
        confirm=confirm,
        restart_services=False,
        run_cmd=subprocess.run,
    )
    assert res_v2["ok"] is True, res_v2
    assert res_v2["status"] == ("rolled_back" if confirm else "dry_run")
    assert current_v2.resolve() == (old_v2.resolve() if confirm else curr_v2.resolve())


def test_r2_03_no_profile_mixed_yaml_and_standalone_json_markets_sdk_cache_and_install_args(
    tmp_path: Path,
) -> None:
    """Code R2 Finding 03: no-profile per-market YAML + standalone JSON union, stale same-market override, cache hash & pip/uv args."""
    prev = tmp_path / "releases/4.6.124"
    prev.mkdir(parents=True)

    # Case 1 (exact counterexample): us backed by prev/mine.yaml (us=futu only), hk is standalone JSON (hk=longbridge)
    (prev / "mine_futu.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    rt_mixed = tmp_path / "rt_mixed"
    rt_mixed.mkdir()
    (rt_mixed / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "config_yaml_path": "mine_futu.yaml", "market": "US"},
            }
        ),
        encoding="utf-8",
    )
    (rt_mixed / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-HK",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    sel_upgrade_mixed = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_mixed, previous_dir=prev, profile=None
    )
    sel_direct_mixed = resolve_optional_sdk_selection(runtime_root=rt_mixed, previous_dir=prev)
    for sel in (sel_upgrade_mixed, sel_direct_mixed):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str((prev / "mine_futu.yaml").resolve()) in sel["sources"]
        assert str((rt_mixed / "config.hk.json").resolve()) in sel["sources"]

    # Case 2 (reverse mixed): us backed by prev/mine_lb.yaml (us=longbridge), hk is standalone JSON (hk=futu)
    (prev / "mine_lb.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    rt_rev = tmp_path / "rt_rev"
    rt_rev.mkdir()
    (rt_rev / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "config_yaml_path": "mine_lb.yaml", "market": "US"},
            }
        ),
        encoding="utf-8",
    )
    (rt_rev / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["f2"],
                "account_settings": {"f2": {"type": "futu"}},
            }
        ),
        encoding="utf-8",
    )
    assert service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_rev, previous_dir=prev)["include_longbridge"] is True
    assert resolve_optional_sdk_selection(runtime_root=rt_rev, previous_dir=prev)["include_longbridge"] is True

    # Case 3 (transitional stale Longbridge JSON + YAML switched to Futu): no YAML shadows JSON -> conservative True
    rt_stale = tmp_path / "rt_stale"
    rt_stale.mkdir()
    (rt_stale / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-US",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
                "_resolved": {"source_format": "yaml", "config_yaml_path": "mine_futu.yaml", "market": "US"},
            }
        ),
        encoding="utf-8",
    )
    (rt_stale / "config.hk.json").write_text(
        json.dumps({"market": "HK", "accounts": ["f2"], "account_settings": {"f2": {"type": "futu"}}}),
        encoding="utf-8",
    )
    assert service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_stale, previous_dir=prev)["include_longbridge"] is True
    assert resolve_optional_sdk_selection(runtime_root=rt_stale, previous_dir=prev)["include_longbridge"] is True

    # Case 4 (single market): us backed by mine_futu.yaml, no hk
    rt_single = tmp_path / "rt_single"
    rt_single.mkdir()
    (rt_single / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "config_yaml_path": "mine_futu.yaml", "market": "US"},
            }
        ),
        encoding="utf-8",
    )
    sel_single = service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_single, previous_dir=prev)
    assert sel_single["include_longbridge"] is False

    # Case 5: Cache hash and uv/pip installer arguments reflect mixed vs single/stale selection
    target = tmp_path / "rel_target"
    (target / "requirements").mkdir(parents=True)
    (target / "constraints").mkdir(parents=True)
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "requirements/runtime.txt").write_text("pandas\n", encoding="utf-8")
    (target / "requirements/server.txt").write_text("-r runtime.txt\n", encoding="utf-8")
    (target / "requirements/feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (target / "constraints.txt").write_text("pandas==3.0.2\n", encoding="utf-8")
    (target / "constraints/server.txt").write_text("lark-oapi==1.6.5\n", encoding="utf-8")

    h_mixed = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=sel_upgrade_mixed["include_longbridge"]
    )
    h_single = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=sel_single["include_longbridge"]
    )
    assert h_mixed != h_single

    uv_mixed = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_longbridge=sel_upgrade_mixed["include_longbridge"],
    )
    uv_single = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_longbridge=sel_single["include_longbridge"],
    )
    assert any("requirements/longbridge.txt" in cmd for cmd, _ in uv_mixed)
    assert not any("requirements/longbridge.txt" in cmd for cmd, _ in uv_single)

    pip_captured: dict[str, list[list[str]]] = {}
    for label, flag in (("mixed", sel_upgrade_mixed["include_longbridge"]), ("single", sel_single["include_longbridge"])):
        venv_dir = tmp_path / f"pip_venv_{label}"
        venv_py = venv_dir / "bin/python"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
        venv_py.chmod(0o755)
        recorded: list[list[str]] = []

        def _fake_pip(cmd, **_kwargs):
            recorded.append(list(cmd))
            if "--wheel-dir" in cmd:
                wdir = Path(cmd[cmd.index("--wheel-dir") + 1])
                (wdir / "dummy-0.1.0-py3-none-any.whl").write_bytes(b"whl")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        service_upgrade._run_pip_runtime_prepare(
            target_dir=target,
            venv_dir=venv_dir,
            venv_python=venv_py,
            include_server=True,
            run_cmd=_fake_pip,
            operations=[],
            commands=[],
            env={},
            bootstrap_python=sys.executable,
            include_longbridge=flag,
        )
        pip_captured[label] = recorded

    assert any("requirements/longbridge.txt" in cmd for cmd in pip_captured["mixed"])
    assert not any("requirements/longbridge.txt" in cmd for cmd in pip_captured["single"])


@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize(
    "corrupt_kind,content",
    [
        ("empty", ""),
        ("comments_only", "# legacy builtin\n"),
        ("syntax_broken", "def evaluate_close_advice(:\n    return {}\n"),
        ("missing_def", "HELPER = 1\ndef other_helper():\n    return {}\n"),
        ("non_func_assign", "evaluate_close_advice = None\n"),
        ("nested_def_only", "if False:\n    def evaluate_close_advice(inp):\n        return {}\n"),
    ],
)
def test_r4_02_rollback_refuses_empty_syntax_broken_and_missing_def_legacy_close_advice(
    tmp_path: Path, confirm: bool, corrupt_kind: str, content: str
) -> None:
    """Code R3 Finding 02: missing plugin_runtime.py requires static ast.parse + top-level evaluate_close_advice def."""
    releases = tmp_path / "releases"
    curr_rel = releases / "4.6.125"
    bad_leg = releases / "4.6.7"
    for rel, ver in ((curr_rel, "4.6.125"), (bad_leg, "4.6.7")):
        (rel / "src/application/bot").mkdir(parents=True)
        (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
        (rel / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
    _write_schema3_runtime(curr_rel)
    (bad_leg / "domain/domain").mkdir(parents=True)
    (bad_leg / "domain/domain/close_advice.py").write_text(content, encoding="utf-8")

    with pytest.raises((ValueError, SyntaxError)):
        plugin_runtime.classify_release_generation(bad_leg)

    current = tmp_path / "current"
    current.symlink_to(curr_rel, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    out = service_upgrade.service_rollback(
        repo_root=current,
        runtime_root=runtime,
        releases_root=releases,
        to_version="4.6.7",
        confirm=confirm,
        restart_services=False,
        run_cmd=subprocess.run,
    )
    assert out["ok"] is False, (corrupt_kind, out)
    assert out["status"] == "unsupported_target_release", (corrupt_kind, out)
    assert out["changed"] is False
    assert current.resolve() == curr_rel.resolve()


@pytest.mark.parametrize("confirm", [False, True])
def test_r4_02_rollback_accepts_authentic_v460_to_v467_legacy_original_and_healthy_v1(
    tmp_path: Path, confirm: bool
) -> None:
    """Code R3 Finding 02 positive controls: authentic v4.6.0-v4.6.7 close_advice.py and healthy v1_external pass."""
    git_tags = [
        tag
        for tag in ("v4.6.0", "v4.6.7")
        if subprocess.run(
            ["git", "rev-parse", "--verify", f"{tag}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        ).returncode
        == 0
    ]
    assert "v4.6.0" in git_tags
    for tag in git_tags:
        original_src = subprocess.check_output(
            ["git", "show", f"{tag}:domain/domain/close_advice.py"],
            cwd=REPO_ROOT,
            text=True,
        )
        ver = tag.lstrip("v")
        releases = tmp_path / f"rel_{ver}"
        curr_rel = releases / "4.6.125"
        old_leg = releases / ver
        for rel, v in ((curr_rel, "4.6.125"), (old_leg, ver)):
            (rel / "src/application/bot").mkdir(parents=True)
            (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
            (rel / "VERSION").write_text(f"{v}\n", encoding="utf-8")
        _write_schema3_runtime(curr_rel)
        (old_leg / "domain/domain").mkdir(parents=True)
        (old_leg / "domain/domain/close_advice.py").write_text(original_src, encoding="utf-8")
        assert plugin_runtime.classify_release_generation(old_leg) == ("legacy_builtin", None, {})

        current = tmp_path / f"current_{ver}"
        current.symlink_to(curr_rel, target_is_directory=True)
        runtime = tmp_path / f"runtime_{ver}"
        runtime.mkdir()
        res = service_upgrade.service_rollback(
            repo_root=current,
            runtime_root=runtime,
            releases_root=releases,
            to_version=ver,
            confirm=confirm,
            restart_services=False,
            run_cmd=subprocess.run,
        )
        assert res["ok"] is True, (tag, res)
        assert res["status"] == ("rolled_back" if confirm else "dry_run")
        assert current.resolve() == (old_leg.resolve() if confirm else curr_rel.resolve())

    # Healthy v1_external positive control (legacy PLUGINS catalog + valid managed market-opend)
    releases_v1 = tmp_path / "rel_v1"
    curr_v1 = releases_v1 / "4.6.125"
    old_v1 = releases_v1 / "4.6.120"
    for rel, v in ((curr_v1, "4.6.125"), (old_v1, "4.6.120")):
        (rel / "src/application/bot").mkdir(parents=True)
        (rel / "src/application/bot/runtime.py").write_text("# python bot\n", encoding="utf-8")
        (rel / "VERSION").write_text(f"{v}\n", encoding="utf-8")
    _write_schema3_runtime(curr_v1)
    (old_v1 / "src/__init__.py").write_text("", encoding="utf-8")
    (old_v1 / "src/application/__init__.py").write_text("", encoding="utf-8")
    site_mod = releases_v1 / ".om-plugins" / _legacy_identity(old_v1) / "market-opend/site/om_market_opend"
    site_mod.mkdir(parents=True)
    (site_mod / "__init__.py").write_text("PROVIDER = 'opend'\n", encoding="utf-8")
    (old_v1 / "src/application/plugin_runtime.py").write_text(
        textwrap.dedent(
            f"""\
            from pathlib import Path
            import sys
            PLUGINS = {{
                "market-opend": {{
                    "distribution": "om-market-opend-plugin",
                    "module": "om_market_opend",
                    "kind": "market",
                }},
            }}
            def plugin_store(root):
                return Path({str(releases_v1 / '.om-plugins' / _legacy_identity(old_v1))!r})
            def read_managed_plugin(root, plugin_id):
                if plugin_id == "market-opend":
                    site = str(plugin_store(root) / "market-opend/site")
                    if site not in sys.path:
                        sys.path.insert(0, site)
                    return {{"plugin": "market-opend", "version": "4.6.120"}}
                return None
            def read_source_plugin(root, plugin_id):
                return None
            def validate_plugin_import(plugin_id):
                assert plugin_id == "market-opend"
            """
        ),
        encoding="utf-8",
    )
    (old_v1 / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)
    current_v1 = tmp_path / "current_v1"
    current_v1.symlink_to(curr_v1, target_is_directory=True)
    rt_v1 = tmp_path / "rt_v1"
    rt_v1.mkdir()

    res_v1 = service_upgrade.service_rollback(
        repo_root=current_v1,
        runtime_root=rt_v1,
        releases_root=releases_v1,
        to_version="4.6.120",
        confirm=confirm,
        restart_services=False,
        run_cmd=subprocess.run,
    )
    assert res_v1["ok"] is True, res_v1
    assert res_v1["status"] == ("rolled_back" if confirm else "dry_run")
    assert current_v1.resolve() == (old_v1.resolve() if confirm else curr_v1.resolve())


@pytest.mark.parametrize("meta_market,sibling_market", [("us", "hk"), ("hk", "us")])
def test_r4_03_dual_market_and_single_market_custom_yaml_install_upgrade_parity(
    tmp_path: Path, meta_market: str, sibling_market: str
) -> None:
    """Code R3 Finding 03: unified no-profile custom YAML declared-market ownership across install, upgrade, cache, pip/uv."""
    iso_home = tmp_path / "home"
    iso_home.mkdir()
    prev = tmp_path / "releases/4.6.124"
    prev.mkdir(parents=True)

    # 1. Dual-market custom YAML referenced by ONLY meta_market; sibling_market in YAML uses Longbridge,
    #    while unannotated sibling_market JSON is stale Futu. Install and upgrade MUST BOTH select Longbridge!
    prefix_dual_on = tmp_path / f"prefix_dual_on_{meta_market}"
    rel_dual_on = prefix_dual_on / "releases/v4.6.125"
    rel_dual_on.mkdir(parents=True)
    rt_dual_on = prefix_dual_on / "runtime"
    rt_dual_on.mkdir(parents=True)
    mine_dual_on = tmp_path / f"mine_dual_on_{meta_market}.yaml"
    mine_dual_on.write_text(
        textwrap.dedent(
            f"""\
            accounts:
              f1:
                type: futu
              lb:
                type: longbridge
                longbridge:
                  account_id: LB-SYNTH
                  region: ap
                  trd_env: REAL
                  credentials_env_prefix: OM_LB
            portfolio:
              source: auto
            markets:
              {meta_market}:
                accounts: [f1]
              {sibling_market}:
                accounts: [lb]
            """
        ),
        encoding="utf-8",
    )
    (rt_dual_on / f"config.{meta_market}.json").write_text(
        json.dumps(
            {
                "market": meta_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": meta_market.upper(),
                    "config_yaml_path": str(mine_dual_on),
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_dual_on / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
            }
        ),
        encoding="utf-8",
    )

    inst_no_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_on,
        effective_release_root=rel_dual_on,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    inst_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_on,
        effective_release_root=rel_dual_on,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt_dual_on)},
        user_home=iso_home,
    )
    upg_dual_on = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_dual_on,
        previous_dir=prev,
        profile={},
    )
    for sel in (inst_no_cli, inst_cli, upg_dual_on):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str(mine_dual_on.resolve()) in sel["sources"], sel
        assert str((rt_dual_on / f"config.{meta_market}.json").resolve()) in sel["sources"], sel
        assert str((rt_dual_on / f"config.{sibling_market}.json").resolve()) in sel["sources"], sel

    # 2. Dual-market custom YAML disables Longbridge for BOTH markets, while unannotated sibling JSON has stale Longbridge.
    #    Under S8 conservative union (no YAML shadows JSON), BOTH install and upgrade conservatively select Longbridge!
    #    When ALL valid sources disable Longbridge (pure Futu), BOTH exclude Longbridge.
    prefix_dual_off = tmp_path / f"prefix_dual_off_{meta_market}"
    rel_dual_off = prefix_dual_off / "releases/v4.6.125"
    rel_dual_off.mkdir(parents=True)
    rt_dual_off = prefix_dual_off / "runtime"
    rt_dual_off.mkdir(parents=True)
    mine_dual_off = tmp_path / f"mine_dual_off_{meta_market}.yaml"
    mine_dual_off.write_text(
        textwrap.dedent(
            f"""\
            accounts:
              f1:
                type: futu
            markets:
              {meta_market}:
                accounts: [f1]
              {sibling_market}:
                accounts: [f1]
            """
        ),
        encoding="utf-8",
    )
    (rt_dual_off / f"config.{meta_market}.json").write_text(
        json.dumps(
            {
                "market": meta_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": meta_market.upper(),
                    "config_yaml_path": str(mine_dual_off),
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_dual_off / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-STALE",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    inst_trans_no_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_off,
        effective_release_root=rel_dual_off,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    inst_trans_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_off,
        effective_release_root=rel_dual_off,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt_dual_off)},
        user_home=iso_home,
    )
    upg_dual_trans = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_dual_off,
        previous_dir=prev,
        profile={},
    )
    for sel in (inst_trans_no_cli, inst_trans_cli, upg_dual_trans):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str(mine_dual_off.resolve()) in sel["sources"], sel
        assert str((rt_dual_off / f"config.{sibling_market}.json").resolve()) in sel["sources"], sel

    # Pure Futu across both YAML and JSON snapshots -> BOTH install and upgrade exclude Longbridge.
    (rt_dual_off / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
            }
        ),
        encoding="utf-8",
    )
    inst_off_no_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_off,
        effective_release_root=rel_dual_off,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    inst_off_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_dual_off,
        effective_release_root=rel_dual_off,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt_dual_off)},
        user_home=iso_home,
    )
    upg_dual_off = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_dual_off,
        previous_dir=prev,
        profile={},
    )
    for sel in (inst_off_no_cli, inst_off_cli, upg_dual_off):
        assert sel["include_longbridge"] is False, sel
        assert sel["include_feishu"] is False, sel
        assert str(mine_dual_off.resolve()) in sel["sources"], sel

    # 3. Single-market custom YAML + genuinely independent sibling JSON (US/HK forward & reverse).
    #    Sibling JSON is NOT declared by YAML, so its Longbridge MUST be preserved by BOTH install & upgrade!
    prefix_single = tmp_path / f"prefix_single_{meta_market}"
    rel_single = prefix_single / "releases/v4.6.125"
    rel_single.mkdir(parents=True)
    rt_single = prefix_single / "runtime"
    rt_single.mkdir(parents=True)
    mine_single = tmp_path / f"mine_single_{meta_market}.yaml"
    mine_single.write_text(
        textwrap.dedent(
            f"""\
            accounts:
              f1:
                type: futu
            markets:
              {meta_market}:
                accounts: [f1]
            """
        ),
        encoding="utf-8",
    )
    (rt_single / f"config.{meta_market}.json").write_text(
        json.dumps(
            {
                "market": meta_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": meta_market.upper(),
                    "config_yaml_path": str(mine_single),
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_single / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-INDEP",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    inst_single = resolve_install_effective_sdk_selection(
        prefix=prefix_single,
        effective_release_root=rel_single,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    upg_single = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_single,
        previous_dir=prev,
        profile={},
    )
    for sel in (inst_single, upg_single):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str(mine_single.resolve()) in sel["sources"]
        assert str((rt_single / f"config.{sibling_market}.json").resolve()) in sel["sources"]

    # 4. Conservative union when sibling snapshot is absent + fail-closed parity on missing declared YAML / metadata conflict
    prefix_missing = tmp_path / f"prefix_missing_{meta_market}"
    rel_missing = prefix_missing / "releases/v4.6.125"
    rel_missing.mkdir(parents=True)
    rt_missing = prefix_missing / "runtime"
    rt_missing.mkdir(parents=True)
    (rt_missing / f"config.{meta_market}.json").write_text(
        json.dumps(
            {
                "market": meta_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": meta_market.upper(),
                    "config_yaml_path": str(mine_dual_on),
                },
            }
        ),
        encoding="utf-8",
    )
    inst_partial = resolve_install_effective_sdk_selection(
        prefix=prefix_missing,
        effective_release_root=rel_missing,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    upg_partial = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_missing,
        previous_dir=prev,
        profile={},
    )
    for sel in (inst_partial, upg_partial):
        assert sel["include_longbridge"] is True, sel
        assert str(mine_dual_on.resolve()) in sel["sources"], sel

    # Missing declared authoring YAML fails closed on both install and upgrade.
    (rt_missing / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": sibling_market.upper(),
                    "config_yaml_path": str(tmp_path / f"missing_{sibling_market}.yaml"),
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=prefix_missing,
            effective_release_root=rel_missing,
            install_cli=False,
            environ={},
            user_home=iso_home,
        )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_missing:
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt_missing,
            previous_dir=prev,
            profile={},
        )
    assert exc_missing.value.status == "optional_sdk_selection_blocked"

    # Conflicting _resolved vs _generated config_yaml_path inside the same snapshot fails closed.
    other_sibling_yaml = tmp_path / f"other_{sibling_market}.yaml"
    other_sibling_yaml.write_text(
        f"accounts:\n  f1:\n    type: futu\nmarkets:\n  {sibling_market}:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt_missing / f"config.{sibling_market}.json").write_text(
        json.dumps(
            {
                "market": sibling_market.upper(),
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": sibling_market.upper(),
                    "config_yaml_path": str(other_sibling_yaml),
                },
                "_generated": {
                    "source_format": "yaml",
                    "market": sibling_market.upper(),
                    "config_yaml_path": str(mine_dual_on),
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=prefix_missing,
            effective_release_root=rel_missing,
            install_cli=False,
            environ={},
            user_home=iso_home,
        )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_conflict:
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt_missing,
            previous_dir=prev,
            profile={},
        )
    assert exc_conflict.value.status == "optional_sdk_selection_blocked"

    # 5. Cache key (_dependency_hash) and uv/pip installer arguments reflect identical dual-market on vs off choices
    target = tmp_path / f"rel_target_{meta_market}"
    (target / "requirements").mkdir(parents=True)
    (target / "constraints").mkdir(parents=True)
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "requirements/runtime.txt").write_text("pandas\n", encoding="utf-8")
    (target / "requirements/server.txt").write_text("-r runtime.txt\n", encoding="utf-8")
    (target / "requirements/feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (target / "constraints.txt").write_text("pandas==3.0.2\n", encoding="utf-8")
    (target / "constraints/server.txt").write_text("lark-oapi==1.6.5\n", encoding="utf-8")

    h_inst_on = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=inst_no_cli["include_longbridge"]
    )
    h_upg_on = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=upg_dual_on["include_longbridge"]
    )
    h_inst_off = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=inst_off_no_cli["include_longbridge"]
    )
    h_upg_off = service_upgrade._dependency_hash(
        target, include_server=True, include_longbridge=upg_dual_off["include_longbridge"]
    )
    assert h_inst_on == h_upg_on
    assert h_inst_off == h_upg_off
    assert h_inst_on != h_inst_off

    uv_on = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_longbridge=inst_no_cli["include_longbridge"],
    )
    uv_off = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_longbridge=inst_off_no_cli["include_longbridge"],
    )
    assert any("requirements/longbridge.txt" in cmd for cmd, _ in uv_on)
    assert not any("requirements/longbridge.txt" in cmd for cmd, _ in uv_off)

    pip_recorded: dict[str, list[list[str]]] = {}
    for tag_name, flag in (("on", inst_no_cli["include_longbridge"]), ("off", inst_off_no_cli["include_longbridge"])):
        venv_dir = tmp_path / f"pip_venv_{meta_market}_{tag_name}"
        venv_py = venv_dir / "bin/python"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
        venv_py.chmod(0o755)
        captured: list[list[str]] = []

        def _fake_pip(cmd, **_kwargs):
            captured.append(list(cmd))
            if "--wheel-dir" in cmd:
                wdir = Path(cmd[cmd.index("--wheel-dir") + 1])
                (wdir / "dummy-0.1.0-py3-none-any.whl").write_bytes(b"whl")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        service_upgrade._run_pip_runtime_prepare(
            target_dir=target,
            venv_dir=venv_dir,
            venv_python=venv_py,
            include_server=True,
            run_cmd=_fake_pip,
            operations=[],
            commands=[],
            env={},
            bootstrap_python=sys.executable,
            include_longbridge=flag,
        )
        pip_recorded[tag_name] = captured

    assert any("requirements/longbridge.txt" in cmd for cmd in pip_recorded["on"])
    assert not any("requirements/longbridge.txt" in cmd for cmd in pip_recorded["off"])


@pytest.mark.parametrize("pseudo_key", ["HK", " hk "])
def test_s8_03_pseudo_market_key_case_and_whitespace_forward_and_reverse(
    tmp_path: Path, pseudo_key: str
) -> None:
    """S8 03: exact lowercase configured_markets (us/hk); pseudo-keys never shadow JSON or enable Longbridge."""
    iso_home = tmp_path / "home"
    iso_home.mkdir()
    prev = tmp_path / "releases/4.6.124"
    prev.mkdir(parents=True)

    # Forward counterexample: YAML has us=futu + pseudo-key (HK / ' hk ')=futu; standalone HK JSON enables Longbridge.
    prefix_fwd = tmp_path / "prefix_fwd"
    rel_fwd = prefix_fwd / "releases/v4.6.126"
    rel_fwd.mkdir(parents=True)
    rt_fwd = prefix_fwd / "runtime"
    rt_fwd.mkdir(parents=True)
    mine_fwd = tmp_path / "mine_fwd.yaml"
    mine_fwd.write_text(
        textwrap.dedent(
            f"""\
            accounts:
              f1:
                type: futu
            portfolio:
              source: auto
            markets:
              us:
                accounts: [f1]
                symbols: [NVDA]
              {json.dumps(pseudo_key)}:
                accounts: [f1]
                symbols: [0700.HK]
            """
        ),
        encoding="utf-8",
    )
    (rt_fwd / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": "US",
                    "config_yaml_path": str(mine_fwd),
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_fwd / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-HK",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    fwd_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_fwd,
        effective_release_root=rel_fwd,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt_fwd)},
        user_home=iso_home,
    )
    fwd_iso = resolve_install_effective_sdk_selection(
        prefix=prefix_fwd,
        effective_release_root=rel_fwd,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    fwd_upg = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_fwd,
        previous_dir=prev,
        profile={},
    )
    for sel in (fwd_cli, fwd_iso, fwd_upg):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str(mine_fwd.resolve()) in sel["sources"]
        assert str((rt_fwd / "config.hk.json").resolve()) in sel["sources"]

    # Reverse counterexample: YAML has us=futu + pseudo-key (HK / ' hk ')=longbridge; standalone HK JSON is Futu.
    prefix_rev = tmp_path / "prefix_rev"
    rel_rev = prefix_rev / "releases/v4.6.126"
    rel_rev.mkdir(parents=True)
    rt_rev = prefix_rev / "runtime"
    rt_rev.mkdir(parents=True)
    mine_rev = tmp_path / "mine_rev.yaml"
    mine_rev.write_text(
        textwrap.dedent(
            f"""\
            accounts:
              f1:
                type: futu
              lb:
                type: longbridge
                longbridge:
                  account_id: LB-PSEUDO
                  region: ap
                  trd_env: REAL
                  credentials_env_prefix: OM_LB
            portfolio:
              source: auto
            markets:
              us:
                accounts: [f1]
                symbols: [NVDA]
              {json.dumps(pseudo_key)}:
                accounts: [lb]
                symbols: [0700.HK]
            """
        ),
        encoding="utf-8",
    )
    (rt_rev / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": "US",
                    "config_yaml_path": str(mine_rev),
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_rev / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
            }
        ),
        encoding="utf-8",
    )

    rev_cli = resolve_install_effective_sdk_selection(
        prefix=prefix_rev,
        effective_release_root=rel_rev,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt_rev)},
        user_home=iso_home,
    )
    rev_iso = resolve_install_effective_sdk_selection(
        prefix=prefix_rev,
        effective_release_root=rel_rev,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    rev_upg = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt_rev,
        previous_dir=prev,
        profile={},
    )
    for sel in (rev_cli, rev_iso, rev_upg):
        assert sel["include_longbridge"] is False, sel
        assert sel["include_feishu"] is False, sel


def test_s8_03_relative_mine_yaml_current_previous_dir_and_no_current_ambiguity(tmp_path: Path) -> None:
    """S8 03: prefix/current resolves previous_dir; without previous_dir, dual-dir relative ambiguity fails closed."""
    iso_home = tmp_path / "home"
    iso_home.mkdir()

    # 1. Dual-directory same-named relative mine.yaml with prefix/current -> previous_dir + standalone Longbridge HK JSON
    prefix = tmp_path / "prefix_cur"
    prev = prefix / "releases/v4.6.124"
    new_rel = prefix / "releases/v4.6.126"
    rt = prefix / "runtime"
    for d in (prev, new_rel, rt):
        d.mkdir(parents=True)
    (prefix / "current").symlink_to(prev, target_is_directory=True)

    (prev / "mine.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt / "mine.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n  hk:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": "US",
                    "config_yaml_path": "mine.yaml",
                },
            }
        ),
        encoding="utf-8",
    )
    (rt / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-HK",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    sel_cli = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=new_rel,
        install_cli=True,
        environ={"OM_RUNTIME_ROOT": str(rt)},
        user_home=iso_home,
    )
    sel_iso = resolve_install_effective_sdk_selection(
        prefix=prefix,
        effective_release_root=new_rel,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    sel_upg = service_upgrade._resolve_upgrade_optional_sdks(
        runtime_root=rt,
        previous_dir=prev,
        profile={},
    )
    for sel in (sel_cli, sel_iso, sel_upg):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel
        assert str((prev / "mine.yaml").resolve()) in sel["sources"]
        assert str((rt / "mine.yaml").resolve()) not in sel["sources"]
        assert str((rt / "config.hk.json").resolve()) in sel["sources"]

    # 2. Without prefix/current (previous_dir=None): two different mine.yaml under effective_release_root & runtime_root -> REJECT!
    prefix_amb = tmp_path / "prefix_amb"
    rel_amb = prefix_amb / "releases/v4.6.126"
    rt_amb = prefix_amb / "runtime"
    rel_amb.mkdir(parents=True)
    rt_amb.mkdir(parents=True)
    (rel_amb / "mine.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt_amb / "mine.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    (rt_amb / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {
                    "source_format": "yaml",
                    "market": "US",
                    "config_yaml_path": "mine.yaml",
                },
            }
        ),
        encoding="utf-8",
    )
    for install_cli, env in ((True, {"OM_RUNTIME_ROOT": str(rt_amb)}), (False, {})):
        with pytest.raises(OptionalSdkSelectionError):
            resolve_install_effective_sdk_selection(
                prefix=prefix_amb,
                effective_release_root=rel_amb,
                install_cli=install_cli,
                environ=env,
                user_home=iso_home,
            )

    # 3. Without prefix/current: unique file under effective_release_root only -> readable!
    (rt_amb / "mine.yaml").unlink()
    for install_cli, env in ((True, {"OM_RUNTIME_ROOT": str(rt_amb)}), (False, {})):
        sel_rel_only = resolve_install_effective_sdk_selection(
            prefix=prefix_amb,
            effective_release_root=rel_amb,
            install_cli=install_cli,
            environ=env,
            user_home=iso_home,
        )
        assert sel_rel_only["include_longbridge"] is False
        assert str((rel_amb / "mine.yaml").resolve()) in sel_rel_only["sources"]

    # 4. Without prefix/current: same file deduplicated via symlink -> readable!
    (rt_amb / "mine.yaml").symlink_to(rel_amb / "mine.yaml")
    sel_dedup = resolve_install_effective_sdk_selection(
        prefix=prefix_amb,
        effective_release_root=rel_amb,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    assert sel_dedup["include_longbridge"] is False
    assert sel_dedup["sources"].count(str((rel_amb / "mine.yaml").resolve())) == 1

    # 5. Without prefix/current: unique file under runtime_root only -> readable!
    (rt_amb / "mine.yaml").unlink()
    (rel_amb / "mine.yaml").unlink()
    (rt_amb / "mine.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    sel_rt_only = resolve_install_effective_sdk_selection(
        prefix=prefix_amb,
        effective_release_root=rel_amb,
        install_cli=False,
        environ={},
        user_home=iso_home,
    )
    assert sel_rt_only["include_longbridge"] is True
    assert str((rt_amb / "mine.yaml").resolve()) in sel_rt_only["sources"]

    # 6. Without prefix/current: neither exists -> reject!
    (rt_amb / "mine.yaml").unlink()
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=prefix_amb,
            effective_release_root=rel_amb,
            install_cli=False,
            environ={},
            user_home=iso_home,
        )

    # 7. Real install.sh resolve_effective_optional_sdks cold-start check with prefix/current and no-current ambiguity
    # Invoke install.sh's embedded resolve_effective_optional_sdks python block via bash function extraction.
    install_sh_text = (REPO_ROOT / "scripts/install.sh").read_text(encoding="utf-8")
    start_idx = install_sh_text.index("resolve_effective_optional_sdks() {")
    end_idx = install_sh_text.index("\n}\n", start_idx) + 3
    fn_text = install_sh_text[start_idx:end_idx]

    # Link a lightweight release tree pointing to REPO_ROOT's src, domain and active venv for isolated cold-start run.
    live_release = tmp_path / "live_release"
    live_release.mkdir()
    for name in ("src", "domain"):
        (live_release / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (live_release / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)

    run_script = (
        f"set -e\n"
        f"die() {{ echo \"$*\" >&2; exit 1; }}\n"
        f"WITH_FEISHU=0\n"
        f"WITH_BROKER_LONGBRIDGE=0\n"
        f"PREFIX={shlex.quote(str(prefix))}\n"
        f"INSTALL_CLI=0\n"
        f"{fn_text}\n"
        f"resolve_effective_optional_sdks {shlex.quote(str(live_release))}\n"
        f"printf 'FEISHU=%s LB=%s\\n' \"$EFFECTIVE_WITH_FEISHU\" \"$EFFECTIVE_WITH_LONGBRIDGE\"\n"
    )
    proc_cur = subprocess.run(
        ["/bin/bash", "-c", run_script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_cur.returncode == 0, proc_cur.stdout + proc_cur.stderr
    assert "FEISHU=0 LB=1" in proc_cur.stdout, proc_cur.stdout

    # Verify install.sh fails closed when prefix/current is absent and both release & runtime have different mine.yaml.
    (live_release / "mine.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt_amb / "mine.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    amb_script = (
        f"set -e\n"
        f"die() {{ echo \"$*\" >&2; exit 1; }}\n"
        f"WITH_FEISHU=0\n"
        f"WITH_BROKER_LONGBRIDGE=0\n"
        f"PREFIX={shlex.quote(str(prefix_amb))}\n"
        f"INSTALL_CLI=0\n"
        f"{fn_text}\n"
        f"resolve_effective_optional_sdks {shlex.quote(str(live_release))}\n"
    )
    proc_amb = subprocess.run(
        ["/bin/bash", "-c", amb_script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_amb.returncode != 0, proc_amb.stdout + proc_amb.stderr
    assert "optional SDK selection blocked" in proc_amb.stderr, proc_amb.stderr
    (live_release / "mine.yaml").unlink()


def test_s8_03_conservative_union_matrix_profile_isolation_feishu_corrupt_and_delivery(
    tmp_path: Path,
) -> None:
    """S8 03: pure Futu, disabled accounts, transitional stale LB JSON=True, profile isolation, Feishu union, corrupt fail-closed, delivery."""
    iso_home = tmp_path / "home"
    iso_home.mkdir()
    prev = tmp_path / "releases/4.6.124"
    prev.mkdir(parents=True)

    # 1. Pure Futu across config.yaml, market JSONs, and Bot JSON -> False/False
    p_futu = tmp_path / "p_futu"
    rel_futu = p_futu / "releases/v4.6.126"
    rt_futu = p_futu / "runtime"
    rel_futu.mkdir(parents=True)
    rt_futu.mkdir(parents=True)
    (rt_futu / "config.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n  hk:\n    accounts: [f1]\n"
        "channels:\n  feishu:\n    enabled: true\n    receive_enabled: false\n",
        encoding="utf-8",
    )
    (rt_futu / "config.us.json").write_text(
        json.dumps({"market": "US", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    (rt_futu / "config.hk.json").write_text(
        json.dumps({"market": "HK", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    (rt_futu / "config.bot.json").write_text(
        json.dumps({"channels": {"feishu": {"enabled": True, "receive_enabled": False}}}),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_futu, effective_release_root=rel_futu, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_futu)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_futu, effective_release_root=rel_futu, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_futu, previous_dir=prev, profile={}),
    ):
        assert sel["include_longbridge"] is False, sel
        assert sel["include_feishu"] is False, sel

    # 2. Disabled Longbridge accounts (YAML account disabled, YAML market disabled, JSON account disabled) -> False
    p_dis = tmp_path / "p_dis"
    rel_dis = p_dis / "releases/v4.6.126"
    rt_dis = p_dis / "runtime"
    rel_dis.mkdir(parents=True)
    rt_dis.mkdir(parents=True)
    (rt_dis / "config.yaml").write_text(
        textwrap.dedent(
            """\
            accounts:
              lb_off:
                type: longbridge
                enabled: false
              lb_on:
                type: longbridge
                enabled: true
            markets:
              us:
                accounts: [lb_off]
              hk:
                enabled: false
                accounts: [lb_on]
            """
        ),
        encoding="utf-8",
    )
    (rt_dis / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["lb_off"],
                "account_settings": {
                    "lb_off": {
                        "type": "longbridge",
                        "enabled": False,
                        "longbridge": {
                            "account_id": "LB-OFF",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_dis, effective_release_root=rel_dis, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_dis)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_dis, effective_release_root=rel_dis, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_dis, previous_dir=prev, profile={}),
    ):
        assert sel["include_longbridge"] is False, sel

    # 3. Transitional stale Longbridge JSON + YAML switched to Futu -> conservative True (no YAML shadows JSON!)
    p_trans = tmp_path / "p_trans"
    rel_trans = p_trans / "releases/v4.6.126"
    rt_trans = p_trans / "runtime"
    rel_trans.mkdir(parents=True)
    rt_trans.mkdir(parents=True)
    trans_yaml = tmp_path / "trans_futu.yaml"
    trans_yaml.write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n  hk:\n    accounts: [f1]\n",
        encoding="utf-8",
    )
    (rt_trans / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-TRANS",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
                "_resolved": {"source_format": "yaml", "market": "US", "config_yaml_path": str(trans_yaml)},
            }
        ),
        encoding="utf-8",
    )
    (rt_trans / "config.hk.json").write_text(
        json.dumps({"market": "HK", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_trans, effective_release_root=rel_trans, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_trans)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_trans, effective_release_root=rel_trans, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_trans, previous_dir=prev, profile={}),
    ):
        assert sel["include_longbridge"] is True, sel
        assert str((rt_trans / "config.us.json").resolve()) in sel["sources"]
        assert str(trans_yaml.resolve()) in sel["sources"]

    # 4. Profile strict isolation: profile scopes ONLY to markets=['us']; undeclared hk YAML & standalone config.hk.json ignored!
    p_prof = tmp_path / "p_prof"
    rel_prof = p_prof / "releases/v4.6.126"
    rt_prof = p_prof / "runtime"
    rel_prof.mkdir(parents=True)
    rt_prof.mkdir(parents=True)
    prof_yaml = rt_prof / "config.yaml"
    prof_yaml.write_text(
        "accounts:\n  f1:\n    type: futu\n  lb:\n    type: longbridge\n"
        "markets:\n  us:\n    accounts: [f1]\n  hk:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    us_prof_json = rt_prof / "config.us.json"
    us_prof_json.write_text(
        json.dumps({"market": "US", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    (rt_prof / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-OUT-OF-PROFILE",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (rt_prof / "service.profile.json").write_text(
        json.dumps(
            {
                "markets": ["us"],
                "config_paths": {"us": str(us_prof_json)},
                "config_authoring": {"source": "yaml", "config_yaml": str(prof_yaml), "markets": ["us", "hk"]},
            }
        ),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_prof, effective_release_root=rel_prof, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_prof)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_prof, effective_release_root=rel_prof, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_prof, previous_dir=prev, profile=None),
    ):
        assert sel["include_longbridge"] is False, sel
        assert sel["include_feishu"] is False, sel

    # 5. Feishu union across runtime/config.yaml, snapshot-declared authoring YAML, and config.bot.json
    p_feishu = tmp_path / "p_feishu"
    rel_feishu = p_feishu / "releases/v4.6.126"
    rt_feishu = p_feishu / "runtime"
    rel_feishu.mkdir(parents=True)
    rt_feishu.mkdir(parents=True)
    (rt_feishu / "config.yaml").write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n"
        "channels:\n  feishu:\n    enabled: true\n    receive_enabled: false\n",
        encoding="utf-8",
    )
    snap_feishu_yaml = tmp_path / "snap_feishu.yaml"
    snap_feishu_yaml.write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n"
        "channels:\n  feishu:\n    enabled: true\n    receive_enabled: true\n",
        encoding="utf-8",
    )
    (rt_feishu / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "market": "US", "config_yaml_path": str(snap_feishu_yaml)},
            }
        ),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_feishu, effective_release_root=rel_feishu, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_feishu)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_feishu, effective_release_root=rel_feishu, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_feishu, previous_dir=prev, profile={}),
    ):
        assert sel["include_feishu"] is True, sel
        assert sel["include_longbridge"] is False, sel

    # Also Bot JSON Feishu active while runtime/config.yaml has Feishu disabled -> union True!
    (rt_feishu / "config.us.json").unlink()
    (rt_feishu / "config.bot.json").write_text(
        json.dumps({"channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_feishu, effective_release_root=rel_feishu, install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_feishu)}, user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_feishu, effective_release_root=rel_feishu, install_cli=False,
            environ={}, user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_feishu, previous_dir=prev, profile={}),
    ):
        assert sel["include_feishu"] is True, sel

    # 6. Corrupt / wrong-market / missing-YAML sources MUST fail closed even when another source already enabled Longbridge!
    p_bad = tmp_path / "p_bad"
    rel_bad = p_bad / "releases/v4.6.126"
    rt_bad = p_bad / "runtime"
    rel_bad.mkdir(parents=True)
    rt_bad.mkdir(parents=True)
    (rt_bad / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["lb"],
                "account_settings": {
                    "lb": {
                        "type": "longbridge",
                        "longbridge": {
                            "account_id": "LB-US",
                            "region": "ap",
                            "trd_env": "REAL",
                            "credentials_env_prefix": "OM_LB",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    # 6a. Wrong market identity in config.hk.json
    (rt_bad / "config.hk.json").write_text(
        json.dumps({"market": "US", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=p_bad, effective_release_root=rel_bad, install_cli=False, environ={}, user_home=iso_home,
        )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_bad:
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_bad, previous_dir=prev, profile={})
    assert exc_bad.value.status == "optional_sdk_selection_blocked"

    # 6b. Missing authoring YAML declared by config.hk.json
    (rt_bad / "config.hk.json").write_text(
        json.dumps(
            {
                "market": "HK",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "market": "HK", "config_yaml_path": str(tmp_path / "missing.yaml")},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=p_bad, effective_release_root=rel_bad, install_cli=False, environ={}, user_home=iso_home,
        )
    (rt_bad / "config.hk.json").unlink()

    # 6c. Syntax-broken runtime/config.yaml even while config.us.json is valid Longbridge
    (rt_bad / "config.yaml").write_text("accounts:\n\tbad: true\n", encoding="utf-8")
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=p_bad, effective_release_root=rel_bad, install_cli=False, environ={}, user_home=iso_home,
        )
    (rt_bad / "config.yaml").unlink()

    # 7. Dependency selection delivery: cache hash + uv/pip commands reflect conservative union vs pure Futu
    target = tmp_path / "rel_delivery"
    (target / "requirements").mkdir(parents=True)
    (target / "constraints").mkdir(parents=True)
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "requirements/runtime.txt").write_text("pandas\n", encoding="utf-8")
    (target / "requirements/server.txt").write_text("-r runtime.txt\n", encoding="utf-8")
    (target / "requirements/feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (target / "constraints.txt").write_text("pandas==3.0.2\n", encoding="utf-8")
    (target / "constraints/server.txt").write_text("lark-oapi==1.6.5\n", encoding="utf-8")

    sel_on = service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_trans, previous_dir=prev, profile={})
    sel_off = service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_futu, previous_dir=prev, profile={})
    h_on = service_upgrade._dependency_hash(
        target, include_server=True, include_feishu=sel_on["include_feishu"], include_longbridge=sel_on["include_longbridge"],
    )
    h_off = service_upgrade._dependency_hash(
        target, include_server=True, include_feishu=sel_off["include_feishu"], include_longbridge=sel_off["include_longbridge"],
    )
    assert h_on != h_off

    uv_on = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_feishu=sel_on["include_feishu"],
        include_longbridge=sel_on["include_longbridge"],
    )
    uv_off = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_feishu=sel_off["include_feishu"],
        include_longbridge=sel_off["include_longbridge"],
    )
    assert any("requirements/longbridge.txt" in cmd for cmd, _ in uv_on)
    assert not any("requirements/longbridge.txt" in cmd for cmd, _ in uv_off)

    pip_cmds: dict[str, list[list[str]]] = {}
    for label, sel in (("on", sel_on), ("off", sel_off)):
        venv_dir = tmp_path / f"pip_s8_{label}"
        venv_py = venv_dir / "bin/python"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
        venv_py.chmod(0o755)
        captured: list[list[str]] = []

        def _fake_pip(cmd, **_kwargs):
            captured.append(list(cmd))
            if "--wheel-dir" in cmd:
                wdir = Path(cmd[cmd.index("--wheel-dir") + 1])
                (wdir / "dummy-0.1.0-py3-none-any.whl").write_bytes(b"whl")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        service_upgrade._run_pip_runtime_prepare(
            target_dir=target,
            venv_dir=venv_dir,
            venv_python=venv_py,
            include_server=True,
            run_cmd=_fake_pip,
            operations=[],
            commands=[],
            env={},
            bootstrap_python=sys.executable,
            include_feishu=sel["include_feishu"],
            include_longbridge=sel["include_longbridge"],
        )
        pip_cmds[label] = captured

    assert any("requirements/longbridge.txt" in cmd for cmd in pip_cmds["on"])
    assert not any("requirements/longbridge.txt" in cmd for cmd in pip_cmds["off"])


def test_s9_03a_proven_config_assistant_json_feishu_yaml_and_copy_union_and_errors(
    tmp_path: Path,
) -> None:
    """S9 03a: proven YAML config.assistant.json + its YAML enable Feishu across all 3 entries; missing/conflict/ambiguous/corrupt fail closed."""
    from src.application import config_yaml, optional_sdk_selection

    iso_home = tmp_path / "home"
    iso_home.mkdir()

    def _run_three_entries(
        prefix: Path,
        release_root: Path,
        runtime_root: Path,
        previous_dir: Path | None,
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        ord_sel = resolve_install_effective_sdk_selection(
            prefix=prefix,
            effective_release_root=release_root,
            install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(runtime_root)},
            user_home=iso_home,
            previous_dir=previous_dir,
        )
        iso_sel = resolve_install_effective_sdk_selection(
            prefix=prefix,
            effective_release_root=release_root,
            install_cli=False,
            environ={},
            user_home=iso_home,
            previous_dir=previous_dir,
        )
        upg_sel = service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=runtime_root,
            previous_dir=previous_dir,
            profile={},
        )
        return ord_sel, iso_sel, upg_sel

    # 1. Real resolve_yaml_bot_config copy at runtime/config.assistant.json (exact S8 review counterexample)
    prefix = tmp_path / "p_asst"
    prev = prefix / "releases" / "4.6.124"
    rel = prefix / "releases" / "4.6.126"
    rt = prefix / "runtime"
    prev.mkdir(parents=True)
    rel.mkdir(parents=True)
    rt.mkdir(parents=True)
    (prefix / "current").symlink_to(prev)

    us_yaml = prev / "us.yaml"
    us_yaml.write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n    symbols: [AAPL]\n",
        encoding="utf-8",
    )
    (rt / "config.us.json").write_text(
        json.dumps(
            {
                "market": "US",
                "accounts": ["f1"],
                "account_settings": {"f1": {"type": "futu"}},
                "_resolved": {"source_format": "yaml", "market": "US", "config_yaml_path": str(us_yaml)},
            }
        ),
        encoding="utf-8",
    )

    asst_yaml = rt / "assistant.yaml"
    asst_yaml.write_text(
        textwrap.dedent(
            """\
            accounts:
              f1:
                type: futu
            markets:
              us:
                accounts: [f1]
                symbols: [AAPL]
            channels:
              feishu:
                enabled: true
                receive_enabled: true
            """
        ),
        encoding="utf-8",
    )
    compiled_bot, _ = config_yaml.resolve_yaml_bot_config(repo_root=prev, config_path=asst_yaml)
    asst_json = rt / "config.assistant.json"
    asst_json.write_text(json.dumps(compiled_bot, indent=2), encoding="utf-8")

    # 1a. Both compiled config.assistant.json and assistant.yaml enable Feishu -> all 3 entries True
    for sel in _run_three_entries(prefix, rel, rt, prev):
        assert sel["include_feishu"] is True, sel
        assert sel["include_longbridge"] is False, sel
        assert str(asst_json.resolve()) in sel["sources"]
        assert str(asst_yaml.resolve()) in sel["sources"]

    # Upgrade dependency hash and uv commands reflect include_feishu=True
    target = tmp_path / "rel_feishu_delivery"
    (target / "requirements").mkdir(parents=True)
    (target / "constraints").mkdir(parents=True)
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "requirements/runtime.txt").write_text("pandas\n", encoding="utf-8")
    (target / "requirements/server.txt").write_text("-r runtime.txt\n", encoding="utf-8")
    (target / "requirements/feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (target / "requirements/longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (target / "constraints.txt").write_text("pandas==3.0.2\n", encoding="utf-8")
    (target / "constraints/server.txt").write_text("lark-oapi==1.6.5\n", encoding="utf-8")
    upg_on = service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt, previous_dir=prev, profile={})
    uv_cmds_on = service_upgrade._uv_install_commands(
        target / ".venv/bin/python",
        venv_dir=target / ".venv",
        target_dir=target,
        include_server=True,
        bootstrap_python=sys.executable,
        include_feishu=upg_on["include_feishu"],
        include_longbridge=upg_on["include_longbridge"],
    )
    assert any("requirements/feishu.txt" in cmd for cmd, _ in uv_cmds_on)

    # 1b. ONLY assistant.yaml enables Feishu (config.assistant.json itself has receive_enabled=False) -> True across all 3 entries
    copy_off = json.loads(json.dumps(compiled_bot))
    copy_off["channels"]["feishu"]["receive_enabled"] = False
    asst_json.write_text(json.dumps(copy_off, indent=2), encoding="utf-8")
    for sel in _run_three_entries(prefix, rel, rt, prev):
        assert sel["include_feishu"] is True, sel
        assert sel["include_longbridge"] is False, sel
        assert any("assistant.yaml:channels.feishu.receive_enabled" in r for r in sel["reasons"])

    # 1c. ONLY proven config.assistant.json copy enables Feishu (assistant.yaml has receive_enabled=False) -> True across all 3 entries
    asst_json.write_text(json.dumps(compiled_bot, indent=2), encoding="utf-8")
    asst_yaml.write_text(
        textwrap.dedent(
            """\
            accounts:
              f1:
                type: futu
            markets:
              us:
                accounts: [f1]
                symbols: [AAPL]
            channels:
              feishu:
                enabled: true
                receive_enabled: false
            """
        ),
        encoding="utf-8",
    )
    for sel in _run_three_entries(prefix, rel, rt, prev):
        assert sel["include_feishu"] is True, sel
        assert sel["include_longbridge"] is False, sel
        assert any("config.assistant.json:channels.feishu.receive_enabled" in r for r in sel["reasons"])

    # 2. Missing declared YAML in config.assistant.json -> fail-closed across all 3 entries
    asst_yaml.unlink()
    for install_cli in (True, False):
        with pytest.raises(OptionalSdkSelectionError):
            resolve_install_effective_sdk_selection(
                prefix=prefix,
                effective_release_root=rel,
                install_cli=install_cli,
                environ={"OM_RUNTIME_ROOT": str(rt)} if install_cli else {},
                user_home=iso_home,
                previous_dir=prev,
            )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_miss:
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt, previous_dir=prev, profile={})
    assert exc_miss.value.status == "optional_sdk_selection_blocked"

    # 3. Conflicting YAML paths inside config.assistant.json -> fail-closed across all 3 entries
    yaml_a = rt / "a.yaml"
    yaml_b = rt / "b.yaml"
    yaml_a.write_text("accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n", encoding="utf-8")
    yaml_b.write_text("accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n", encoding="utf-8")
    asst_json.write_text(
        json.dumps(
            {
                "_resolved": {
                    "source_format": "yaml",
                    "config_yaml_path": str(yaml_a),
                    "runtime_schema": "bot-config-json-v1",
                },
                "_generated": {
                    "source_format": "yaml",
                    "config_yaml_path": str(yaml_b),
                },
            }
        ),
        encoding="utf-8",
    )
    for install_cli in (True, False):
        with pytest.raises(OptionalSdkSelectionError, match="conflicting YAML source paths"):
            resolve_install_effective_sdk_selection(
                prefix=prefix,
                effective_release_root=rel,
                install_cli=install_cli,
                environ={"OM_RUNTIME_ROOT": str(rt)} if install_cli else {},
                user_home=iso_home,
                previous_dir=prev,
            )
    with pytest.raises(service_upgrade.ServiceTransitionError) as exc_conf:
        service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt, previous_dir=prev, profile={})
    assert exc_conf.value.status == "optional_sdk_selection_blocked"

    # 4. Ambiguous relative config_yaml_path in config.assistant.json without previous_dir -> fail-closed
    p_amb = tmp_path / "p_asst_amb"
    rel_amb = p_amb / "releases" / "4.6.126"
    rt_amb = p_amb / "runtime"
    rel_amb.mkdir(parents=True)
    rt_amb.mkdir(parents=True)
    (rel_amb / "bot.yaml").write_text("accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n", encoding="utf-8")
    (rt_amb / "bot.yaml").write_text("accounts:\n  f1:\n    type: futu\nmarkets:\n  us:\n    accounts: [f1]\n", encoding="utf-8")
    (rt_amb / "config.assistant.json").write_text(
        json.dumps(
            {
                "_resolved": {
                    "source_format": "yaml",
                    "config_yaml_path": "bot.yaml",
                    "runtime_schema": "bot-config-json-v1",
                }
            }
        ),
        encoding="utf-8",
    )
    for install_cli in (True, False):
        with pytest.raises(OptionalSdkSelectionError, match="ambiguous relative config_yaml_path"):
            resolve_install_effective_sdk_selection(
                prefix=p_amb,
                effective_release_root=rel_amb,
                install_cli=install_cli,
                environ={"OM_RUNTIME_ROOT": str(rt_amb)} if install_cli else {},
                user_home=iso_home,
            )

    # 5. Non-object / corrupt JSON in config.assistant.json -> fail-closed
    asst_json.write_text('["not-an-object"]\n', encoding="utf-8")
    with pytest.raises(OptionalSdkSelectionError):
        resolve_install_effective_sdk_selection(
            prefix=prefix,
            effective_release_root=rel,
            install_cli=False,
            environ={},
            user_home=iso_home,
            previous_dir=prev,
        )

    # 6. Shared helper must live in optional_sdk_selection and be reused by service_upgrade (no duplicate definition).
    assert (
        getattr(optional_sdk_selection, "bot_snapshot_counter_evidence", None)
        is service_upgrade._bot_snapshot_counter_evidence
    )


@pytest.mark.parametrize(
    "case_kind",
    [
        "counter_market_schema_and_market",
        "counter_json_source_format",
        "counter_market_user_role",
        "handwritten_plain",
        "handwritten_with_feishu_channels",
    ],
)
def test_s9_03a_counter_evidence_and_handwritten_config_assistant_skipped_while_explicit_bot_path_preserved(
    tmp_path: Path,
    case_kind: str,
) -> None:
    """S9 03a: counter-evidence and handwritten config.assistant.json are skipped cleanly; explicit profile.bot_config_path keeps original semantics."""
    iso_home = tmp_path / "home"
    iso_home.mkdir()
    prefix = tmp_path / f"p_{case_kind}"
    prev = prefix / "releases" / "4.6.124"
    rel = prefix / "releases" / "4.6.126"
    rt = prefix / "runtime"
    prev.mkdir(parents=True)
    rel.mkdir(parents=True)
    rt.mkdir(parents=True)
    (prefix / "current").symlink_to(prev)

    (rt / "config.us.json").write_text(
        json.dumps({"market": "US", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )

    missing_yaml = tmp_path / "missing_should_not_be_checked.yaml"
    if case_kind == "counter_market_schema_and_market":
        payload = {
            "channels": {"feishu": {"enabled": True, "receive_enabled": True}},
            "_resolved": {
                "source_format": "yaml",
                "config_yaml_path": str(missing_yaml),
                "runtime_schema": "config-json-v1",
                "market": "us",
            },
        }
    elif case_kind == "counter_json_source_format":
        payload = {
            "channels": {"feishu": {"enabled": True, "receive_enabled": True}},
            "_resolved": {
                "source_format": "json",
                "config_yaml_path": str(missing_yaml),
            },
        }
    elif case_kind == "counter_market_user_role":
        payload = {
            "channels": {"feishu": {"enabled": True, "receive_enabled": True}},
            "_generated": {
                "source_format": "yaml",
                "sources": [{"role": "market_user", "path": str(missing_yaml)}],
            },
        }
    elif case_kind == "handwritten_plain":
        payload = {"assistant": {"enabled": True, "custom_note": "keep-me"}}
    else:
        payload = {
            "assistant": {"enabled": True},
            "channels": {"feishu": {"enabled": True, "receive_enabled": True}},
        }

    asst_json = rt / "config.assistant.json"
    asst_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Without explicit profile.bot_config_path: skipped cleanly across all 3 entries (no false True, no false error)
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=prefix,
            effective_release_root=rel,
            install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt)},
            user_home=iso_home,
            previous_dir=prev,
        ),
        resolve_install_effective_sdk_selection(
            prefix=prefix,
            effective_release_root=rel,
            install_cli=False,
            environ={},
            user_home=iso_home,
            previous_dir=prev,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt,
            previous_dir=prev,
            profile={},
        ),
    ):
        assert sel["include_feishu"] is False, sel
        assert sel["include_longbridge"] is False, sel
        assert str(asst_json.resolve()) not in sel["sources"]

    # When profile.bot_config_path explicitly points to handwritten config.assistant.json (still no market scope),
    # original explicit Bot path semantics MUST be preserved without applying the extra probe gate!
    if case_kind == "handwritten_with_feishu_channels":
        (rt / "service.profile.json").write_text(
            json.dumps({"bot_config_path": str(asst_json)}),
            encoding="utf-8",
        )
        for sel in (
            resolve_install_effective_sdk_selection(
                prefix=prefix,
                effective_release_root=rel,
                install_cli=True,
                environ={"OM_RUNTIME_ROOT": str(rt)},
                user_home=iso_home,
                previous_dir=prev,
            ),
            resolve_install_effective_sdk_selection(
                prefix=prefix,
                effective_release_root=rel,
                install_cli=False,
                environ={},
                user_home=iso_home,
                previous_dir=prev,
            ),
            service_upgrade._resolve_upgrade_optional_sdks(
                runtime_root=rt,
                previous_dir=prev,
                profile=None,
            ),
        ):
            assert sel["include_feishu"] is True, sel
            assert str(asst_json.resolve()) in sel["sources"]


def test_s9_03b_yaml_uses_longbridge_filters_allowed_markets_before_market_type_check(
    tmp_path: Path,
) -> None:
    """S9 03b: explicit US-only profile ignores out-of-scope hk: bad; HK-included or no-profile strictly rejects."""
    from src.application import config_yaml

    iso_home = tmp_path / "home"
    iso_home.mkdir()
    prev = tmp_path / "releases" / "4.6.124"
    prev.mkdir(parents=True)

    shared_yaml = tmp_path / "shared_bad_hk.yaml"
    shared_yaml.write_text(
        textwrap.dedent(
            """\
            accounts:
              f1:
                type: futu
            markets:
              us:
                accounts: [f1]
                symbols: [AAPL]
              hk: bad
            """
        ),
        encoding="utf-8",
    )
    # Confirm runtime market conversion for US actually succeeds on this shared YAML.
    us_runtime = config_yaml.yaml_to_market_user_config(
        config_yaml.load_yaml_config_file(shared_yaml),
        market="us",
    )
    assert us_runtime["accounts"] == ["f1"]

    # 1. Explicit US-only profile -> succeeds across all 3 entries (include_longbridge=False, include_feishu=False)
    p_us = tmp_path / "p_us_only"
    rel_us = p_us / "releases" / "4.6.126"
    rt_us = p_us / "runtime"
    rel_us.mkdir(parents=True)
    rt_us.mkdir(parents=True)
    us_json = rt_us / "config.us.json"
    us_json.write_text(
        json.dumps({"market": "US", "accounts": ["f1"], "account_settings": {"f1": {"type": "futu"}}}),
        encoding="utf-8",
    )
    (rt_us / "service.profile.json").write_text(
        json.dumps(
            {
                "markets": ["us"],
                "config_paths": {"us": str(us_json)},
                "config_authoring": {"source": "yaml", "config_yaml": str(shared_yaml), "markets": ["us"]},
            }
        ),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_us,
            effective_release_root=rel_us,
            install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_us)},
            user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_us,
            effective_release_root=rel_us,
            install_cli=False,
            environ={},
            user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt_us,
            previous_dir=prev,
            profile=None,
        ),
    ):
        assert sel["include_longbridge"] is False, sel
        assert sel["include_feishu"] is False, sel

    # Also US-only profile with Longbridge active on US + hk: bad -> True across all 3 entries
    shared_us_lb = tmp_path / "shared_us_lb_bad_hk.yaml"
    shared_us_lb.write_text(
        textwrap.dedent(
            """\
            accounts:
              lb:
                type: longbridge
            markets:
              us:
                accounts: [lb]
                symbols: [AAPL]
              hk: bad
            """
        ),
        encoding="utf-8",
    )
    (rt_us / "service.profile.json").write_text(
        json.dumps(
            {
                "markets": ["us"],
                "config_paths": {"us": str(us_json)},
                "config_authoring": {"source": "yaml", "config_yaml": str(shared_us_lb), "markets": ["us"]},
            }
        ),
        encoding="utf-8",
    )
    for sel in (
        resolve_install_effective_sdk_selection(
            prefix=p_us,
            effective_release_root=rel_us,
            install_cli=True,
            environ={"OM_RUNTIME_ROOT": str(rt_us)},
            user_home=iso_home,
        ),
        resolve_install_effective_sdk_selection(
            prefix=p_us,
            effective_release_root=rel_us,
            install_cli=False,
            environ={},
            user_home=iso_home,
        ),
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt_us,
            previous_dir=prev,
            profile=None,
        ),
    ):
        assert sel["include_longbridge"] is True, sel
        assert sel["include_feishu"] is False, sel

    # 2. Profile including HK -> strictly rejected across all 3 entries
    for hk_markets in (["us", "hk"], ["hk"]):
        p_hk = tmp_path / f"p_inc_{'_'.join(hk_markets)}"
        rel_hk = p_hk / "releases" / "4.6.126"
        rt_hk = p_hk / "runtime"
        rel_hk.mkdir(parents=True)
        rt_hk.mkdir(parents=True)
        (rt_hk / "service.profile.json").write_text(
            json.dumps(
                {
                    "markets": hk_markets,
                    "config_authoring": {
                        "source": "yaml",
                        "config_yaml": str(shared_yaml),
                        "markets": hk_markets,
                    },
                }
            ),
            encoding="utf-8",
        )
        for install_cli in (True, False):
            with pytest.raises(OptionalSdkSelectionError, match=r"markets\.hk must be an object"):
                resolve_install_effective_sdk_selection(
                    prefix=p_hk,
                    effective_release_root=rel_hk,
                    install_cli=install_cli,
                    environ={"OM_RUNTIME_ROOT": str(rt_hk)} if install_cli else {},
                    user_home=iso_home,
                )
        with pytest.raises(service_upgrade.ServiceTransitionError, match=r"markets\.hk must be an object") as exc_hk:
            service_upgrade._resolve_upgrade_optional_sdks(
                runtime_root=rt_hk,
                previous_dir=prev,
                profile=None,
            )
        assert exc_hk.value.status == "optional_sdk_selection_blocked"

    # 3. No-profile scope -> strictly rejected across all 3 entries
    p_none = tmp_path / "p_no_profile_bad_hk"
    rel_none = p_none / "releases" / "4.6.126"
    rt_none = p_none / "runtime"
    rel_none.mkdir(parents=True)
    rt_none.mkdir(parents=True)
    shutil.copyfile(shared_yaml, rt_none / "config.yaml")
    for install_cli in (True, False):
        with pytest.raises(OptionalSdkSelectionError, match=r"markets\.hk must be an object"):
            resolve_install_effective_sdk_selection(
                prefix=p_none,
                effective_release_root=rel_none,
                install_cli=install_cli,
                environ={"OM_RUNTIME_ROOT": str(rt_none)} if install_cli else {},
                user_home=iso_home,
            )
    with pytest.raises(service_upgrade.ServiceTransitionError, match=r"markets\.hk must be an object") as exc_none:
        service_upgrade._resolve_upgrade_optional_sdks(
            runtime_root=rt_none,
            previous_dir=prev,
            profile={},
        )
    assert exc_none.value.status == "optional_sdk_selection_blocked"

    # 4. Symmetric HK-only profile with us: bad succeeds; US-included / no-profile rejects
    shared_bad_us = tmp_path / "shared_bad_us.yaml"
    shared_bad_us.write_text(
        "accounts:\n  f1:\n    type: futu\nmarkets:\n  us: bad\n  hk:\n    accounts: [f1]\n    symbols: ['0700.HK']\n",
        encoding="utf-8",
    )
    p_hk_only = tmp_path / "p_hk_only"
    rel_hk_only = p_hk_only / "releases" / "4.6.126"
    rt_hk_only = p_hk_only / "runtime"
    rel_hk_only.mkdir(parents=True)
    rt_hk_only.mkdir(parents=True)
    (rt_hk_only / "service.profile.json").write_text(
        json.dumps(
            {
                "markets": ["hk"],
                "config_authoring": {"source": "yaml", "config_yaml": str(shared_bad_us), "markets": ["hk"]},
            }
        ),
        encoding="utf-8",
    )
    sel_hk = service_upgrade._resolve_upgrade_optional_sdks(runtime_root=rt_hk_only, previous_dir=prev, profile=None)
    assert sel_hk["include_longbridge"] is False and sel_hk["include_feishu"] is False
    with pytest.raises(OptionalSdkSelectionError, match=r"markets\.us must be an object"):
        resolve_optional_sdk_selection(
            runtime_root=rt_hk_only,
            profile={
                "markets": ["us", "hk"],
                "config_authoring": {"source": "yaml", "config_yaml": str(shared_bad_us), "markets": ["us", "hk"]},
            },
        )


def test_wu4_bidirectional_old_and_new_schema3_layouts_validate_independently(tmp_path: Path) -> None:
    """WU-4: Both old schema-3 layout (src/application/plugins/{pm,feishu,wechat}) and new WU-4
    schema-3 layout (src/adapters/{pm,feishu,wechat}) classify as v3_builtin and validate through
    each target release's own isolated interpreter (-I -B): strict default allow_extra_optional_sdks=False
    on forward upgrade matching real test-env SDKs, and allow_extra_optional_sdks=True on rollback.
    Corrupt releases missing plugin_runtime.py are rejected with exact modern-marker reason and path.
    """
    from src.application.plugin_runtime import classify_release_generation

    def _populate_minimal_v3_release(root: Path, *, version: str, legacy_plugin_tree: bool) -> None:
        (root / "src/application").mkdir(parents=True, exist_ok=True)
        (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        (root / "src/__init__.py").write_text("", encoding="utf-8")
        (root / "src/application/__init__.py").write_text("", encoding="utf-8")
        (root / "requirements").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "requirements/longbridge.txt", root / "requirements/longbridge.txt")
        pr_text = (REPO_ROOT / "src/application/plugin_runtime.py").read_text(encoding="utf-8")
        if legacy_plugin_tree:
            pr_text = (
                pr_text.replace('"module": "src.adapters.pm"', '"module": "src.application.plugins.pm"')
                .replace('"module": "src.adapters.feishu"', '"module": "src.application.plugins.feishu"')
                .replace('"module": "src.adapters.wechat"', '"module": "src.application.plugins.wechat"')
            )
            pkg_base = root / "src/application/plugins"
            (pkg_base / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
            (pkg_base / "__init__.py").write_text("", encoding="utf-8")
        else:
            pkg_base = root / "src/adapters"
        (root / "src/application/plugin_runtime.py").write_text(pr_text, encoding="utf-8")

        # Shared adapter/domain stubs matching validate_plugin_import expectations
        for rel, body in (
            ("domain/__init__.py", ""),
            ("domain/domain/__init__.py", ""),
            (
                "domain/domain/position_advice/__init__.py",
                "def evaluate_close_advice(*a, **kw): return {}\n"
                "def format_close_advice_reason(*a, **kw): return ''\n",
            ),
            ("src/adapters/__init__.py", ""),
            ("src/adapters/futu/__init__.py", ""),
            (
                "src/adapters/futu/market_opend/__init__.py",
                "class OpenDMarketDataProvider: pass\n"
                "class OpenDMarketQuoteAdapter: pass\n"
                "class OpenDOptionChainAdapter: pass\n",
            ),
            ("src/adapters/futu/market_opend/upgrade.py", "def run_upgrade(*a, **kw): return {}\n"),
            (
                "src/adapters/futu/broker_futu/__init__.py",
                "def resolve_portfolio_provider(*a, **kw): return None\n"
                "def build_ready_broker_gateway(*a, **kw): return None\n",
            ),
            (
                "src/adapters/longbridge/__init__.py",
                "from .gateway import LongbridgeGateway\n"
                "def resolve_portfolio_provider(*a, **kw): return None\n",
            ),
            ("src/adapters/longbridge/gateway.py", "class LongbridgeGateway: pass\n"),
            ("src/adapters/longbridge/portfolio_context.py", "def fetch_longbridge_portfolio_context(*a, **kw): return {}\n"),
        ):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        for rel, body in (
            ("pm/__init__.py", "from .client import PortfolioManagementClient\n"),
            ("pm/client.py", "class PortfolioManagementClient: pass\n"),
            ("feishu/__init__.py", ""),
            ("feishu/bot.py", "def send_message(*a, **kw): return {}\n"),
            ("feishu/ws_client.py", "def start_feishu_ws_client(*a, **kw): return None\n"),
            ("wechat/__init__.py", ""),
            ("wechat/ilink_client.py", "class WechatClawbotClient: pass\n"),
        ):
            p = pkg_base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        # Point release's .venv at active test venv (read-only symlink)
        (root / ".venv").symlink_to(_active_test_venv_dir(), target_is_directory=True)

    old_v3 = tmp_path / "releases" / "4.6.130"
    new_v3 = tmp_path / "releases" / "4.6.131"
    _populate_minimal_v3_release(old_v3, version="4.6.130", legacy_plugin_tree=True)
    _populate_minimal_v3_release(new_v3, version="4.6.131", legacy_plugin_tree=False)

    # 1) Both directions classify strictly as v3_builtin
    assert classify_release_generation(old_v3)[:2] == ("v3_builtin", 3)
    assert classify_release_generation(new_v3)[:2] == ("v3_builtin", 3)
    service_upgrade._validate_v3_upgrade_target_generation(old_v3)
    service_upgrade._validate_v3_upgrade_target_generation(new_v3)

    # 2a) Forward upgrade (old v3 -> WU-4 v3): default strict allow_extra_optional_sdks=False
    #     with SDK selection matching the real target release interpreter (no weakening or skip).
    probe_proc = subprocess.run(
        [
            str(new_v3 / ".venv/bin/python"),
            "-I",
            "-B",
            "-c",
            (
                "import importlib.metadata as m, json\n"
                "def has(d):\n"
                "    try:\n"
                "        m.distribution(d)\n"
                "        return True\n"
                "    except m.PackageNotFoundError:\n"
                "        return False\n"
                "print(json.dumps({'feishu': has('lark-oapi'), 'longbridge': has('longbridge')}))\n"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    target_sdks = json.loads(probe_proc.stdout)
    has_feishu_sdk = bool(target_sdks["feishu"])
    has_longbridge_sdk = bool(target_sdks["longbridge"])
    ops_fwd: list[dict] = []
    service_upgrade._validate_builtin_and_sdk_runtime(
        target_dir=new_v3,
        include_feishu=has_feishu_sdk,
        include_longbridge=has_longbridge_sdk,
        run_cmd=subprocess.run,
        operations=ops_fwd,
    )
    assert ops_fwd and ops_fwd[-1]["ok"] is True, ("upgrade_to_wu4", ops_fwd)
    assert ops_fwd[-1]["command"][0] == str(new_v3 / ".venv/bin/python")
    assert ops_fwd[-1]["command"][1:3] == ["-I", "-B"]
    assert ops_fwd[-1]["command"][6:9] == [
        json.dumps(has_feishu_sdk),
        json.dumps(has_longbridge_sdk),
        "false",
    ]
    if has_feishu_sdk:
        with pytest.raises(RuntimeError, match="lark-oapi unexpectedly installed"):
            service_upgrade._validate_builtin_and_sdk_runtime(
                target_dir=new_v3,
                include_feishu=False,
                include_longbridge=has_longbridge_sdk,
                run_cmd=subprocess.run,
                operations=[],
            )

    # 2b) Rollback (WU-4 v3 -> old v3): separate allow_extra_optional_sdks=True semantics
    #     permitting legally pre-installed optional SDKs while enforcing all 7 old-layout built-ins.
    ops_rb: list[dict] = []
    service_upgrade._validate_builtin_and_sdk_runtime(
        target_dir=old_v3,
        include_feishu=False,
        include_longbridge=False,
        run_cmd=subprocess.run,
        operations=ops_rb,
        allow_extra_optional_sdks=True,
    )
    assert ops_rb and ops_rb[-1]["ok"] is True, ("rollback_to_old_v3", ops_rb)
    assert ops_rb[-1]["command"][0] == str(old_v3 / ".venv/bin/python")
    assert ops_rb[-1]["command"][1:3] == ["-I", "-B"]
    assert ops_rb[-1]["command"][6:9] == ["false", "false", "true"]

    # 3) Corrupt release rejection with legacy_builtin positive control:
    #    First prove a standalone top-level evaluate_close_advice without markers classifies as legacy_builtin;
    #    then add each single marker independently and assert rejection cites the modern-marker reason and exact marker.
    standalone_legacy_close_advice = (
        "def evaluate_close_advice(inp):\n"
        "    return {'recommendation': 'hold'}\n"
    )
    legacy_ctrl = tmp_path / "releases" / "legacy_positive_control"
    (legacy_ctrl / "domain/domain").mkdir(parents=True)
    (legacy_ctrl / "domain/domain/close_advice.py").write_text(
        standalone_legacy_close_advice,
        encoding="utf-8",
    )
    assert classify_release_generation(legacy_ctrl) == ("legacy_builtin", None, {})

    for marker in ("src/application/plugins", "src/adapters"):
        corrupt = tmp_path / "releases" / f"corrupt_{marker.replace('/', '_')}"
        (corrupt / "domain/domain").mkdir(parents=True)
        (corrupt / "domain/domain/close_advice.py").write_text(
            standalone_legacy_close_advice,
            encoding="utf-8",
        )
        (corrupt / marker).mkdir(parents=True)
        with pytest.raises(ValueError) as exc_info:
            classify_release_generation(corrupt)
        err_msg = str(exc_info.value)
        assert "missing src/application/plugin_runtime.py" in err_msg, err_msg
        assert "containing plugin-era/modern capability markers:" in err_msg, err_msg
        assert err_msg.endswith(f": {marker}"), err_msg
        assert "cannot determine release generation" not in err_msg, err_msg
