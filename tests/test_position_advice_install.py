"""Offline installer fixtures verify --with-position-advice compatibility no-op and legacy source support."""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from tests.test_install_script import _installer_env, _run_installer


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


def test_with_position_advice_is_compatibility_noop_in_default_and_source_modes(tmp_path):
    env = _advice_installer_env(tmp_path, legacy_package=False)
    # In --source mode on a built-in release (no plugins/position-advice/pyproject.toml),
    # --with-position-advice succeeds as a compatibility no-op without pip-installing or enabling config.
    result = _run_installer(tmp_path, "--with-position-advice", env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not Path(env["FAKE_ADVICE_INSTALL_LOG"]).exists()
    release = tmp_path / "apps/options-monitor/current"
    assert not (release / "config.yaml").exists()
    assert not (release / "config.us.json").exists()

    # In default uv mode, --with-position-advice no longer fails preflight with --source mode error.
    prefix_uv = tmp_path / "apps/options-monitor-uv"
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    uv_check = subprocess.run(
        ["bash", str(script), "--version", "v9.9.9", "--prefix", str(prefix_uv),
         "--with-position-advice", "--help"],
        env=env, text=True, capture_output=True,
    )
    assert uv_check.returncode == 0
    assert "--with-position-advice" in uv_check.stdout
    assert "no-op" in uv_check.stdout


@pytest.mark.parametrize("args,installed", [
    ([], False), (["--with-position-advice"], True), (["--with-dev"], True),
    (["--with-dev", "--with-position-advice"], True),
])
def test_legacy_release_source_install_still_honors_with_position_advice(monkeypatch, tmp_path, args, installed):
    caller = tmp_path / "caller"
    decoy = caller / "plugins/position-advice"
    decoy.mkdir(parents=True)
    (decoy / "package-fixture").write_text("wrong package from caller\n")
    monkeypatch.chdir(caller)
    env = _advice_installer_env(tmp_path, legacy_package=True)
    result = _run_installer(tmp_path, *args, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    log = tmp_path / "advice-install.log"
    assert log.exists() is installed
    if installed:
        assert log.read_text() == "target advice package\n"
    release = tmp_path / "apps/options-monitor/current"
    assert not (release / "config.yaml").exists()
    assert not (release / "config.us.json").exists()


def test_legacy_advice_install_failure_preserves_current_release_and_wrappers(tmp_path):
    env = _advice_installer_env(tmp_path, legacy_package=True)
    first = _run_installer(tmp_path, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    current = tmp_path / "apps/options-monitor/current"
    before = current.resolve()
    wrappers = tmp_path / "home/.local/bin"
    originals = {"om": (wrappers / "om").read_bytes()}
    assert not (wrappers / "om-agent").exists()
    env["FAKE_RELEASE_PATCH"] = "10"
    env["FAKE_ADVICE_INSTALL_FAIL"] = "1"
    result = _run_installer(tmp_path, "--version", "v9.9.10", "--with-position-advice", env=env)
    assert result.returncode == 44, result.stdout + result.stderr
    assert current.resolve() == before
    assert {name: (wrappers / name).read_bytes() for name in originals} == originals
    assert not (current.parent / "releases/v9.9.10").exists()
