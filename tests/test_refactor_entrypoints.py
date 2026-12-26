from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _run(
    argv: list[str],
    *,
    cwd: Path | str = ROOT,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, check=check)


def _cli(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run([sys.executable, "-m", "src.interfaces.cli.main", *args], check=check)


def test_scan_pipeline_module_preserves_environment_and_config_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.delenv("OM_ACCOUNT_CONFIG_CANONICAL_B64", raising=False)
    config = tmp_path / "config.json"
    config.write_text("{", encoding="utf-8")
    env_file = tmp_path / "options-monitor.env"
    env_file.write_text("OM_ACCOUNT_CONFIG_CANONICAL_B64=not-base64\n", encoding="utf-8")

    proc = _cli(
        "scan-pipeline", "--config", str(config),
        "--account-config-base", str(tmp_path), "--account-config-run-id", "run-1",
        "--account-config-account", "lx", "--account-config-sha256", "0" * 64,
        check=False,
    )
    assert proc.returncode == 1
    assert "[CONFIG_ERROR] ACCOUNT_CONFIG_CANONICAL_BYTES_INVALID" in proc.stderr
    assert proc.stdout == ""
    assert not (tmp_path / "output_shared").exists()

    env_file.write_text("", encoding="utf-8")
    proc = _cli("scan-pipeline", "--config", str(config), check=False)
    assert proc.returncode == 2
    assert proc.stderr == ""
    assert json.loads(proc.stdout)["error"]["code"] == "CONFIG_ERROR"
    assert (tmp_path / "output_shared" / "state").is_dir()


def test_shell_entrypoints_work_outside_repo_cwd(tmp_path: Path) -> None:
    proc = _run([str((ROOT / "om").resolve()), "--help"], cwd=tmp_path, check=True)
    assert "首次安装" in proc.stdout and "日常管理" in proc.stdout
    assert "om help all" in proc.stdout
    full = _run([str((ROOT / "om").resolve()), "help", "all"], cwd=tmp_path, check=True)
    assert full.stdout.startswith("usage: om ") and "trade-events" in full.stdout

    version_proc = _run([str((ROOT / "om").resolve()), "--version", "--json"], cwd=tmp_path, check=True)
    version_payload = json.loads(version_proc.stdout)
    assert version_payload["ok"] is True and version_payload["data"]["network_checked"] is False

    schema_proc = _run([str((ROOT / "om").resolve()), "--schema"], cwd=tmp_path, check=True)
    schema_payload = json.loads(schema_proc.stdout)
    assert schema_payload["cli"] == "om"
    assert schema_payload["legacy_compat_entries"] == []
    assert not (ROOT / "om-agent").exists()


def test_unified_tick_help_works() -> None:
    proc = _cli("run", "tick", "--help")
    assert "run tick" in proc.stdout
    assert "--config" in proc.stdout


def test_unified_cli_validate_command_works_with_example_config(example_config_path: Path) -> None:
    proc = _cli("config", "validate", "--config-path", str(example_config_path))
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True


def test_cli_schema_outputs_native_resources_and_retired_agent_cli_is_gone() -> None:
    proc = _cli("--schema")
    payload = json.loads(proc.stdout)
    assert payload["cli"] == "om"
    assert "healthcheck" in payload["resources"]
    assert payload["legacy_compat_entries"] == []

    retired = _run([sys.executable, "-m", "src.interfaces.agent.cli", "spec"], check=False)
    assert retired.returncode != 0


def test_unified_cli_scan_pipeline_command_exposes_canonical_flags() -> None:
    proc = _cli("scan-pipeline", "--help")
    assert "--report-dir" in proc.stdout
    assert "--shared-context-dir" in proc.stdout
    assert "--shared-scan-dir" not in proc.stdout
    assert "--reuse-shared-scan" not in proc.stdout


def test_unified_cli_option_positions_sync_feishu_command_is_removed() -> None:
    proc = _cli("option-positions", "sync-feishu", "--help", check=False)
    assert proc.returncode != 0
    assert "invalid choice" in proc.stderr


def test_unified_cli_option_positions_management_command_exists_without_legacy_market_alias() -> None:
    proc = _cli("option-positions", "list", "--help")
    assert "--broker" in proc.stdout
    assert "--market" not in proc.stdout


def test_unified_cli_option_performance_report_is_the_public_performance_entrypoint() -> None:
    proc = _cli("option-performance", "report", "--help")
    assert "--broker" in proc.stdout
    assert "--market" not in proc.stdout


def test_unified_cli_symbols_command_exists_without_legacy_script_path() -> None:
    proc = _cli("symbols", "list", "--help")
    assert "--format" in proc.stdout
    assert "scripts/watchlist.py" not in proc.stdout


def test_unified_cli_watchlist_command_is_removed() -> None:
    proc = _cli("watchlist", "list", "--help", check=False)
    assert proc.returncode != 0
