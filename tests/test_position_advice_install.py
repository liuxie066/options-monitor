"""Offline installer fixtures verify --with-position-advice compatibility no-op and legacy source support."""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from tests.test_install_script import _installer_env, _run_installer
from tests.test_uv_install import INSTALL_SH, TAG, _mock_uv_env


def _advice_installer_env(tmp_path: Path, *, legacy_package: bool = False):
    env = _installer_env(tmp_path)
    env["FAKE_DEV_INSTALL_LOG"] = str(tmp_path / "pm-install.log")
    env["FAKE_ADVICE_INSTALL_LOG"] = str(tmp_path / "advice-install.log")
    tools = tmp_path / "fake-bin"
    git = tools / "git"
    if legacy_package:
        git.write_text(git.read_text() + '''
mkdir -p "$dest/plugins/position-advice"
printf '[project]\\nname = "om-position-advice-plugin"\\nversion = "0.1.0"\\n' > "$dest/plugins/position-advice/pyproject.toml"
printf 'target advice package\\n' > "$dest/plugins/position-advice/package-fixture"
printf './plugins/position-advice\\n' >> "$dest/requirements/dev.txt"
''')
    for name in ("python3", "python3.12"):
        python = tools / name
        text = python.read_text()
        needle = 'if [[ "$*" == *"/requirements/dev.txt"* ]]; then\n'
        text = text.replace(needle, '''if [[ "$*" == *"./plugins/position-advice"* || "$*" == *"/requirements/dev.txt"* ]]; then
  [[ "${FAKE_ADVICE_INSTALL_FAIL:-0}" != "1" ]] || exit 44
  if [[ -f ./plugins/position-advice/package-fixture ]]; then
    cat ./plugins/position-advice/package-fixture > "${FAKE_ADVICE_INSTALL_LOG:?}" || exit 34
  fi
fi
''' + needle)
        python.write_text(text)
    return env


def test_with_position_advice_is_retired_in_default_and_source_modes(tmp_path):
    env = _advice_installer_env(tmp_path, legacy_package=False)
    result = _run_installer(tmp_path, "--with-position-advice", env=env)
    assert result.returncode != 0
    assert "--with-position-advice" in (result.stderr + result.stdout)
    assert not (tmp_path / "apps/options-monitor/current").exists()

    prefix_uv = tmp_path / "apps/options-monitor-uv"
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    uv_check = subprocess.run(
        ["bash", str(script), "--version", "v9.9.9", "--prefix", str(prefix_uv), "--with-position-advice"],
        env=env, text=True, capture_output=True,
    )
    assert uv_check.returncode != 0
    assert "--with-position-advice" in (uv_check.stderr + uv_check.stdout)
    assert not prefix_uv.exists()


def test_help_omits_retired_noop_flags_and_documents_optional_sdks():
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    out = subprocess.run(["bash", str(script), "--help"], text=True, capture_output=True, check=True).stdout
    assert "--with-feishu" in out
    assert "--with-broker-longbridge" in out
    for retired in ("--with-wechat", "--with-broker-futu", "--with-position-advice"):
        assert retired not in out


def _install_sh_functions_prefix() -> str:
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    text = script.read_text(encoding="utf-8")
    # Load function definitions only (stop before top-level argument parsing).
    marker = '\nwhile [ "$#" -gt 0 ]; do'
    assert marker in text
    return text[: text.index(marker)]


def test_cross_boundary_unmanaged_install_guard_blocks_pre_builtin_and_allows_fresh_or_same_generation(tmp_path):
    """R2 #1: same-prefix unmanaged cross-boundary install blocks before switching current; fresh & same-generation pass."""
    import hashlib
    import os
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    real_runtime_py = (repo_root / "src/application/plugin_runtime.py").read_text(encoding="utf-8")
    prefix = tmp_path / "apps/options-monitor"
    releases = prefix / "releases"
    staged_v2 = tmp_path / "staged_v2"
    (staged_v2 / "src/application").mkdir(parents=True)
    (staged_v2 / "src/application/plugin_runtime.py").write_text(real_runtime_py, encoding="utf-8")

    fn_prefix = _install_sh_functions_prefix()

    def _run_guard() -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            TEST_PREFIX=str(prefix),
            TEST_STAGED=str(staged_v2),
            TEST_PYTHON=sys.executable,
            TEST_TAG="v4.6.123",
        )
        cmd = (
            fn_prefix
            + '\nPREFIX="$TEST_PREFIX"; CURRENT_LINK="$PREFIX/current"; PYTHON_BIN="$TEST_PYTHON"; '
            'TAG="$TEST_TAG"; guard_cross_boundary_upgrade "$TEST_STAGED"\n'
        )
        return subprocess.run(["/bin/bash", "-c", cmd], env=env, capture_output=True, text=True)

    # 1. Fresh install (no current symlink) -> allowed
    fresh = _run_guard()
    assert fresh.returncode == 0, fresh.stderr

    # 2. Existing pre-builtin external-plugin release -> blocked before switch, current preserved
    old_ext = releases / "v4.6.122"
    (old_ext / "plugins/position-advice").mkdir(parents=True)
    (old_ext / "plugins/position-advice/pyproject.toml").write_text('[project]\nname = "om-position-advice-plugin"\n')
    current = prefix / "current"
    current.symlink_to(old_ext, target_is_directory=True)
    blocked_ext = _run_guard()
    assert blocked_ext.returncode != 0
    assert "cross-boundary upgrade" in blocked_ext.stderr
    assert "cd <abs-new-release-dir> && ./om update apply" in blocked_ext.stderr
    assert "--no-install-cli" in blocked_ext.stderr
    assert "cd <abs-new-prefix>/current && export OM_RUNTIME_ROOT=" in blocked_ext.stderr
    assert current.resolve() == old_ext.resolve()

    # 3. Existing legacy pre-plugin builtin release -> blocked before switch
    old_legacy = releases / "v4.5.0"
    (old_legacy / "domain/domain").mkdir(parents=True)
    (old_legacy / "domain/domain/close_advice.py").write_text("# legacy builtin\n")
    current.unlink()
    current.symlink_to(old_legacy, target_is_directory=True)
    blocked_legacy = _run_guard()
    assert blocked_legacy.returncode != 0
    assert "cross-boundary upgrade" in blocked_legacy.stderr
    assert current.resolve() == old_legacy.resolve()

    # 4. Same-generation builtin v2 -> builtin v2 -> allowed!
    same_v2 = releases / "v4.6.122-v2"
    (same_v2 / "src/application").mkdir(parents=True)
    (same_v2 / "src/application/plugin_runtime.py").write_text(real_runtime_py, encoding="utf-8")
    current.unlink()
    current.symlink_to(same_v2, target_is_directory=True)
    same_gen = _run_guard()
    assert same_gen.returncode == 0, same_gen.stderr

    # 5. Same-generation release with legacy group-query-bot plugin residue -> blocked!
    identity = hashlib.sha256(str(same_v2.resolve()).encode()).hexdigest()[:24]
    gq_dir = releases / ".om-plugins" / identity / "group-query-bot"
    gq_dir.mkdir(parents=True)
    blocked_gq = _run_guard()
    assert blocked_gq.returncode != 0
    assert "group_query_manual_review_required" in blocked_gq.stderr
    assert current.resolve() == same_v2.resolve()


    # 6. Space-containing current symlink path must be shell-quoted as ONE single --repo-root argument (R5 #2)
    import re
    import shlex

    space_prefix = tmp_path / "apps with spaces" / "options monitor"
    space_old = space_prefix / "releases" / "v4.6.122"
    (space_old / "plugins/position-advice").mkdir(parents=True)
    (space_old / "plugins/position-advice/pyproject.toml").write_text('[project]\nname = "om-position-advice-plugin"\n')
    space_current = space_prefix / "current"
    space_current.symlink_to(space_old, target_is_directory=True)
    env_space = dict(
        os.environ,
        TEST_PREFIX=str(space_prefix),
        TEST_STAGED=str(staged_v2),
        TEST_PYTHON=sys.executable,
        TEST_TAG="v4.6.123",
    )
    cmd_space = (
        fn_prefix
        + '\nPREFIX="$TEST_PREFIX"; CURRENT_LINK="$PREFIX/current"; PYTHON_BIN="$TEST_PYTHON"; '
        'TAG="$TEST_TAG"; guard_cross_boundary_upgrade "$TEST_STAGED"\n'
    )
    blocked_space = subprocess.run(["/bin/bash", "-c", cmd_space], env=env_space, capture_output=True, text=True)
    assert blocked_space.returncode != 0
    m = re.search(
        r"(cd <abs-new-release-dir> && \./om update apply --repo-root .+ --runtime-root <abs-runtime-root> --target-version 4\.6\.123)",
        blocked_space.stderr,
    )
    assert m is not None, blocked_space.stderr
    emitted_apply = m.group(1).split(" && ", 1)[1]
    tokens = shlex.split(emitted_apply)
    repo_root_idx = tokens.index("--repo-root")
    assert tokens[repo_root_idx + 1] == str(space_current), tokens
    assert tokens[repo_root_idx + 2] == "--runtime-root", tokens
    assert space_current.resolve() == space_old.resolve()

    # Also verify bash actually passes the quoted space path as ONE single argv element to ./om
    fake_new_dir = tmp_path / "fake new release"
    fake_new_dir.mkdir()
    fake_om = fake_new_dir / "om"
    fake_om.write_text(
        f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_om.chmod(0o755)
    concrete_apply = (
        m.group(1)
        .replace("<abs-new-release-dir>", shlex.quote(str(fake_new_dir)))
        .replace("<abs-runtime-root>", shlex.quote(str(tmp_path / "iso runtime")))
    )
    exec_space = subprocess.run(["/bin/bash", "-c", concrete_apply], capture_output=True, text=True)
    assert exec_space.returncode == 0, exec_space.stdout + exec_space.stderr
    import json

    argv_seen = json.loads(exec_space.stdout.strip())
    assert argv_seen[argv_seen.index("--repo-root") + 1] == str(space_current), argv_seen
    assert argv_seen[argv_seen.index("--repo-root") + 2] == "--runtime-root", argv_seen


def test_parallel_separate_prefix_with_no_install_cli_preserves_old_wrapper_and_runtime_root(tmp_path):
    """R3 #1 & R5 #1: Isolated HOME with existing managed wrapper & runtime-root record stays intact under --prefix + --no-install-cli."""
    env = _advice_installer_env(tmp_path, legacy_package=False)
    old_prefix = tmp_path / "apps/options-monitor"
    first = _run_installer(tmp_path, "--prefix", str(old_prefix), env=env)
    assert first.returncode == 0, first.stdout + first.stderr

    home = tmp_path / "home"
    wrapper = home / ".local/bin/om"
    wrapper_before = wrapper.read_text(encoding="utf-8")
    assert f"target-prefix: {old_prefix}" in wrapper_before

    old_runtime_root = tmp_path / "old-runtime"
    old_runtime_root.mkdir()
    runtime_record = home / ".config/options-monitor/runtime-root"
    runtime_record.parent.mkdir(parents=True, exist_ok=True)
    runtime_record.write_text(str(old_runtime_root) + "\n", encoding="utf-8")
    record_before = runtime_record.read_bytes()

    new_prefix = tmp_path / "apps/options-monitor-v2"
    parallel = _run_installer(
        tmp_path, "--prefix", str(new_prefix), "--no-install-cli", env=env,
    )
    assert parallel.returncode == 0, parallel.stdout + parallel.stderr
    assert (new_prefix / "current/om").is_file()
    # Shared $HOME/.local/bin/om wrapper and user runtime-root record remain untouched!
    assert wrapper.read_text(encoding="utf-8") == wrapper_before
    assert runtime_record.read_bytes() == record_before
    expected_next = (
        f"cd '{new_prefix / 'current'}' && export OM_RUNTIME_ROOT='{new_prefix / 'runtime'}' && ./om"
    )
    assert expected_next in parallel.stdout
    assert f"'{new_prefix / 'current' / 'om'}'" not in parallel.stdout
    assert "./om help" in parallel.stdout
    assert "./om --schema" in parallel.stdout
    assert "./om bot --help" in parallel.stdout
    assert "：om help" not in parallel.stdout
    assert "：om --schema" not in parallel.stdout
    assert "：om bot --help" not in parallel.stdout


def test_r4_cwd_with_old_src_loads_new_cli_only_after_cd_for_source_and_pure_uv_paths(tmp_path):
    """R4 #1: From a cwd containing old src/, both source & pure uv paths must cd into the new release before ./om; assert actual loaded CLI module source."""
    import os
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    real_om = (repo_root / "om").read_bytes()
    real_py_runtime = (repo_root / "scripts" / "python_runtime.sh").read_bytes()

    # Shared old cwd containing an old src/interfaces/cli/main.py
    old_cwd = tmp_path / "old-prefix" / "releases" / "v4.6.122"
    (old_cwd / "src" / "interfaces" / "cli").mkdir(parents=True)
    for pkg in ("src", "src/interfaces", "src/interfaces/cli"):
        (old_cwd / pkg / "__init__.py").write_text("", encoding="utf-8")
    old_main = old_cwd / "src" / "interfaces" / "cli" / "main.py"
    old_main.write_text(
        "import json, sys\nprint(json.dumps({'loaded': __file__, 'origin': 'old', 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    old_current = tmp_path / "old-prefix" / "current"
    old_current.symlink_to(old_cwd, target_is_directory=True)
    old_runtime = tmp_path / "old-runtime"
    old_runtime.mkdir()

    def _assert_loaded_module(proc: subprocess.CompletedProcess[str], expected_main: Path, expected_origin: str) -> None:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert Path(payload["loaded"]).resolve() == expected_main.resolve(), payload
        assert payload["origin"] == expected_origin, payload
        # Also confirm PYTHONVERBOSE=1 traced the exact module source file on stderr.
        assert str(expected_main.resolve()) in proc.stderr or str(expected_main) in proc.stderr

    import json

    # --- Path A: Source release layout with REAL ./om launcher ---
    src_new = tmp_path / "new-source-release"
    (src_new / "scripts").mkdir(parents=True)
    (src_new / "src" / "interfaces" / "cli").mkdir(parents=True)
    for pkg in ("src", "src/interfaces", "src/interfaces/cli"):
        (src_new / pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_new / "om").write_bytes(real_om)
    (src_new / "om").chmod(0o755)
    (src_new / "scripts" / "python_runtime.sh").write_bytes(real_py_runtime)
    src_new_main = src_new / "src" / "interfaces" / "cli" / "main.py"
    src_new_main.write_text(
        "import json, sys\nprint(json.dumps({'loaded': __file__, 'origin': 'new_source', 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    env_src = dict(os.environ, OM_PYTHON=sys.executable, PYTHONVERBOSE="1")
    env_src.pop("PYTHONPATH", None)

    # Without cd (invoking absolute new om from old_cwd): Python resolves cwd/src first -> loads OLD main!
    bad_src = subprocess.run(
        [str(src_new / "om"), "update", "apply", "--repo-root", str(old_current), "--runtime-root", str(old_runtime)],
        cwd=old_cwd, env=env_src, capture_output=True, text=True,
    )
    _assert_loaded_module(bad_src, old_main, "old")

    # Following R4 guidance (cd into verified new release, pass absolute old current symlink & runtime root): loads NEW main!
    good_src = subprocess.run(
        ["/bin/bash", "-c", f'cd "{src_new}" && ./om update apply --repo-root "{old_current}" --runtime-root "{old_runtime}"'],
        cwd=old_cwd, env=env_src, capture_output=True, text=True,
    )
    _assert_loaded_module(good_src, src_new_main, "new_source")
    assert old_current.is_symlink() and old_current.resolve() == old_cwd.resolve()

    # --- Path B: Pure uv parallel install (--prefix <new> --no-install-cli) with REAL ./om launcher ---
    import hashlib
    import tarfile

    uv_tree = tmp_path / "uv-archive-tree"
    (uv_tree / "src" / "application" / "bot").mkdir(parents=True)
    (uv_tree / "src" / "interfaces" / "cli").mkdir(parents=True)
    (uv_tree / "scripts").mkdir(parents=True)
    (uv_tree / "requirements").mkdir(parents=True)
    (uv_tree / "constraints").mkdir(parents=True)
    for pkg in ("src", "src/application", "src/application/bot", "src/interfaces", "src/interfaces/cli"):
        (uv_tree / pkg / "__init__.py").write_text("", encoding="utf-8")
    (uv_tree / "src" / "application" / "bot" / "host_store.py").write_text("OK = True\n", encoding="utf-8")
    (uv_tree / "src" / "application" / "bot" / "runtime.py").write_text("OK = True\n", encoding="utf-8")
    (uv_tree / "src" / "interfaces" / "cli" / "main.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'loaded': __file__, 'origin': 'new_uv', 'runtime_root': os.environ.get('OM_RUNTIME_ROOT'), 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    (uv_tree / "VERSION").write_text(f"{TAG.removeprefix('v')}\n", encoding="utf-8")
    (uv_tree / "SKILL.md").write_text("# OM Skill\n", encoding="utf-8")
    (uv_tree / "requirements.txt").write_text("", encoding="utf-8")
    (uv_tree / "constraints.txt").write_text("", encoding="utf-8")
    (uv_tree / "requirements" / "server.txt").write_text("", encoding="utf-8")
    (uv_tree / "requirements" / "feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (uv_tree / "requirements" / "longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (uv_tree / "constraints" / "server.txt").write_text("", encoding="utf-8")
    (uv_tree / "src" / "application" / "plugin_runtime.py").write_text(
        'PLUGIN_CATALOG_SCHEMA_VERSION = 3\n'
        'PLUGIN_CATALOG = {"schema_version": 3, "plugins": {\n'
        '    "pm": {"delivery": "builtin", "distribution": "om-pm-plugin", "module": "src.application.plugins.pm"},\n'
        '    "position-advice": {"delivery": "builtin", "distribution": "om-position-advice-plugin", "module": "src.application.plugins.position_advice"},\n'
        '    "feishu": {"delivery": "builtin", "distribution": "om-feishu-plugin", "module": "src.application.plugins.feishu"},\n'
        '    "wechat": {"delivery": "builtin", "distribution": "om-wechat-plugin", "module": "src.application.plugins.wechat"},\n'
        '    "market-opend": {"delivery": "builtin", "distribution": "om-market-opend-plugin", "module": "src.application.plugins.market_opend"},\n'
        '    "broker-futu": {"delivery": "builtin", "distribution": "om-broker-futu-plugin", "module": "src.application.plugins.broker_futu"},\n'
        '    "broker-longbridge": {"delivery": "builtin", "distribution": "om-broker-longbridge-plugin", "module": "src.application.plugins.broker_longbridge"},\n'
        '}}\n'
        'PLUGINS = PLUGIN_CATALOG["plugins"]\n'
        'def builtin_plugin_available(plugin_id, *, repo_root=None): return True\n'
        'def detect_retired_plugin_distributions(): return []\n'
        'def validate_plugin_import(plugin_id, *, require_optional_sdk=True): return None\n'
        'def validate_feishu_sdk(): return None\n'
        'def validate_longbridge_sdk(*, repo_root=None): return None\n',
        encoding="utf-8",
    )
    (uv_tree / "src" / "application" / "optional_sdk_selection.py").write_text(
        'class OptionalSdkSelectionError(ValueError): pass\n'
        'def resolve_install_effective_sdk_selection(**kw): return {"include_feishu": False, "include_longbridge": False}\n',
        encoding="utf-8",
    )
    (uv_tree / "om").write_bytes(real_om)
    (uv_tree / "om").chmod(0o755)
    (uv_tree / "scripts" / "python_runtime.sh").write_bytes(real_py_runtime)
    (uv_tree / "scripts" / "python_runtime.sh").chmod(0o755)
    archive = tmp_path / f"options-monitor-{TAG}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for p in sorted(uv_tree.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=p.relative_to(uv_tree).as_posix(), recursive=False)
    raw = archive.read_bytes()
    sha, size = hashlib.sha256(raw).hexdigest(), len(raw)

    uv_env_root = tmp_path / "uv-env"
    uv_env_root.mkdir(parents=True)
    uv_env, home, _, _ = _mock_uv_env(uv_env_root, archive, archive_sha=sha, archive_size=size)
    # Seed isolated HOME with existing old managed wrapper & user runtime-root record
    old_wrapper = home / ".local" / "bin" / "om"
    old_wrapper.parent.mkdir(parents=True, exist_ok=True)
    old_wrapper_text = f"#!/usr/bin/env bash\n# options-monitor managed wrapper\n# target-prefix: {tmp_path / 'old-prefix'}\nexec '{old_current}/om' \"$@\"\n"
    old_wrapper.write_text(old_wrapper_text, encoding="utf-8")
    old_wrapper.chmod(0o755)
    rt_record = home / ".config" / "options-monitor" / "runtime-root"
    rt_record.parent.mkdir(parents=True, exist_ok=True)
    rt_record.write_text(str(old_runtime) + "\n", encoding="utf-8")

    uv_prefix = tmp_path / "new-uv-prefix"
    uv_install = subprocess.run(
        ["bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(uv_prefix), "--no-install-cli"],
        cwd=old_cwd, env=uv_env, capture_output=True, text=True,
    )
    assert uv_install.returncode == 0, uv_install.stdout + uv_install.stderr
    assert old_wrapper.read_text(encoding="utf-8") == old_wrapper_text
    assert rt_record.read_text(encoding="utf-8") == str(old_runtime) + "\n"
    uv_new_main = (uv_prefix / "current" / "src" / "interfaces" / "cli" / "main.py").resolve()
    assert uv_new_main.is_file()

    env_uv_run = dict(os.environ, HOME=str(home), OM_PYTHON=sys.executable, PYTHONVERBOSE="1")
    env_uv_run.pop("PYTHONPATH", None)
    iso_rt = tmp_path / "isolated-uv-runtime"
    iso_rt.mkdir()

    # Without cd from old_cwd: loads OLD main!
    bad_uv = subprocess.run(
        [str(uv_prefix / "current" / "om"), "--version"],
        cwd=old_cwd, env=env_uv_run, capture_output=True, text=True,
    )
    _assert_loaded_module(bad_uv, old_main, "old")

    # Following R4 pure uv guidance (cd <abs-new-prefix>/current && OM_RUNTIME_ROOT=<iso> ./om): loads NEW uv main!
    good_uv = subprocess.run(
        ["/bin/bash", "-c", f'cd "{uv_prefix / "current"}" && OM_RUNTIME_ROOT="{iso_rt}" ./om --version'],
        cwd=old_cwd, env=env_uv_run, capture_output=True, text=True,
    )
    _assert_loaded_module(good_uv, uv_new_main, "new_uv")
    assert json.loads(good_uv.stdout.strip().splitlines()[-1])["runtime_root"] == str(iso_rt)
    assert old_wrapper.read_text(encoding="utf-8") == old_wrapper_text
    assert rt_record.read_text(encoding="utf-8") == str(old_runtime) + "\n"


def test_r5_execute_actual_printed_no_install_cli_guidance_from_old_src_cwd(tmp_path):
    """R5 #1: Execute the exact --no-install-cli next-steps & help commands printed by install.sh directly from old src/ cwd."""
    import hashlib
    import json
    import os
    import re
    import sys
    import tarfile

    repo_root = Path(__file__).resolve().parents[1]
    real_om = (repo_root / "om").read_bytes()
    real_py_runtime = (repo_root / "scripts" / "python_runtime.sh").read_bytes()

    # Old working directory containing old src/interfaces/cli/main.py AND an old ./om
    old_prefix = tmp_path / "old-prefix"
    old_cwd = old_prefix / "releases" / "v4.6.122"
    (old_cwd / "src" / "interfaces" / "cli").mkdir(parents=True)
    for pkg in ("src", "src/interfaces", "src/interfaces/cli"):
        (old_cwd / pkg / "__init__.py").write_text("", encoding="utf-8")
    old_main = old_cwd / "src" / "interfaces" / "cli" / "main.py"
    old_main.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'loaded': __file__, 'origin': 'old', 'runtime_root': os.environ.get('OM_RUNTIME_ROOT'), 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    (old_cwd / "om").write_bytes(real_om)
    (old_cwd / "om").chmod(0o755)
    (old_cwd / "scripts").mkdir(parents=True)
    (old_cwd / "scripts" / "python_runtime.sh").write_bytes(real_py_runtime)
    old_current = old_prefix / "current"
    old_current.symlink_to(old_cwd, target_is_directory=True)

    old_runtime = tmp_path / "old-runtime"
    old_runtime.mkdir()
    old_cfg = old_runtime / "config.yaml"
    old_cfg.write_text("close_advice:\n  enabled: false\n", encoding="utf-8")
    old_cfg_before = old_cfg.read_bytes()

    # Build a synthetic uv release archive containing the REAL ./om launcher
    uv_tree = tmp_path / "uv-archive-r5"
    (uv_tree / "src" / "application" / "bot").mkdir(parents=True)
    (uv_tree / "src" / "interfaces" / "cli").mkdir(parents=True)
    (uv_tree / "scripts").mkdir(parents=True)
    (uv_tree / "requirements").mkdir(parents=True)
    (uv_tree / "constraints").mkdir(parents=True)
    for pkg in ("src", "src/application", "src/application/bot", "src/interfaces", "src/interfaces/cli"):
        (uv_tree / pkg / "__init__.py").write_text("", encoding="utf-8")
    (uv_tree / "src" / "application" / "bot" / "host_store.py").write_text("OK = True\n", encoding="utf-8")
    (uv_tree / "src" / "application" / "bot" / "runtime.py").write_text("OK = True\n", encoding="utf-8")
    (uv_tree / "src" / "interfaces" / "cli" / "main.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'loaded': __file__, 'origin': 'new_uv_r5', 'runtime_root': os.environ.get('OM_RUNTIME_ROOT'), 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    (uv_tree / "VERSION").write_text(f"{TAG.removeprefix('v')}\n", encoding="utf-8")
    (uv_tree / "SKILL.md").write_text("# OM Skill\n", encoding="utf-8")
    (uv_tree / "requirements.txt").write_text("", encoding="utf-8")
    (uv_tree / "constraints.txt").write_text("", encoding="utf-8")
    (uv_tree / "requirements" / "server.txt").write_text("", encoding="utf-8")
    (uv_tree / "requirements" / "feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (uv_tree / "requirements" / "longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (uv_tree / "constraints" / "server.txt").write_text("", encoding="utf-8")
    (uv_tree / "src" / "application" / "plugin_runtime.py").write_text(
        'PLUGIN_CATALOG_SCHEMA_VERSION = 3\n'
        'PLUGIN_CATALOG = {"schema_version": 3, "plugins": {\n'
        '    "pm": {"delivery": "builtin", "distribution": "om-pm-plugin", "module": "src.application.plugins.pm"},\n'
        '    "position-advice": {"delivery": "builtin", "distribution": "om-position-advice-plugin", "module": "src.application.plugins.position_advice"},\n'
        '    "feishu": {"delivery": "builtin", "distribution": "om-feishu-plugin", "module": "src.application.plugins.feishu"},\n'
        '    "wechat": {"delivery": "builtin", "distribution": "om-wechat-plugin", "module": "src.application.plugins.wechat"},\n'
        '    "market-opend": {"delivery": "builtin", "distribution": "om-market-opend-plugin", "module": "src.application.plugins.market_opend"},\n'
        '    "broker-futu": {"delivery": "builtin", "distribution": "om-broker-futu-plugin", "module": "src.application.plugins.broker_futu"},\n'
        '    "broker-longbridge": {"delivery": "builtin", "distribution": "om-broker-longbridge-plugin", "module": "src.application.plugins.broker_longbridge"},\n'
        '}}\n'
        'PLUGINS = PLUGIN_CATALOG["plugins"]\n'
        'def builtin_plugin_available(plugin_id, *, repo_root=None): return True\n'
        'def detect_retired_plugin_distributions(): return []\n'
        'def validate_plugin_import(plugin_id, *, require_optional_sdk=True): return None\n'
        'def validate_feishu_sdk(): return None\n'
        'def validate_longbridge_sdk(*, repo_root=None): return None\n',
        encoding="utf-8",
    )
    (uv_tree / "src" / "application" / "optional_sdk_selection.py").write_text(
        'class OptionalSdkSelectionError(ValueError): pass\n'
        'def resolve_install_effective_sdk_selection(**kw): return {"include_feishu": False, "include_longbridge": False}\n',
        encoding="utf-8",
    )
    (uv_tree / "om").write_bytes(real_om)
    (uv_tree / "om").chmod(0o755)
    (uv_tree / "scripts" / "python_runtime.sh").write_bytes(real_py_runtime)
    (uv_tree / "scripts" / "python_runtime.sh").chmod(0o755)
    archive = tmp_path / f"options-monitor-r5-{TAG}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for p in sorted(uv_tree.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=p.relative_to(uv_tree).as_posix(), recursive=False)
    raw = archive.read_bytes()
    sha, size = hashlib.sha256(raw).hexdigest(), len(raw)

    uv_env_root = tmp_path / "uv-env-r5"
    uv_env_root.mkdir(parents=True)
    uv_env, home, _, _ = _mock_uv_env(uv_env_root, archive, archive_sha=sha, archive_size=size)

    # Seed isolated HOME with an old managed wrapper (on PATH!) that records any accidental call
    old_wrapper_hit = tmp_path / "old-wrapper-hit.log"
    old_wrapper = home / ".local" / "bin" / "om"
    old_wrapper.parent.mkdir(parents=True, exist_ok=True)
    old_wrapper_text = (
        f"#!/usr/bin/env bash\n"
        f"# options-monitor managed wrapper\n"
        f"# target-prefix: {old_prefix}\n"
        f"echo \"OLD_WRAPPER_CALLED $*\" >> '{old_wrapper_hit}'\n"
        f"exec '{old_current}/om' \"$@\"\n"
    )
    old_wrapper.write_text(old_wrapper_text, encoding="utf-8")
    old_wrapper.chmod(0o755)
    rt_record = home / ".config" / "options-monitor" / "runtime-root"
    rt_record.parent.mkdir(parents=True, exist_ok=True)
    rt_record.write_text(str(old_runtime) + "\n", encoding="utf-8")

    # Install into a separate prefix (with spaces!) using --no-install-cli from old_cwd
    new_prefix = tmp_path / "new uv prefix"
    uv_install = subprocess.run(
        ["bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(new_prefix), "--no-install-cli"],
        cwd=old_cwd, env=uv_env, capture_output=True, text=True,
    )
    assert uv_install.returncode == 0, uv_install.stdout + uv_install.stderr

    # Extract the exact printed next-steps command and help commands from install.sh stdout
    stdout_lines = uv_install.stdout.splitlines()
    next_idx = next(i for i, line in enumerate(stdout_lines) if "下一步：运行 OM" in line)
    printed_run_cmd = stdout_lines[next_idx + 1].strip()
    printed_help_line = stdout_lines[next_idx + 2].strip()

    assert printed_run_cmd == (
        f"cd '{new_prefix / 'current'}' && export OM_RUNTIME_ROOT='{new_prefix / 'runtime'}' && ./om"
    ), printed_run_cmd
    # No bare `om help`, `om --schema`, or `om bot --help` in the --no-install-cli help line
    assert re.search(r"(?<!\./)\bom\s+(help|--schema|bot\b)", printed_help_line) is None, printed_help_line
    printed_help_cmds = re.findall(r"\./om(?:\s+--?[a-z-]+|\s+[a-z-]+)+", printed_help_line)
    assert printed_help_cmds == ["./om help", "./om --schema", "./om bot --help"], printed_help_cmds

    # Execute the EXACT printed run command + every printed help command in ONE shell directly from old_cwd,
    # with old $HOME/.local/bin FIRST on PATH so any bare `om` would immediately hit old_wrapper!
    new_uv_main = (new_prefix / "current" / "src" / "interfaces" / "cli" / "main.py").resolve()
    expected_rt = str((new_prefix / "runtime").resolve())
    exec_env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{home / '.local' / 'bin'}:{os.environ.get('PATH', '')}",
        OM_PYTHON=sys.executable,
        PYTHONVERBOSE="1",
    )
    exec_env.pop("PYTHONPATH", None)
    exec_env.pop("OM_RUNTIME_ROOT", None)

    full_printed_chain = " && ".join([printed_run_cmd, *printed_help_cmds])
    proc = subprocess.run(
        ["/bin/bash", "-c", full_printed_chain],
        cwd=old_cwd, env=exec_env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payloads = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(payloads) == 4, payloads
    assert [p["argv"] for p in payloads] == [[], ["help"], ["--schema"], ["bot", "--help"]]
    for p in payloads:
        assert Path(p["loaded"]).resolve() == new_uv_main, p
        assert p["origin"] == "new_uv_r5", p
        assert Path(p["runtime_root"]).resolve() == Path(expected_rt), p
    assert str(new_uv_main) in proc.stderr
    assert str(old_main.resolve()) not in proc.stderr

    # Old wrapper was never invoked and all old wrapper / runtime-root / config files stay unchanged
    assert not old_wrapper_hit.exists()
    assert old_wrapper.read_text(encoding="utf-8") == old_wrapper_text
    assert rt_record.read_text(encoding="utf-8") == str(old_runtime) + "\n"
    assert old_cfg.read_bytes() == old_cfg_before
    assert old_current.is_symlink() and old_current.resolve() == old_cwd.resolve()
