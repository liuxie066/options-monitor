"""Native CLI retirement contract for ./om tools & ./om-agent, plus preserved CLI commands."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.interfaces.cli import main as cli

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def launch(tmp_path):
    env_file = tmp_path / "isolated.env"
    env_file.write_text("OM_SECRET_BACKEND=env\nOM_AGENT_ENABLE_WRITE_TOOLS=false\n")
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TMPDIR") if key in os.environ}
    env.update(HOME=str(tmp_path), OM_PYTHON=sys.executable, OM_SECRET_BACKEND="env", OM_ENV_FILE=str(env_file),
               XDG_CONFIG_HOME=str(tmp_path / "user-config"))

    def run(entry, *args):
        return subprocess.run([str(ROOT / entry), *args], cwd=tmp_path, env=env,
                              text=True, capture_output=True, timeout=30)
    return run


def test_retired_gateway_files_and_package_are_removed() -> None:
    assert not (ROOT / "om-agent").exists()
    assert not (ROOT / "src" / "interfaces" / "agent").exists()
    assert not (ROOT / "scripts" / "install_agent_plugin.sh").exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.interfaces.agent.cli")


@pytest.mark.parametrize("argv", [
    ["tools", "--schema"],
    ["--schema", "tools"],
    ["--no-local-env-file", "tools", "--schema"],
    ["--json", "tools", "--schema"],
    ["tools", "spec", "--schema"],
    ["--no-local-env-file", "--json", "tools", "run", "--schema"],
])
def test_tools_schema_routes_to_unknown_command_offline(monkeypatch, capsys, launch, argv) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("tools --schema attempted runtime or env bootstrap")

    monkeypatch.setattr(cli, "command_environment", forbidden)
    assert cli.main(argv) == 2
    out = capsys.readouterr()
    assert out.err == ""
    payload = json.loads(out.out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "UNKNOWN_COMMAND"
    assert "tools" not in payload["error"]["details"]["available_resources"]

    proc = launch("om", *argv)
    assert proc.returncode == 2
    assert proc.stderr == ""
    sub_payload = json.loads(proc.stdout)
    assert sub_payload["ok"] is False
    assert sub_payload["error"]["code"] == "UNKNOWN_COMMAND"


@pytest.mark.parametrize("argv", [
    ["tools"],
    ["tools", "spec"],
    ["tools", "run", "--tool", "healthcheck"],
    ["tools", "--help"],
    ["--no-local-env-file", "tools", "run", "--tool", "healthcheck"],
])
def test_tools_text_invocation_returns_retired_error_offline(monkeypatch, capsys, launch, argv) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("retired tools command attempted runtime or env bootstrap")

    monkeypatch.setattr(cli, "command_environment", forbidden)
    assert cli.main(argv) == 2
    out = capsys.readouterr()
    assert out.out == ""
    for token in ("om tools", "om-agent", "om --schema", "SKILL.md"):
        assert token in out.err

    proc = launch("om", *argv)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "om tools" in proc.stderr
    assert "SKILL.md" in proc.stderr


@pytest.mark.parametrize("argv", [
    ["tools", "spec", "--json"],
    ["--json", "tools", "spec"],
    ["--json", "tools", "run", "--tool", "healthcheck"],
    ["tools", "spec", "--format", "json"],
    ["--no-local-env-file", "--json", "tools", "run", "--tool", "healthcheck"],
])
def test_tools_json_invocation_returns_command_retired_offline(monkeypatch, capsys, launch, argv) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("retired tools --json command attempted runtime or env bootstrap")

    monkeypatch.setattr(cli, "command_environment", forbidden)
    assert cli.main(argv) == 2
    out = capsys.readouterr()
    assert out.err == ""
    payload = json.loads(out.out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "COMMAND_RETIRED"
    assert payload["error"]["details"] == {"retired_command": "tools", "replacement": "om --schema"}
    assert "SKILL.md" in payload["error"]["hint"]

    proc = launch("om", *argv)
    assert proc.returncode == 2
    assert proc.stderr == ""
    sub_payload = json.loads(proc.stdout)
    assert sub_payload["ok"] is False
    assert sub_payload["error"]["code"] == "COMMAND_RETIRED"


def test_task_help_identifies_native_cli_and_bot(launch) -> None:
    out = launch("om", "help")
    assert out.returncode == 0
    for text in ("om --version", "om --schema", "SKILL.md", "om bot", "om scan", "position-advice", "om agent", "om assistant"):
        assert text in out.stdout
    assert "om tools" not in out.stdout
    assert "om-agent" not in out.stdout
    full = launch("om", "help", "all")
    assert full.returncode == 0
    assert ",tools," not in full.stdout


def test_real_native_symbols_show_stays_in_explicit_instances(launch, tmp_path) -> None:
    from datetime import datetime, timezone
    from test_agent_plugin_smoke import _minimal_cfg

    # Seed a separate ambient default instance with a distinct strike to prove explicit --config-path binding.
    default_root = tmp_path / "default"
    default_root.mkdir()
    default_cfg = _minimal_cfg()
    default_cfg["symbols"][0]["sell_put"]["max_strike"] = 999
    (default_root / "config.us.json").write_text(json.dumps(default_cfg), encoding="utf-8")
    default_before = {p: p.read_bytes() for p in default_root.iterdir()}

    instances: list[tuple[Path, Path, int]] = []
    for label, strike in (("one", 111), ("two", 222)):
        root = tmp_path / label
        root.mkdir()
        cfg = _minimal_cfg()
        cfg["symbols"][0]["sell_put"]["max_strike"] = strike
        path = root / "config.us.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        instances.append((root, path, strike))

    for root, path, strike in instances:
        before = {p: p.read_bytes() for p in root.iterdir()}
        started = datetime.now(timezone.utc)
        proc = launch(
            "om",
            "--no-local-env-file",
            "symbols",
            "show",
            "NVDA",
            "--config-path",
            str(path),
            "--strategy",
            "csp",
            "--field",
            "max_strike",
            "--json",
        )
        assert proc.returncode == 0 and proc.stderr == "", (proc.stdout, proc.stderr)
        response = json.loads(proc.stdout)
        assert response["ok"] is True
        assert response["data"]["found"] is True
        assert response["data"]["value"] == strike
        observed = datetime.fromisoformat(response["data"]["freshness"]["as_of"])
        assert started <= observed <= datetime.now(timezone.utc)
        assert before == {p: p.read_bytes() for p in root.iterdir()}

    assert default_before == {p: p.read_bytes() for p in default_root.iterdir()}


@pytest.mark.parametrize("mode", ["text", "json"])
def test_real_position_launcher_format_and_disabled_plugin_are_isolated(launch, tmp_path, mode):
    from test_agent_plugin_smoke import _minimal_cfg

    cfg = _minimal_cfg()
    cfg["close_advice"] = {"enabled": False}
    config = tmp_path / "config.us.json"
    config.write_text(json.dumps(cfg))
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"account": "user1"}))
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    args = ["position-advice", "evaluate", "--config-path", str(config), "--request-file", str(request)]
    result = launch("om", *args, *(["--format", mode] if mode == "json" else []))
    assert result.returncode == 0 and result.stderr == "", result.stdout + result.stderr
    if mode == "json":
        assert json.loads(result.stdout) == {"status": "disabled", "rows": [], "returned_count": 0,
                                            "notify_rows": 0, "reason": "持仓建议未启用"}
    else:
        assert "持仓评估：持仓建议未启用" in result.stdout
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert not (tmp_path / "output_shared").exists()
    request.write_text("[]")
    failed = launch("om", *args, "--format", mode)
    assert failed.returncode == 2 and failed.stderr == ""
    if mode == "json":
        assert json.loads(failed.stdout)["error"]["code"] == "INPUT_ERROR"
    else:
        assert "持仓评估执行失败 [INPUT_ERROR]" in failed.stdout


@pytest.mark.parametrize("alias", ["bot", "agent", "assistant"])
def test_bot_aliases_map_to_bot_and_reject_retired_run(alias):
    args = cli.parse_args([alias, "capabilities"])
    assert args.command == "bot" and args.bot_command == "capabilities"
    with pytest.raises(SystemExit) as exc:
        cli.parse_args([alias, "run", "--text", "评价一下我的持仓"])
    assert exc.value.code == 2


@pytest.mark.parametrize("format_args", [[], ["--format", "text"], ["--format=text"], ["--format", "json"], ["--format=json"]])
def test_advice_startup_error_respects_format(launch, tmp_path, format_args):
    record = tmp_path / ".config/options-monitor/runtime-root"
    record.parent.mkdir(parents=True)
    record.write_text(str(tmp_path / "missing-instance") + "\n")
    request = tmp_path / "request.json"
    request.write_text("{}")
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = launch("om", "position-advice", "evaluate", "--request-file", str(request), *format_args)
    assert result.returncode == 2
    assert result.stderr == ""
    if "json" in " ".join(format_args):
        assert json.loads(result.stdout)["error"]["code"] == "CONFIG_ERROR"
    else:
        assert result.stdout.startswith("持仓评估执行失败 [CONFIG_ERROR]：")
        assert "Inspect the user runtime-root record" in result.stdout
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("args", [
    ["--request-file", "missing.json", "--format", "invalid"],
    ["--format=text"],
    ["--request-file", "missing.json", "--unknown"],
])
def test_advice_arguments_validated_before_startup(launch, tmp_path, args):
    record = tmp_path / ".config/options-monitor/runtime-root"
    record.parent.mkdir(parents=True)
    record.write_text(str(tmp_path / "missing-instance") + "\n")
    result = launch("om", "position-advice", "evaluate", *args)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "error:" in result.stderr
    help_result = launch("om", "position-advice", "evaluate", "--help")
    assert help_result.returncode == 0
    assert "--format" in help_result.stdout
    assert help_result.stderr == ""


@pytest.mark.parametrize("error_type", ["agent", "value"])
@pytest.mark.parametrize("format_name", ["text", "json"])
def test_advice_bootstrap_exception_uses_cli_error_renderer(monkeypatch, capsys, error_type, format_name):
    from src.application.agent_tool_contracts import AgentToolError

    def fail_environment(*args, **kwargs):
        if error_type == "value":
            raise ValueError("invalid isolated env")
        raise AgentToolError(code="CONFIG_ERROR", message="invalid isolated env")

    def forbidden(*args, **kwargs):
        pytest.fail("startup failure reached business handler")

    monkeypatch.setattr(cli, "command_environment", fail_environment)
    monkeypatch.setattr(cli, "handle_operator_command", forbidden)
    assert cli.main(["position-advice", "evaluate", "--request-file", "unused.json", "--format", format_name]) == 2
    output = capsys.readouterr()
    assert output.err == ""
    if format_name == "json":
        assert json.loads(output.out)["error"]["code"] == "CONFIG_ERROR"
    else:
        assert output.out.startswith("持仓评估执行失败 [CONFIG_ERROR]：")
