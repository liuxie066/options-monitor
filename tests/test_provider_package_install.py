"""Installer transaction boundaries for built-in providers and optional Longbridge SDK."""
from pathlib import Path

import pytest

from tests.test_install_script import ROOT, _installer_env, _run_installer


def provider_installer(tmp_path: Path) -> dict[str, str]:
    env = _installer_env(tmp_path)
    trace = tmp_path / "providers.log"
    env["PROVIDER_TRACE"] = str(trace)
    for name in ("python3", "python3.12"):
        path = tmp_path / "fake-bin" / name
        content = path.read_text(encoding="utf-8")
        content = content.replace(
            'if [[ "$*" == *"/requirements/dev.txt"* ]]; then',
            'printf "pip:%s\\n" "$*" >> "${PROVIDER_TRACE:?}"\n'
            'if [[ "$*" == *"requirements/longbridge.txt"* && "${PROVIDER_FAIL:-0}" == "1" ]]; then exit 45; fi\n'
            'if [[ "$*" == *"/requirements/dev.txt"* ]]; then',
        )
        path.write_text(content, encoding="utf-8")
    return env


@pytest.mark.parametrize("with_longbridge", [False, True])
def test_source_install_handles_builtin_providers_and_optional_longbridge_sdk(
    tmp_path: Path, with_longbridge: bool
) -> None:
    env = provider_installer(tmp_path)
    flags = ("--with-broker-longbridge",) if with_longbridge else ()
    result = _run_installer(tmp_path, *flags, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    prefix = tmp_path / "apps/options-monitor"
    release = prefix / "releases/v9.9.9"
    assert (prefix / "current").resolve() == release
    trace = Path(env["PROVIDER_TRACE"]).read_text(encoding="utf-8").splitlines()
    assert not any("./plugins/" in row for row in trace)
    assert any("requirements/longbridge.txt" in row for row in trace) is with_longbridge


def test_retired_with_broker_futu_flag_is_rejected(tmp_path: Path) -> None:
    env = provider_installer(tmp_path)
    result = _run_installer(tmp_path, "--with-broker-futu", env=env)
    assert result.returncode != 0
    assert "--with-broker-futu" in (result.stderr + result.stdout)


def test_longbridge_sdk_install_failure_preserves_previous_current_and_wrapper(tmp_path: Path) -> None:
    env = provider_installer(tmp_path)
    first = _run_installer(tmp_path, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    prefix = tmp_path / "apps/options-monitor"
    previous = (prefix / "current").resolve()
    wrapper = Path(env["HOME"]) / ".local/bin/om"
    wrapper_before = wrapper.read_bytes()

    env["FAKE_RELEASE_PATCH"] = "10"
    env["PROVIDER_FAIL"] = "1"
    result = _run_installer(tmp_path, "--version", "v9.9.10", "--with-broker-longbridge", env=env)
    assert result.returncode == 45
    assert (prefix / "current").resolve() == previous
    assert wrapper.read_bytes() == wrapper_before
    assert not (prefix / "releases/v9.9.10").exists()
