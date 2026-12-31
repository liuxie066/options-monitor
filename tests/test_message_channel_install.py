"""Installer flags for built-in message capabilities and optional Feishu WebSocket SDK."""
from pathlib import Path
import subprocess

import pytest

from tests.test_install_script import _installer_env, _run_installer


ROOT = Path(__file__).resolve().parents[1]


def _message_installer_env(tmp_path: Path) -> dict[str, str]:
    env = _installer_env(tmp_path)
    env["FAKE_DEV_INSTALL_LOG"] = str(tmp_path / "dev-install.log")
    env["FAKE_FEISHU_SDK_LOG"] = str(tmp_path / "feishu-sdk.log")
    for name in ("python3", "python3.12"):
        python = tmp_path / "fake-bin" / name
        text = python.read_text(encoding="utf-8").replace(
            'if [[ "$*" == *"/requirements/dev.txt"* ]]; then\n',
            'if [[ "$*" == *"requirements/feishu.txt"* ]]; then\n'
            '  [[ "${FAKE_FEISHU_INSTALL_FAIL:-0}" != "1" ]] || exit 45\n'
            '  printf "%s\\n" "$*" >> "${FAKE_FEISHU_SDK_LOG:?}"\n'
            'fi\n'
            'if [[ "$*" == *"/requirements/dev.txt"* ]]; then\n',
        )
        python.write_text(text, encoding="utf-8")
    return env


def test_retired_with_wechat_flag_is_rejected_before_install(tmp_path: Path) -> None:
    env = _message_installer_env(tmp_path)
    prefix = tmp_path / "apps/options-monitor"
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/install.sh"), "--version", "v9.9.9", "--prefix", str(prefix), "--with-wechat"],
        env=env, text=True, capture_output=True,
    )
    assert result.returncode != 0
    assert "--with-wechat" in (result.stderr + result.stdout)
    assert not prefix.exists()


def test_with_feishu_flag_is_accepted_in_default_uv_help_and_parser() -> None:
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/install.sh"), "--with-feishu", "--help"],
        text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert "--with-feishu" in result.stdout
    assert "--with-wechat" not in result.stdout


@pytest.mark.parametrize("flags,expect_feishu_req,expect_dev_req", [
    ([], False, False),
    (["--with-server"], False, False),
    (["--with-feishu"], True, False),
    (["--with-dev"], False, True),
    (["--with-dev", "--with-feishu"], False, True),
])
def test_source_feishu_sdk_selection_is_explicit_and_never_creates_config(
    tmp_path: Path, flags: list[str], expect_feishu_req: bool, expect_dev_req: bool
) -> None:
    env = _message_installer_env(tmp_path)
    result = _run_installer(tmp_path, *flags, env=env)
    assert result.returncode == 0, result.stderr + result.stdout
    log = Path(env["FAKE_FEISHU_SDK_LOG"])
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    assert bool(lines) is expect_feishu_req
    if expect_feishu_req:
        assert any("requirements/feishu.txt" in line and "constraints/server.txt" in line for line in lines)
    dev_log = Path(env["FAKE_DEV_INSTALL_LOG"])
    assert dev_log.exists() is expect_dev_req
    release = tmp_path / "apps/options-monitor/current"
    assert not any((release / name).exists() for name in ("config.yaml", "config.us.json", "config.hk.json"))


def test_failed_feishu_sdk_install_preserves_current_and_wrappers(tmp_path: Path) -> None:
    env = _message_installer_env(tmp_path)
    first = _run_installer(tmp_path, env=env)
    assert first.returncode == 0, first.stderr
    current = tmp_path / "apps/options-monitor/current"
    before = current.resolve()
    wrappers = tmp_path / "home/.local/bin"
    originals = {"om": (wrappers / "om").read_bytes()}
    assert not (wrappers / "om-agent").exists()
    env.update(FAKE_RELEASE_PATCH="10", FAKE_FEISHU_INSTALL_FAIL="1")
    result = _run_installer(tmp_path, "--version", "v9.9.10", "--with-feishu", env=env)
    assert result.returncode == 45, result.stderr
    assert current.resolve() == before
    assert {name: (wrappers / name).read_bytes() for name in originals} == originals
    assert not (current.parent / "releases/v9.9.10").exists()


def test_message_dependencies_are_optional_in_feishu_txt_and_dev() -> None:
    server = (ROOT / "requirements/server.txt").read_text(encoding="utf-8")
    runtime = (ROOT / "requirements/runtime.txt").read_text(encoding="utf-8")
    feishu = (ROOT / "requirements/feishu.txt").read_text(encoding="utf-8")
    dev = (ROOT / "requirements/dev.txt").read_text(encoding="utf-8")
    assert "lark-oapi" not in server + runtime
    assert "lark-oapi" in feishu
    assert "-r feishu.txt" in dev
    assert "./plugins/" not in dev
