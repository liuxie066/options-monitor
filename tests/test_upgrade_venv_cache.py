"""Shared dependency cache retention and v3 optional SDK reuse, entirely offline."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import yaml

from src.application import service_cleanup as cleanup, service_upgrade as upgrade
from src.application.agent_tool_contracts import AgentToolError
from src.application.config_defaults import upgrade_keep_venvs
from src.application.config_yaml import build_yaml_runtime_config_file, resolve_yaml_runtime_config
from tests.test_config_yaml import REPO_ROOT, _minimal_yaml
from tests.test_pm_package_upgrade import OfflineRuntime, _upgrade, transition  # noqa: F401


def _write_pure_wheel(wheel_path: Path, dist: str, module: str, version: str) -> None:
    norm = dist.replace("-", "_")
    dist_info = f"{norm}-{version}.dist-info"
    records = []

    def add(zf: ZipFile, name: str, data: bytes) -> None:
        zf.writestr(name, data)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        records.append(f"{name},sha256={digest},{len(data)}")

    with ZipFile(wheel_path, "w", compression=ZIP_DEFLATED) as zf:
        add(zf, f"{module}/__init__.py", f"VERSION = {version!r}\n".encode("utf-8"))
        add(
            zf,
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\nRequires-Python: >=3.12\n".encode("utf-8"),
        )
        add(
            zf,
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))


def _venv(root: Path, number: int) -> Path:
    path = root / 'venvs' / f'{number:016x}'
    path.mkdir(parents=True)
    (path / 'payload').write_bytes(b'x' * number)
    os.utime(path, ns=(number * 1_000_000_000, number * 1_000_000_000))
    return path


@pytest.mark.parametrize('keep', [0, 1, 2, 9])
def test_cache_retains_current_plus_recent_noncurrent(tmp_path, keep):
    cache = tmp_path / '_cache'
    paths = [_venv(cache, number) for number in range(1, 7)]
    result = cleanup.cleanup_shared_venvs(cache_root=cache, current_venv=paths[0], keep_other_venvs=keep)
    kept = {paths[0], *list(reversed(paths[1:]))[:keep]}
    assert result['ok'], result
    assert {path for path in paths if path.exists()} == kept
    assert set(result['deleted_paths']) == {str(path) for path in paths if path not in kept}
    assert result['freed_bytes'] == sum(number for number, path in enumerate(paths, 1) if path not in kept)


def test_cache_preserves_rollback_reference_and_never_leaves_venvs(tmp_path):
    cache = tmp_path / '_cache'
    paths = [_venv(cache, number) for number in range(1, 6)]
    sentinels = [cache / 'git', tmp_path / 'releases', tmp_path / 'output_shared',
                 tmp_path / 'ledger', tmp_path / 'config', cache / 'venvs/not-a-hash',
                 cache / 'venvs/.1234567890abcdef.tmp.123']
    for path in sentinels:
        path.mkdir(parents=True, exist_ok=True)
        (path / 'sentinel').write_text('keep')
    (cache / 'venvs/aaaaaaaaaaaaaaaa').symlink_to(sentinels[0], target_is_directory=True)
    (cache / 'venvs/bbbbbbbbbbbbbbbb').write_text('not a directory')
    (paths[1] / 'outside').symlink_to(sentinels[0], target_is_directory=True)
    result = cleanup.cleanup_shared_venvs(cache_root=cache, current_venv=paths[0], keep_other_venvs=0,
                                         protected_venvs=(paths[2],))
    assert result['ok'], result
    assert paths[0].is_dir() and paths[2].is_dir()
    assert set(result['deleted_paths']) == {str(paths[i]) for i in (1, 3, 4)}
    assert all((path / 'sentinel').read_text() == 'keep' for path in sentinels)
    assert (cache / 'venvs/aaaaaaaaaaaaaaaa').is_symlink()
    assert (cache / 'venvs/bbbbbbbbbbbbbbbb').read_text() == 'not a directory'


def test_symlink_root_and_invalid_current_disable_deletion(tmp_path):
    cache, external = tmp_path / '_cache', tmp_path / 'external'
    current = _venv(external, 1)
    old = _venv(external, 2)
    cache.mkdir()
    (cache / 'venvs').symlink_to(external / 'venvs', target_is_directory=True)
    result = cleanup.cleanup_shared_venvs(cache_root=cache, current_venv=current, keep_other_venvs=0)
    assert not result['ok'] and result['deleted_paths'] == []
    assert current.exists() and old.exists()
    result = cleanup.cleanup_shared_venvs(cache_root=external, current_venv=tmp_path, keep_other_venvs=0)
    assert not result['ok'] and current.exists() and old.exists()


def test_failed_cache_deletion_is_audited_with_actual_freed_bytes(tmp_path, monkeypatch):
    cache = tmp_path / '_cache'
    current, bad, good = [_venv(cache, n) for n in (1, 2, 3)]
    original = cleanup._delete_path

    def remove(path):
        if path == bad:
            raise OSError('fixture permission failure')
        original(path)

    monkeypatch.setattr(cleanup, '_delete_path', remove)
    result = cleanup.cleanup_shared_venvs(cache_root=cache, current_venv=current, keep_other_venvs=0)
    assert not result['ok'] and result['status'] == 'partial_failure'
    assert result['deleted_paths'] == [str(good)] and result['freed_bytes'] == 3
    assert current.exists() and bad.exists()
    failed = next(item for item in result['operations'] if not item['ok'])
    assert failed['path'] == str(bad) and 'fixture permission failure' in failed['error']


@pytest.mark.parametrize('value', [0, 2, 7])
def test_retention_yaml_projection(tmp_path, value):
    document = yaml.safe_load(_minimal_yaml())
    document['runtime'] = {'upgrade_keep_venvs': value}
    source = tmp_path / 'config.yaml'
    source.write_text(yaml.safe_dump(document))
    config, _ = resolve_yaml_runtime_config(repo_root=REPO_ROOT, market='us', config_path=source)
    assert config['runtime']['upgrade_keep_venvs'] == value
    assert upgrade_keep_venvs(config) == value
    assert upgrade_keep_venvs({}) == 2


@pytest.mark.parametrize('value', [-1, True, False, 1.5, 2.0, '2', None, [], {}])
def test_invalid_retention_cannot_overwrite_snapshot(tmp_path, value):
    document = yaml.safe_load(_minimal_yaml())
    document['runtime'] = {'upgrade_keep_venvs': value}
    source = tmp_path / 'config.yaml'
    source.write_text(yaml.safe_dump(document))
    target = tmp_path / 'config.us.json'
    target.write_text('sentinel')
    with pytest.raises(AgentToolError, match='runtime.upgrade_keep_venvs'):
        build_yaml_runtime_config_file(repo_root=REPO_ROOT, market='us', config_path=source,
                                       output_config_path=target)
    assert target.read_text() == 'sentinel'


def test_retention_is_global_even_when_building_another_market(tmp_path):
    document = yaml.safe_load(_minimal_yaml())
    document['markets']['hk']['runtime'] = {'upgrade_keep_venvs': 0}
    source = tmp_path / 'config.yaml'
    source.write_text(yaml.safe_dump(document))
    with pytest.raises(AgentToolError, match='must be configured globally'):
        resolve_yaml_runtime_config(repo_root=REPO_ROOT, market='us', config_path=source)


def test_builtin_plugin_source_change_reuses_v3_venv_without_reinstalling(transition, monkeypatch):
    previous, target, current, _ = transition
    monkeypatch.setenv('OM_UPGRADE_INSTALLER', 'pip')
    runner = OfflineRuntime(previous)
    cache = current.parent / 'cache'
    original = upgrade._ensure_release_runtime(
        target_dir=previous, cache_root=cache, include_feishu=False, include_longbridge=False,
        run_cmd=runner, operations=[],
    )
    (target / 'src/application/plugins/pm').mkdir(parents=True, exist_ok=True)
    (target / 'src/application/plugins/pm/__init__.py').write_text('VALUE = 2\n', encoding='utf-8')
    runner.commands.clear()
    reused = upgrade._ensure_release_runtime(
        target_dir=target, previous_dir=previous, cache_root=cache,
        include_feishu=False, include_longbridge=False, run_cmd=runner, operations=[],
    )
    assert reused['venv_reused'] is True
    assert reused['dependency_hash'] == original['dependency_hash']
    assert not any('install' in command for command in runner.commands)


def test_dependency_change_rebuilds_existing_cache(transition, monkeypatch):
    previous, target, current, _ = transition
    monkeypatch.setenv('OM_UPGRADE_INSTALLER', 'pip')
    runner = OfflineRuntime(previous)
    original = upgrade._ensure_release_runtime(
        target_dir=previous, cache_root=current.parent / 'cache',
        include_feishu=True, include_longbridge=False, run_cmd=runner, operations=[],
    )
    (target / 'requirements/feishu.txt').write_text('lark-oapi>=1.6.5\n', encoding='utf-8')
    runner.commands.clear()
    changed = upgrade._ensure_release_runtime(
        target_dir=target, previous_dir=previous, cache_root=current.parent / 'cache',
        include_feishu=True, include_longbridge=False, run_cmd=runner, operations=[],
    )
    assert not changed['venv_reused'] and changed['dependency_hash'] != original['dependency_hash']
    assert any('requirements/feishu.txt' in command for command in runner.commands)


def test_pip_prepares_and_installs_real_wheels_from_local_find_links(tmp_path):
    target = tmp_path / "release"
    target.mkdir()
    (target / "requirements.txt").write_text("om-wheel-fixture\n")
    (target / "constraints.txt").write_text("om-wheel-fixture==1.0\n")
    local_wheels = tmp_path / "local-wheels"
    local_wheels.mkdir()
    for version in ("1.0", "2.0"):
        wheel = local_wheels / f"om_wheel_fixture-{version}-py3-none-any.whl"
        _write_pure_wheel(wheel, "om-wheel-fixture", "om_wheel_fixture", version)
    shared = tmp_path / "shared"
    prepare = [
        os.sys.executable, str(REPO_ROOT / "scripts/prepare_wheels.py"), "--wheel-dir", str(shared),
    ]
    inputs = ["--", "-r", "requirements.txt", "-c", "constraints.txt"]
    env = {**os.environ, "PIP_CONFIG_FILE": os.devnull, "PIP_NO_INDEX": "1",
           "PIP_CACHE_DIR": str(tmp_path / "pip-cache"), "PIP_FIND_LINKS": str(local_wheels)}
    missing = subprocess.run([*prepare, *inputs], cwd=target, env=env, capture_output=True, text=True)
    assert missing.returncode != 0 and not list(shared.glob("*.whl"))
    published = subprocess.check_output([*prepare, "--allow-index", *inputs], cwd=target, env=env, text=True)
    assert "published" in published
    cached = subprocess.check_output([*prepare, *inputs], cwd=target, env=env, text=True)
    assert "reused" in cached
    build = tmp_path / "venv"
    python = build / "bin/python"
    commands = []
    upgrade._run_pip_runtime_prepare(
        target_dir=target, venv_dir=build, venv_python=python,
        include_server=False, include_feishu=False, include_longbridge=False,
        run_cmd=subprocess.run, operations=[], commands=commands, bootstrap_python=os.sys.executable,
        env={**env, "PIP_FIND_LINKS": str(shared)},
    )
    installed = subprocess.check_output(
        [str(python), "-c", 'from importlib.metadata import version; print(version("om-wheel-fixture"))'],
        text=True,
    )
    assert installed.strip() == "1.0"
    install = next(command for command in commands if "install" in command)
    assert "--no-index" in install and Path(install[-1]).parent != shared
    assert not Path(install[-1]).parent.exists()


@pytest.mark.parametrize("phase", ["wheel", "install", "check"])
def test_failed_pip_preparation_leaves_current_release_in_place(transition, phase):
    previous, target, current, events = transition
    offline = OfflineRuntime(previous)

    def run(command, **kwargs):
        if "pip" in command and phase in command:
            return subprocess.CompletedProcess(command, 1, "", f"fixture {phase} failure")
        return offline(command, **kwargs)

    result = _upgrade(transition, run)
    assert not result["ok"]
    assert f"fixture {phase} failure" in result["error"]
    assert not result["symlink_switched"] and current.resolve() == previous
    assert not (target / ".venv").exists()
    assert not list((current.parent / "cache/venvs").glob("om-upgrade-wheels-*"))
    assert not events


def test_uv_auto_fallback_retries_with_pip(transition, monkeypatch):
    previous, target, current, _ = transition
    monkeypatch.setenv('OM_UPGRADE_INSTALLER', 'auto')
    runner = OfflineRuntime(previous)
    runner.uv_fails = True
    result = upgrade._ensure_release_runtime(
        target_dir=target, cache_root=current.parent / 'cache',
        include_feishu=True, include_longbridge=False, run_cmd=runner, operations=[],
    )
    assert result['installer'] == 'pip'
    assert result['fallback_from'] == 'uv'
    assert any('requirements/feishu.txt' in cmd for cmd in runner.feishu_installs)


def test_upgrade_facade_reuses_cache_across_releases(transition, monkeypatch):
    previous, target, current, _ = transition
    monkeypatch.setenv('OM_UPGRADE_INSTALLER', 'pip')
    runner = OfflineRuntime(previous)
    original = upgrade._ensure_release_runtime(
        target_dir=previous, cache_root=current.parent / 'cache',
        include_feishu=False, include_longbridge=False, run_cmd=runner, operations=[],
    )
    runner.commands.clear()
    result = _upgrade(transition, runner)
    assert result['ok'], result
    assert result['runtime_prepare']['venv_reused'] is True
    assert result['runtime_prepare']['dependency_hash'] == original['dependency_hash']
    assert not any('install' in cmd for cmd in runner.commands)
    assert result['post_upgrade_venv_cleanup']['ok']
    assert result['symlink_switched'] and current.resolve() == target


def test_cleanup_failure_keeps_success_receipt(transition, monkeypatch):
    previous, target, current, _ = transition
    monkeypatch.setenv('OM_UPGRADE_INSTALLER', 'pip')

    def failure(**kwargs):
        raise OSError('fixture cleanup unavailable')

    monkeypatch.setattr(cleanup, 'cleanup_shared_venvs', failure)
    result = _upgrade(transition, OfflineRuntime(previous))
    assert result['ok'] and result['status'] == 'upgraded' and current.resolve() == target
    audit = json.loads((current.parent / 'runtime/upgrade_status.json').read_text())
    assert not audit['post_upgrade_venv_cleanup']['ok']
    assert 'fixture cleanup unavailable' in audit['post_upgrade_venv_cleanup']['error']


def test_cleanup_reads_effective_global_policy_and_protects_retained_releases(tmp_path):
    cache, runtime, releases = tmp_path / '_cache', tmp_path / 'runtime', tmp_path / 'releases'
    current, rollback, obsolete = [_venv(cache, n) for n in (1, 2, 3)]
    runtime.mkdir()
    config = runtime / 'config.us.json'
    config.write_text(json.dumps({'runtime': {'upgrade_keep_venvs': 0}}))
    (runtime / 'service.profile.json').write_text(json.dumps({'config_paths': {'us': str(config)}}))
    target = releases / '1.0.1'
    target.mkdir(parents=True)
    (target / '.venv').symlink_to(current)
    old_release = releases / '1.0.0'
    old_release.mkdir()
    (old_release / '.venv').symlink_to(rollback)
    result = upgrade._cleanup_upgrade_venvs(cache_root=cache, releases_root=releases,
                                           target_dir=target, runtime_root=runtime)
    assert result['ok'] and result['keep_other_venvs'] == 0
    assert current.exists() and rollback.exists() and not obsolete.exists()
