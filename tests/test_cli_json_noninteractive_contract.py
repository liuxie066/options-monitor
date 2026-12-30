"""Offline contract tests for --json, ssh -T non-interactive safety, stdout/stderr isolation, and Finding 03 runtime-root isolation."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.agent_tools import runtime as runtime_tools
from src.application.config_yaml_init import init_yaml_config
from src.application.runtime_paths import RuntimeRootResolution
from src.application import tick_cron as tick_cron_mod
from src.interfaces.cli import command_environment as cmd_env_mod
from src.interfaces.cli import main as cli_main
from src.interfaces.cli import scheduler_ops as scheduler_ops_mod

REPO = Path(__file__).resolve().parents[1]


def _base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"OM_RUNTIME_ROOT", "OM_OUTPUT_DIR", "OM_ENV_FILE"}
    }
    env["HOME"] = str(home)
    env["OM_PYTHON"] = sys.executable
    env["OM_SECRET_BACKEND"] = "env"
    env.update(extra)
    return env


def _run_ssh_t_open_stdin(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout: float = 5.0,
) -> tuple[int, str, str]:
    """Simulate `ssh -T`: keep stdin PIPE open (never write, never close) and enforce a hard timeout."""
    proc = subprocess.Popen(
        [str(REPO / "om"), *argv],
        cwd=str(REPO),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait WITHOUT closing proc.stdin so any prompt/input() would deadlock until timeout!
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail(f"command hung waiting for stdin under ssh -T open pipe: {argv}")
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
    stdout = proc.stdout.read() if proc.stdout is not None else ""
    stderr = proc.stderr.read() if proc.stderr is not None else ""
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()
    return rc, stdout, stderr


def _init_yaml(root: Path, *, account: str = "lx") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "config.yaml"
    init_yaml_config(
        account_label=account,
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=root,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="SIMULATE",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    return source


def test_ssh_t_open_stdin_never_hangs_across_cli_commands(tmp_path: Path) -> None:
    env = _base_env(tmp_path)
    root = tmp_path / "inst"
    source = _init_yaml(root)

    # 1. Bare `./om` prints guide and exits 0 without waiting on stdin.
    rc, out, _ = _run_ssh_t_open_stdin([], env=env)
    assert rc == 0
    assert "Options Monitor" in out or "om" in out

    # 2. `setup init` non-TTY without required args fails fast (exit 2) without hanging and emits valid JSON.
    rc, out, _ = _run_ssh_t_open_stdin(["setup", "init", "--output-dir", str(tmp_path / "setup_out"), "--json"], env=env)
    assert rc == 2
    setup_payload = json.loads(out)
    assert setup_payload.get("ok") is False

    # 3. `* configure` dry-run/non-TTY does not hang.
    rc, out, _ = _run_ssh_t_open_stdin(
        ["close-advice", "configure", "--config-yaml", str(source), "--enabled", "true", "--json"],
        env=env,
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True

    # 4. `secrets set` without value must fail fast instead of hanging on getpass/input.
    rc, out, err = _run_ssh_t_open_stdin(["secrets", "set", "feishu_webhook", "--json"], env=env)
    assert rc != 0
    assert (out + err).strip()

    # 5. Read queries do not hang.
    rc, out, _ = _run_ssh_t_open_stdin(["symbols", "list", "--config-yaml", str(source), "--json"], env=env)
    assert rc == 0
    sym_payload = json.loads(out)
    assert isinstance(sym_payload, (dict, list)) and sym_payload


def test_real_subprocess_stdout_noise_stays_on_stderr_in_tick_cron_json(tmp_path: Path) -> None:
    """Run real python subprocesses via `om run tick-cron --json` with SEPARATED config dir C and runtime root R."""
    cfg_dir = tmp_path / "cfg_only"
    rt_dir = tmp_path / "cron_rt_only"
    rt_dir.mkdir(parents=True, exist_ok=True)
    _init_yaml(cfg_dir)
    cfg_us = cfg_dir / "config.us.json"
    env = _base_env(tmp_path, OM_RUNTIME_ROOT=str(rt_dir))

    # Driver script runs inside a fresh python process so real fd 1 / fd 2 separation is verified end-to-end.
    driver = tmp_path / "driver.py"
    driver.write_text(
        """
import json, logging, os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
from src.application import tick_cron as tc
from src.interfaces.cli import main as cli_main

mode = sys.argv[1]
cfg_path = sys.argv[2]
root_path = sys.argv[3]
fake_child = sys.argv[4]

orig_build = tc.build_tick_cron_plan

def patched_plan(*args, **kwargs):
    plan = orig_build(*args, **kwargs)
    logging.warning("PARENT_WARNING_NOISE_SHOULD_BE_ON_STDERR")
    # Replace `./om run tick` executable prefix with our fake python child while preserving real args!
    extra_args = list(plan.tick_argv[3:])
    return tc.TickCronPlan(
        market=plan.market,
        config_path=plan.config_path,
        accounts=plan.accounts,
        symbols=plan.symbols,
        timeout_seconds=plan.timeout_seconds,
        lock_path=plan.lock_path,
        trigger_env=plan.trigger_env,
        tick_argv=[sys.executable, fake_child, mode, *extra_args],
    )

tc.build_tick_cron_plan = patched_plan
rc = cli_main.main([
    "run", "tick-cron",
    "--market", "us",
    "--config", cfg_path,
    "--runtime-root", root_path,
    "--no-local-env-file",
    "--timeout", "1",
    "--json",
])
raise SystemExit(rc)
""",
        encoding="utf-8",
    )

    fake_child = tmp_path / "fake_child.py"
    fake_child.write_text(
        """
import json, os, sys, time
from pathlib import Path

mode = sys.argv[1]
# Emit noisy text on stdout (fd 1) that MUST NOT pollute parent `--json` stdout!
print("CHILD_STDOUT_NOISE_LINE_1", flush=True)
print("CHILD_STDOUT_NOISE_LINE_2", flush=True)

if mode == "timeout":
    time.sleep(5)
    raise SystemExit(0)
if mode == "fail":
    sys.stderr.write("child simulated failure\\n")
    raise SystemExit(3)

# Success: capture argv + env proof AND write child_tick_completion receipt to exact parent-specified path.
wrapper_run_id = os.environ["OM_TICK_CRON_RUN_ID"]
rt_root = Path(os.environ["OM_RUNTIME_ROOT"])
receipt_path = rt_root / "output_runs" / wrapper_run_id / "state" / "child_tick_completion.json"
capture_path = Path(os.environ["OM_TEST_CAPTURE_FILE"])
capture_path.write_text(json.dumps({
    "argv": sys.argv[2:],
    "OM_RUNTIME_ROOT": os.environ.get("OM_RUNTIME_ROOT"),
    "OM_TICK_CRON_RUN_ID": wrapper_run_id,
    "receipt_path": str(receipt_path),
}), encoding="utf-8")

receipt_path.parent.mkdir(parents=True, exist_ok=True)
receipt_path.write_text(json.dumps({
    "schema_version": 1,
    "status": "ok",
    "wrapper_run_id": wrapper_run_id,
    "inner_run_id": "inner-run-001",
    "market": "us",
    "accounts": ["lx"],
    "rc": 0,
    "completed_at_utc": "2026-12-23T08:00:00Z",
}), encoding="utf-8")
raise SystemExit(0)
""",
        encoding="utf-8",
    )

    # Case A: Success (rc=0) + Astra Risk #1 verification (real subprocess argv/env + receipt path under <R>, NOT <C>).
    capture_file = tmp_path / "child_capture.json"
    env_ok = {**env, "OM_TEST_CAPTURE_FILE": str(capture_file)}
    proc_ok = subprocess.run(
        [sys.executable, str(driver), "ok", str(cfg_us), str(rt_dir), str(fake_child)],
        cwd=str(REPO),
        env=env_ok,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_ok.returncode == 0
    assert "CHILD_STDOUT_NOISE_LINE_1" not in proc_ok.stdout
    assert "PARENT_WARNING_NOISE_SHOULD_BE_ON_STDERR" not in proc_ok.stdout
    assert "CHILD_STDOUT_NOISE_LINE_1" in proc_ok.stderr
    assert "PARENT_WARNING_NOISE_SHOULD_BE_ON_STDERR" in proc_ok.stderr
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["ok"] is True
    stages = payload_ok["execution_stages"]
    assert stages["accepted"]["status"] == "accepted"
    assert stages["accepted"]["run_id"] == "inner-run-001"
    assert payload_ok["data"]["inner_run_id"] == "inner-run-001"
    # Verify real subprocess received --runtime-root <R>, OM_RUNTIME_ROOT=<R>, --no-local-env-file, and receipt under <R>.
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert "--runtime-root" in captured["argv"]
    rr_idx = captured["argv"].index("--runtime-root")
    assert Path(captured["argv"][rr_idx + 1]).resolve() == rt_dir.resolve()
    assert "--no-local-env-file" in captured["argv"]
    assert Path(captured["OM_RUNTIME_ROOT"]).resolve() == rt_dir.resolve()
    receipt_p = Path(captured["receipt_path"]).resolve()
    assert str(receipt_p).startswith(str((rt_dir / "output_runs").resolve()))
    assert not (cfg_dir / "output_runs").exists()
    assert receipt_p.name == "child_tick_completion.json"
    assert receipt_p.parent.name == "state"

    # Case B: Timeout (rc=124) -> stdout still strictly 1 JSON, noise on stderr.
    proc_to = subprocess.run(
        [sys.executable, str(driver), "timeout", str(cfg_us), str(rt_dir), str(fake_child)],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_to.returncode == 124
    assert "CHILD_STDOUT_NOISE_LINE_1" not in proc_to.stdout
    assert "CHILD_STDOUT_NOISE_LINE_1" in proc_to.stderr
    payload_to = json.loads(proc_to.stdout)
    assert payload_to["ok"] is False
    assert payload_to["data"]["status"] == "timeout"

    # Case C: Non-zero child exit -> stdout still strictly 1 JSON, noise on stderr.
    proc_fail = subprocess.run(
        [sys.executable, str(driver), "fail", str(cfg_us), str(rt_dir), str(fake_child)],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_fail.returncode == 3
    assert "CHILD_STDOUT_NOISE_LINE_1" not in proc_fail.stdout
    assert "CHILD_STDOUT_NOISE_LINE_1" in proc_fail.stderr
    payload_fail = json.loads(proc_fail.stdout)
    assert payload_fail["ok"] is False


def test_single_json_channel_and_format_flag_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "single_chan"
    _init_yaml(root)
    cfg_us = root / "config.us.json"

    # 1. Flat `om scheduler --config ... --json` emits exactly ONE JSON object.
    rc_sched = cli_main.main(["scheduler", "--config", str(cfg_us), "--json"])
    assert rc_sched == 0
    out_sched = capsys.readouterr().out
    parsed_sched = json.loads(out_sched)  # fails if two JSON objects were concatenated
    assert isinstance(parsed_sched, dict)

    # 2. `om sell-put-cash --json` emits exactly ONE JSON object (stubbing query_sell_put_cash).
    def fake_sell_put_cash(**kwargs: Any) -> dict[str, Any]:
        return {"cash_headroom": 50000, "config": kwargs.get("config")}

    monkeypatch.setattr(cli_main, "query_sell_put_cash", fake_sell_put_cash)
    rc_spc = cli_main.main(["sell-put-cash", "--config", str(cfg_us), "--json"])
    assert rc_spc == 0
    parsed_spc = json.loads(capsys.readouterr().out)
    assert parsed_spc["cash_headroom"] == 50000

    # 3. `--json --format json` is idempotent.
    rc_idem = cli_main.main(["sell-put-cash", "--config", str(cfg_us), "--json", "--format", "json"])
    assert rc_idem == 0
    assert json.loads(capsys.readouterr().out)["cash_headroom"] == 50000

    # 4. `--json --format text` conflicts -> exit 2 + single JSON error.
    rc_conflict = cli_main.main(["sell-put-cash", "--config", str(cfg_us), "--json", "--format", "text"])
    assert rc_conflict == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert err["error"]["code"] == "INPUT_ERROR"


def test_finding03_runtime_root_precedence_and_isolation_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_root = tmp_path / "old_root"
    new_root = tmp_path / "new_root"
    override_root = tmp_path / "override_root"
    fake_home = tmp_path / "fake_home"
    for d in (old_root, new_root, override_root, fake_home):
        d.mkdir(parents=True, exist_ok=True)
    _init_yaml(old_root)
    _init_yaml(new_root)
    custom_new_cfg = new_root / "custom.us.json"
    custom_new_cfg.write_text((new_root / "config.us.json").read_text(encoding="utf-8"), encoding="utf-8")

    # Pollute fake HOME with a poisoned runtime-root record.
    poisoned_root = tmp_path / "poisoned_home_root"
    poisoned_root.mkdir()
    rec = fake_home / ".config" / "options-monitor" / "runtime-root"
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(str(poisoned_root) + "\n", encoding="utf-8")

    # ① Legacy calls keep OM_RUNTIME_ROOT > --config* even when switching to --json.
    from src.application.runtime_paths import resolve_runtime_root
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(old_root))
    monkeypatch.setenv("HOME", str(fake_home))
    with cmd_env_mod.command_environment(
        ["sell-put-cash", "--config", str(custom_new_cfg), "--json"],
        repo_root=REPO,
        discover_local=True,
    ):
        assert Path(os.environ["OM_RUNTIME_ROOT"]).resolve() == old_root.resolve()
        assert Path(resolve_runtime_root(repo_root=REPO).runtime_root).resolve() == old_root.resolve()

    with cmd_env_mod.command_environment(
        ["status", "--config-path", str(custom_new_cfg), "--json"],
        repo_root=REPO,
        discover_local=True,
    ):
        assert Path(os.environ["OM_RUNTIME_ROOT"]).resolve() == old_root.resolve()

    # ② New machine path (--no-local-env-file + --config OR Stage 2 new command) lets --config* beat OM_RUNTIME_ROOT.
    with cmd_env_mod.command_environment(
        ["status", "--no-local-env-file", "--config-path", str(custom_new_cfg), "--json"],
        repo_root=REPO,
        discover_local=True,
    ):
        res_nolocal = resolve_runtime_root(repo_root=REPO)
        assert Path(res_nolocal.runtime_root).resolve() == new_root.resolve()
        assert res_nolocal.source == "argument"

    for new_cmd in (
        ["scheduler", "status", "--config", str(custom_new_cfg), "--json"],
        ["candidates", "query", "--config", str(custom_new_cfg), "--json"],
    ):
        with cmd_env_mod.command_environment(new_cmd, repo_root=REPO, discover_local=True):
            res_new = resolve_runtime_root(repo_root=REPO)
            assert Path(res_new.runtime_root).resolve() == new_root.resolve()
            assert res_new.source == "argument"

    # Explicit --runtime-root <R> ALWAYS beats both OM_RUNTIME_ROOT and --config <C>.
    with cmd_env_mod.command_environment(
        ["scheduler", "status", "--runtime-root", str(override_root), "--config", str(custom_new_cfg), "--json"],
        repo_root=REPO,
        discover_local=True,
    ):
        res_exp = resolve_runtime_root(repo_root=REPO)
        assert Path(res_exp.runtime_root).resolve() == override_root.resolve()
        assert res_exp.source == "argument"

    # ③ Alone --no-local-env-file blocks fake HOME runtime-root record discovery downstream.
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    for argv in (
        ["status", "--no-local-env-file", "--json"],
        ["daily-brief", "latest", "--no-local-env-file", "--json"],
    ):
        with cmd_env_mod.command_environment(argv, repo_root=REPO, discover_local=True):
            res = resolve_runtime_root(repo_root=REPO)
            assert res.source == "repo_default"
            assert Path(res.runtime_root).resolve() != poisoned_root.resolve()


def test_scoped_runs_and_logs_authorization_and_astra_risk2_both_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inst = tmp_path / "scoped_inst"
    _init_yaml(inst, account="lx")
    cfg_us = inst / "config.us.json"

    # Create a real run snapshot & audit log under inst/output_runs/run_001/
    run_dir = inst / "output_runs" / "run_001"
    (run_dir / "state").mkdir(parents=True, exist_ok=True)
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "state" / "run_summary.json").write_text(
        json.dumps(
            {
                "run_id": "run_001",
                "market": "US",
                "started_at": "2026-12-23T08:00:00Z",
                "finished_at": "2026-12-23T08:01:00Z",
                "accounts": {"lx": {"status": "ok"}},
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "logs" / "audit.jsonl").write_text(
        json.dumps({"event": "scan_done", "account": "lx", "ts": "2026-12-23T08:00:30Z"}) + "\n",
        encoding="utf-8",
    )

    # Seed valid account_metrics.json & audit_events.jsonl so `logs --scoped` returns rc=0 with real diagnostics.
    acct_state = run_dir / "accounts" / "lx" / "state"
    acct_state.mkdir(parents=True, exist_ok=True)
    (acct_state / "account_metrics.json").write_text(
        json.dumps(
            {
                "run_id": "run_001",
                "account": "lx",
                "markets_to_run": ["US"],
                "as_of_utc": "2026-12-23T08:01:00Z",
                "ran_scan": True,
                "ran_pipeline": True,
                "reason": None,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "state" / "audit_events.jsonl").write_text(
        json.dumps({"event_type": "scan", "account": "lx", "run_id": "run_001", "event_at_utc": "2026-12-23T08:00:30Z"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))

    # 1. Authorized scoped reads succeed via source="argument".
    rc_runs = cli_main.main(["runs", "--scoped", "--config", str(cfg_us), "--json"])
    assert rc_runs == 0
    runs_env = json.loads(capsys.readouterr().out)
    assert runs_env["ok"] is True
    assert "runs" in runs_env["data"]

    rc_logs = cli_main.main(["logs", "--scoped", "--config", str(cfg_us), "--account", "lx", "--run-id", "run_001", "--json"])
    assert rc_logs == 0
    logs_env = json.loads(capsys.readouterr().out)
    assert logs_env["ok"] is True
    assert "runtime_root_unavailable" not in json.dumps(logs_env)

    # 2. Out-of-scope account is rejected.
    rc_oob = cli_main.main(["runs", "--scoped", "--config", str(cfg_us), "--account", "unauthorized_acct", "--json"])
    assert rc_oob == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 3. Astra Risk #2 Branch A: --no-local-env-file with NO config/runtime-root/OM_RUNTIME_ROOT -> CONFIG_ERROR, reads zero records.
    rc_missing = cli_main.main(["runs", "--scoped", "--no-local-env-file", "--json"])
    assert rc_missing == 2
    missing_env = json.loads(capsys.readouterr().out)
    assert missing_env["ok"] is False
    assert missing_env["error"]["code"] == "CONFIG_ERROR"

    rc_missing_logs = cli_main.main(["logs", "--scoped", "--no-local-env-file", "--json"])
    assert rc_missing_logs == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_ERROR"

    # 4. Astra Risk #2 Branch B: valid project_scope stub + resolve_runtime_root returning source="repo_default" -> runtime_root_unavailable.
    import src.application.runtime_paths as runtime_paths_mod
    monkeypatch.setattr(
        runtime_paths_mod,
        "resolve_runtime_root",
        lambda **_kwargs: RuntimeRootResolution(runtime_root=REPO, source="repo_default"),
    )
    rc_repo_default_runs = cli_main.main(["runs", "--scoped", "--config", str(cfg_us), "--json"])
    assert rc_repo_default_runs == 2
    rd_runs_env = json.loads(capsys.readouterr().out)
    assert rd_runs_env["ok"] is False
    assert "runtime_root_unavailable" in rd_runs_env["error"]["message"] or rd_runs_env["error"]["details"].get("reason") == "runtime_root_unavailable"

    rc_repo_default_logs = cli_main.main(["logs", "--scoped", "--config", str(cfg_us), "--account", "lx", "--run-id", "run_001", "--json"])
    assert rc_repo_default_logs == 2
    rd_logs_env = json.loads(capsys.readouterr().out)
    assert rd_logs_env["ok"] is False
    assert "runtime_root_unavailable" in rd_logs_env["error"]["message"] or rd_logs_env["error"]["details"].get("reason") == "runtime_root_unavailable"


def test_separated_runtime_root_and_config_yaml_and_tools_independence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify separated --runtime-root vs --config-yaml across symbols, scan, portfolio context, and tools independence."""
    cfg_dir = tmp_path / "cfg_only"
    rt_dir = tmp_path / "runtime_only"
    rt_dir.mkdir()
    source = _init_yaml(cfg_dir)
    cfg_us = cfg_dir / "config.us.json"

    # 1. Preview then apply symbols edit with separated --runtime-root: rebuilt runtime JSON lands in rt_dir.
    rc_prev = cli_main.main([
        "symbols", "edit", "NVDA",
        "--market", "us",
        "--config-yaml", str(source),
        "--runtime-root", str(rt_dir),
        "--set", "sell_put.max_strike=95",
        "--json",
    ])
    assert rc_prev == 0
    prev = json.loads(capsys.readouterr().out)
    sha = prev["source_revision"]["before_sha256"]

    rc_apply = cli_main.main([
        "symbols", "edit", "NVDA",
        "--market", "us",
        "--config-yaml", str(source),
        "--runtime-root", str(rt_dir),
        "--set", "sell_put.max_strike=95",
        "--apply",
        "--expected-source-sha256", sha,
        "--json",
    ])
    assert rc_apply == 0
    _ = json.loads(capsys.readouterr().out)
    assert (rt_dir / "config.us.json").is_file()
    rebuilt = json.loads((rt_dir / "config.us.json").read_text(encoding="utf-8"))
    nvda_entry = next(item for item in rebuilt["symbols"] if item["symbol"] == "NVDA")
    assert nvda_entry["sell_put"]["max_strike"] == 95

    # 2. `scan` with separated --config-path <C> and --runtime-root <R>: output artifacts land under rt_dir, NOT cfg_dir.
    from src.application.agent_tools import materialization as mat_mod
    seen_scan_out_dirs: list[Path] = []

    def fake_watchlist_pipeline(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        seen_scan_out_dirs.append(Path(report_dir).resolve())
        summary = Path(report_dir) / "symbols_summary.csv"
        summary.parent.mkdir(parents=True, exist_ok=True)
        summary.write_text("symbol,strategy,strike,expiration,net_income,annualized_net_return\nNVDA,sell_put,100,2027-01-15,250,0.18\n", encoding="utf-8")
        return [{"symbol": "NVDA", "strategy": "sell_put", "strike": 100, "expiration": "2027-01-15", "net_income": 250, "annualized_net_return": 0.18}]

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", fake_watchlist_pipeline)
    rc_scan = cli_main.main([
        "scan",
        "--config-path", str(cfg_us),
        "--runtime-root", str(rt_dir),
        "--no-context",
        "--json",
    ])
    assert rc_scan == 0
    scan_env = json.loads(capsys.readouterr().out)
    assert scan_env["ok"] is True
    assert scan_env["execution_stages"]["persisted_verified"]["status"] == "verified"
    assert seen_scan_out_dirs and str(seen_scan_out_dirs[0]).startswith(str(rt_dir.resolve()))
    assert not (cfg_dir / "output_shared").exists()

    # 3. `portfolio context` with separated --config-path <C> and --runtime-root <R>: cache/output stays under rt_dir.
    from src.application import pipeline_context as pc_mod
    seen_pc_state_dirs: list[Path] = []

    def fake_load_account_portfolio_context(*, account: str, state_dir: Path, **_kw: Any) -> dict[str, Any]:
        seen_pc_state_dirs.append(Path(state_dir).resolve())
        return {
            "account": account,
            "broker": "富途",
            "cash_by_currency": {"USD": 10000.0},
            "stocks_by_symbol": {},
            "source": "stub",
        }

    monkeypatch.setattr(pc_mod, "load_account_portfolio_context", fake_load_account_portfolio_context)
    rc_pc = cli_main.main([
        "portfolio", "context",
        "--config-path", str(cfg_us),
        "--runtime-root", str(rt_dir),
        "--account", "lx",
        "--json",
    ])
    assert rc_pc == 0
    pc_env = json.loads(capsys.readouterr().out)
    assert pc_env["ok"] is True
    assert seen_pc_state_dirs and str(seen_pc_state_dirs[0]).startswith(str(rt_dir.resolve()))
    assert not (cfg_dir / "output_shared").exists()

    # 4. Retired `./om tools spec` fails cleanly offline (exit 2), while `./om --schema` reports empty legacy compat entries.
    env = _base_env(tmp_path)
    proc = subprocess.run(
        [str(REPO / "om"), "tools", "spec"],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "om --schema" in proc.stderr

    proc_schema = subprocess.run(
        [str(REPO / "om"), "--schema"],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_schema.returncode == 0
    schema_payload = json.loads(proc_schema.stdout)
    assert schema_payload["cli"] == "om"
    assert schema_payload["legacy_compat_entries"] == []


def test_finding02_leading_and_trailing_runtime_root_and_env_file_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Leading and trailing --runtime-root R and --env-file E must land in R/E, never C, host OM_RUNTIME_ROOT, or REPO."""
    cfg_dir = tmp_path / "C_cfg"
    rt_leading = tmp_path / "R_leading"
    rt_trailing = tmp_path / "R_trailing"
    rt_init = tmp_path / "R_init"
    host_root = tmp_path / "H_host"
    env_dir = tmp_path / "E_env"
    for d in (rt_leading, rt_trailing, rt_init, host_root, env_dir):
        d.mkdir(parents=True, exist_ok=True)

    source = _init_yaml(cfg_dir)
    cfg_us_before = (cfg_dir / "config.us.json").read_bytes()
    env_file = env_dir / "custom.env"
    env_file.write_text("# isolated env\n", encoding="utf-8")

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(host_root))
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")

    def _snapshot(root: Path) -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}

    host_before = _snapshot(host_root)

    # 1. `config holdings set`: leading vs trailing --runtime-root both target R, not C or host_root.
    rt_hold = tmp_path / "R_holdings"
    rt_hold.mkdir()
    for argv, target_rt in (
        (["--runtime-root", str(rt_leading), "config", "holdings", "set", "--config-yaml", str(source), "--enabled", "false", "--json"], rt_leading),
        (["config", "holdings", "set", "--config-yaml", str(source), "--enabled", "false", "--runtime-root", str(rt_trailing), "--json"], rt_trailing),
    ):
        rc_p = cli_main.main(argv)
        assert rc_p == 0
        prev = json.loads(capsys.readouterr().out)
        prev_data = prev.get("data", prev)
        sha = prev_data["source_revision"]["before_sha256"]
        prev_sha = prev_data["preview_sha256"]
        planned_paths = json.dumps(prev_data, ensure_ascii=False)
        assert str(target_rt.resolve()) in planned_paths
        rc_a = cli_main.main([*argv, "--apply", "--confirm", "--expected-source-sha256", sha, "--expected-preview-sha256", prev_sha])
        assert rc_a == 0
        _ = json.loads(capsys.readouterr().out)
        assert (target_rt / "config.us.json").is_file()

    assert (cfg_dir / "config.us.json").read_bytes() == cfg_us_before
    assert _snapshot(host_root) == host_before

    # 2. `config holdings set`: leading --runtime-root targets rt_hold, never C or host_root.
    rc_hp = cli_main.main(["--runtime-root", str(rt_hold), "config", "holdings", "set", "--config-yaml", str(source), "--enabled", "false", "--json"])
    assert rc_hp == 0
    hp = json.loads(capsys.readouterr().out)
    hp_data = hp.get("data", hp)
    rc_ha = cli_main.main([
        "--runtime-root", str(rt_hold), "config", "holdings", "set",
        "--config-yaml", str(source), "--enabled", "false",
        "--apply", "--confirm",
        "--expected-source-sha256", hp_data["source_revision"]["before_sha256"],
        "--expected-preview-sha256", hp_data["preview_sha256"],
        "--json",
    ])
    assert rc_ha == 0
    _ = json.loads(capsys.readouterr().out)
    assert (rt_hold / "config.us.json").is_file()
    assert (cfg_dir / "config.us.json").read_bytes() == cfg_us_before
    assert _snapshot(host_root) == host_before

    # 3. `close-advice configure`: leading --runtime-root targets rt_ca, never C or host_root.
    rt_ca = tmp_path / "R_close_advice"
    rt_ca.mkdir()
    rc_cp = cli_main.main(["--runtime-root", str(rt_ca), "close-advice", "configure", "--config-yaml", str(source), "--enabled", "true", "--json"])
    assert rc_cp == 0
    cp = json.loads(capsys.readouterr().out)
    cp_data = cp.get("data", cp)
    rc_ca = cli_main.main([
        "--runtime-root", str(rt_ca), "close-advice", "configure",
        "--config-yaml", str(source), "--enabled", "true",
        "--apply", "--confirm",
        "--expected-source-sha256", cp_data["source_revision"]["before_sha256"],
        "--json",
    ])
    assert rc_ca == 0
    _ = json.loads(capsys.readouterr().out)
    assert (rt_ca / "config.us.json").is_file()
    assert (cfg_dir / "config.us.json").read_bytes() == cfg_us_before
    assert _snapshot(host_root) == host_before

    # 4. `config init --runtime-root R` (omitting --output and --runtime-output-dir) writes R/config.yaml & R/config.us.json, never REPO!
    repo_yaml_existed = (REPO / "config.yaml").exists()
    rc_init = cli_main.main([
        "config", "init",
        "--runtime-root", str(rt_init),
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "NVDA",
        "--symbol-strategy", "NVDA=csp",
        "--csp-max-strike", "NVDA=100",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--json",
    ])
    assert rc_init == 0
    _ = json.loads(capsys.readouterr().out)
    assert (rt_init / "config.yaml").is_file()
    assert (rt_init / "config.us.json").is_file()
    assert (REPO / "config.yaml").exists() == repo_yaml_existed
    assert _snapshot(host_root) == host_before

    # 5. Leading and trailing `--env-file E` on `holdings configure --enabled true --enable-pm --service-url ...` both resolve env target to E!
    from src.application import config_yaml_holdings as cyh_mod
    monkeypatch.setattr(
        cyh_mod,
        "_probe_holdings",
        lambda config, *, service_url=None: {"status": "ready_empty", "scope": "non_futu", "accounts_observed": ["lx"], "eligible_rows": 0, "warnings": []},
    )
    for argv in (
        ["--env-file", str(env_file), "--runtime-root", str(rt_leading), "holdings", "configure", "--config-yaml", str(source), "--enabled", "true", "--enable-pm", "--service-url", "http://127.0.0.1:8765", "--json"],
        ["holdings", "configure", "--config-yaml", str(source), "--runtime-root", str(rt_leading), "--env-file", str(env_file), "--enabled", "true", "--enable-pm", "--service-url", "http://127.0.0.1:8765", "--json"],
    ):
        rc_b = cli_main.main(argv)
        assert rc_b == 0
        b_out = json.loads(capsys.readouterr().out)
        assert b_out["ok"] is True
        assert b_out["env"]["env_file"] == str(env_file.resolve())
        assert b_out["result"]["runtime_root"] == str(rt_leading.resolve())


def test_finding07_single_json_on_all_failure_chains_with_open_stdin(tmp_path: Path) -> None:
    """Every failure chain in --json mode with open stdin emits EXACTLY ONE valid error JSON and exit code 2."""
    env = _base_env(tmp_path)
    root = tmp_path / "f07_inst"
    _init_yaml(root)
    cfg_us = root / "config.us.json"
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("not: valid: config\n", encoding="utf-8")
    bad_json_list = tmp_path / "bad_list.json"
    bad_json_list.write_text("[]\n", encoding="utf-8")
    bad_json_sched = tmp_path / "bad_schedule.json"
    bad_json_sched.write_text('{"schedule": true}\n', encoding="utf-8")

    cases = [
        # (a) scheduler --config bad.yaml --json (SystemExit string path)
        ["scheduler", "--config", str(bad_yaml), "--json"],
        # (b) scheduler --config missing.json --json (OSError path)
        ["scheduler", "--config", str(tmp_path / "does_not_exist.json"), "--json"],
        # (c) scheduler --config bad_list.json --json (JSON root is list, not object)
        ["scheduler", "--config", str(bad_json_list), "--json"],
        # (d) scheduler --config bad_schedule.json --json (`schedule` field is bool, not object)
        ["scheduler", "--config", str(bad_json_sched), "--json"],
        # (e) bare `om --json` with no subcommand
        ["--json"],
        # (f) trade-events show missing event (argparse + ValueError paths)
        ["trade-events", "show", "--event-id", "nonexistent-evt-999", "--runtime-root", str(root), "--json"],
        ["trade-events", "show", "nonexistent-evt-999", "--runtime-root", str(root), "--json"],
        ["trade-events", "void", "nonexistent-evt-999", "--dry-run", "--runtime-root", str(root), "--json"],
        # (g) wheel end apply+confirm with ledger guard failure (must emit ONLY ONE JSON, never two!)
        [
            "wheel", "end",
            "--config", str(cfg_us),
            "--runtime-root", str(root),
            "--account", "lx",
            "--stock-lot-id", "sl-missing",
            "--expected-batch-generation-hash", "0" * 64,
            "--request-id", "req-f07-guard",
            "--actor", "operator",
            "--apply", "--confirm",
            "--json",
        ],
    ]

    for argv in cases:
        rc, out, _err = _run_ssh_t_open_stdin(argv, env=env, timeout=10.0)
        assert rc == 2, f"expected exit 2 for {argv}, got {rc}; stdout={out!r}"
        assert out.strip(), f"expected non-empty single JSON on stdout for {argv}"
        # json.loads fails with JSONDecodeError if two JSON objects were concatenated!
        parsed = json.loads(out)
        assert isinstance(parsed, dict), f"expected JSON dict for {argv}"
        assert parsed.get("ok") is False, f"expected ok=False for {argv}: {parsed}"
        assert isinstance(parsed.get("error"), dict) and parsed["error"].get("code")


def test_leading_vs_trailing_no_local_env_file_setup_check_and_settings_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Leading --no-local-env-file must propagate past main.py stripping so setup check / settings never read repo/.env/options-monitor.env; legacy trailing setup check --no-local-env-file (no --json) keeps user_record while still ignoring repo/.env/options-monitor.env."""
    from src.application.config_yaml_init import create_starter_config

    work = tmp_path.resolve()
    fake_repo = work / "fake_repo"
    fake_repo.mkdir()
    (fake_repo / "om").write_text("#!/bin/sh\n", encoding="utf-8")
    (fake_repo / "src").mkdir()
    (fake_repo / "VERSION").write_text((REPO / "VERSION").read_text(encoding="utf-8"), encoding="utf-8")

    poison_env_rt = work / "poison_from_repo_env"
    poison_env_rt.mkdir()
    (fake_repo / ".env").mkdir()
    repo_env_file = fake_repo / ".env" / "options-monitor.env"
    repo_env_file.write_text(f"OM_RUNTIME_ROOT={poison_env_rt}\n", encoding="utf-8")
    os.chmod(repo_env_file, 0o600)

    fake_home = work / "fake_home"
    starter_rt = work / "starter_rt"
    record = fake_home / ".config" / "options-monitor" / "runtime-root"
    create_starter_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=starter_rt / "config.yaml",
        runtime_output_dir=starter_rt,
        bot_output_config_path=starter_rt / "resolved" / "config.bot.json",
        markets=["us"],
        us_symbols=["AAPL"],
        record_path=record,
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setattr(cli_main, "repo_base", lambda: fake_repo)

    # 1. Legacy trailing `setup check ... --no-local-env-file` (no --json): reads user_record, ignores repo/.env/options-monitor.env.
    rc_legacy = cli_main.main(["setup", "check", "--market", "us", "--no-local-env-file"], discover_local=True)
    assert rc_legacy == 2
    legacy_checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["data"]["checks"]}
    assert legacy_checks["runtime_root"]["value"]["source"] == "user_record"
    assert Path(legacy_checks["runtime_root"]["value"]["runtime_root"]).resolve() == starter_rt.resolve()
    assert legacy_checks["config.us"]["value"]["config_path"] == str(starter_rt / "config.us.json")

    # 2. Leading or machine-mode `--no-local-env-file` blocks BOTH repo/.env/options-monitor.env AND user_record.
    for argv in (
        ["setup", "check", "--market", "us", "--no-local-env-file", "--json"],
        ["--json", "setup", "check", "--market", "us", "--no-local-env-file"],
        ["--no-local-env-file", "setup", "check", "--market", "us"],
        ["--no-local-env-file", "--json", "setup", "check", "--market", "us"],
        ["--json", "--no-local-env-file", "setup", "check", "--market", "us"],
    ):
        rc = cli_main.main(argv, discover_local=True)
        assert rc == 2, f"unexpected rc={rc} for {argv}"
        checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["data"]["checks"]}
        rt_val = checks["runtime_root"]["value"]
        assert rt_val["source"] == "repo_default", f"expected repo_default for {argv}, got {rt_val}"
        assert Path(rt_val["runtime_root"]).resolve() == fake_repo.resolve(), f"leaked runtime_root for {argv}: {rt_val}"

    # 3. Leading `--no-local-env-file` also propagates to `settings inspect` so repo/.env/options-monitor.env is never loaded.
    rc_settings = cli_main.main(["--no-local-env-file", "settings", "inspect", "--json"], discover_local=True)
    assert rc_settings == 0
    settings_data = json.loads(capsys.readouterr().out)["data"]
    assert settings_data.get("env_file_loaded") is False
    assert settings_data.get("env_file") is None

    # 4. Leading `--env-file <explicit> --no-local-env-file` propagates explicit env-file while still blocking repo/.env/options-monitor.env and user_record.
    explicit_rt = work / "explicit_env_rt"
    explicit_rt.mkdir()
    explicit_env = work / "explicit.env"
    explicit_env.write_text(f"OM_RUNTIME_ROOT={explicit_rt}\n", encoding="utf-8")
    os.chmod(explicit_env, 0o600)
    rc_explicit = cli_main.main(
        ["--env-file", str(explicit_env), "--no-local-env-file", "setup", "check", "--market", "us"],
        discover_local=True,
    )
    assert rc_explicit == 2
    explicit_checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["data"]["checks"]}
    assert explicit_checks["runtime_root"]["value"]["source"] == "env:OM_RUNTIME_ROOT"
    assert Path(explicit_checks["runtime_root"]["value"]["runtime_root"]).resolve() == explicit_rt.resolve()


def test_lazy_operator_ops_import_under_execute_tool_patch_does_not_pin_pipelines(tmp_path: Path) -> None:
    """Importing operator_ops while tool_execution.execute_tool is patched must not pin stale closures in scan_pipeline or notification_pipeline."""
    script = """
from unittest.mock import patch
from src.application import tool_execution

with patch.object(tool_execution, "execute_tool", side_effect=lambda name, payload: {"ok": True, "stub": "old", "tool": name}) as old_mock:
    import src.interfaces.cli.operator_ops as operator_ops

with patch.object(tool_execution, "execute_tool", side_effect=lambda name, payload: {"ok": True, "stub": "new", "tool": name, "payload": payload}) as new_mock:
    scan_res = operator_ops.run_scan(config_key="us", no_context=True)
    notify_res = operator_ops.preview_notification(account="lx", market="us")

assert old_mock.call_count == 0, old_mock.call_args_list
assert scan_res == {"ok": True, "stub": "new", "tool": "scan_opportunities", "payload": {"config_key": "us", "no_context": True}}, scan_res
assert notify_res == {"ok": True, "stub": "new", "tool": "preview_notification", "payload": {"account": "lx", "market": "us"}}, notify_res
assert [c.args for c in new_mock.call_args_list] == [
    ("scan_opportunities", {"config_key": "us", "no_context": True}),
    ("preview_notification", {"account": "lx", "market": "us"}),
], new_mock.call_args_list
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO),
        env=_base_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
