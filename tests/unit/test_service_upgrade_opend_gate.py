from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path

import pytest

from src.application import service_upgrade


SDK_LOG_LINE = (
    "2026-09-25 10:03:20,276 | 3695623 | 127673116840064 | "
    "[open_context_base.py:411] _init_connect_sync: New connect ready: "
    "conn=123 context=<futu.quote.open_quote_context.OpenQuoteContext>"
)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _profile(*, opend: bool = True, config_path: Path | None = None) -> dict:
    service = "options-monitor-opend-lx.service" if opend else "options-monitor-trade-intake.service"
    profile = {"service_provider": "systemd", "services": [{"name": service}],
               "opend": {"services": [{"service_name": service, "host": "127.0.0.1", "port": 11111}]}}
    if config_path:
        profile["config_paths"] = {"us": str(config_path)}
    return profile


def _gate(tmp_path: Path, profile: dict, clock: Clock, run_cmd, *, seed_watchdog: bool = True):
    if seed_watchdog and not (tmp_path / "src/adapters/futu/watchdog.py").exists() and not (
        tmp_path / "src/infrastructure/opend_watchdog.py"
    ).exists():
        (tmp_path / "src/adapters/futu").mkdir(parents=True, exist_ok=True)
        (tmp_path / "src/adapters/futu/watchdog.py").write_text("# fixture watchdog\n", encoding="utf-8")
    operations: list[dict] = []
    outcome = service_upgrade._post_upgrade_service_health(
        profile=profile, repo_root=tmp_path, run_cmd=run_cmd, operations=operations,
        monotonic_fn=clock.monotonic, sleep_fn=clock.sleep)
    return outcome, operations


def test_gate_waits_through_port_and_login_then_records_only_last_probe(tmp_path: Path) -> None:
    clock = Clock()
    probes: list[list[str]] = []
    reasons = ["OPEND_PORT_CLOSED", "OPEND_TRD_NOT_LOGINED", None]

    def run_cmd(command, **kwargs):
        if "src.adapters.futu.watchdog" not in command:
            return subprocess.CompletedProcess(command, 0, "ok", "")
        probes.append(command)
        reason = reasons[len(probes) - 1]
        payload = {"ok": reason is None, "error_code": reason}
        assert command[1:3] == ["-m", "src.adapters.futu.watchdog"]
        assert "--retry-enabled" in command and "--ensure" not in command
        assert command[command.index("--retry-interval-sec") + 1] == "5"
        remaining = float(command[command.index("--retry-timeout-sec") + 1])
        assert remaining == 300 - clock.now
        assert kwargs["timeout"] == int(remaining) + 35
        return subprocess.CompletedProcess(command, 0 if reason is None else 2, json.dumps(payload), "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is True
    assert len(probes) == 3 and clock.sleeps == [5, 5]
    assert [operation["check"] for operation in operations].count("opend-login-check") == 1
    assert operations[-1]["attempts"] == 3
    assert operations[-1]["waited_seconds"] == 10
    assert operations[-1]["retry_budget_seconds"] == 300


def test_gate_exhausts_exact_budget_with_last_reason(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            return subprocess.CompletedProcess(command, 2, '{"ok":false,"error_code":"OPEND_PORT_CLOSED"}', "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is False
    assert outcome["failed_checks"][0]["reason_code"] == "OPEND_PORT_CLOSED"
    assert probes == 300 // 5 + 1
    assert clock.now == 300 and len(clock.sleeps) == 60
    assert operations[-1]["attempts"] == probes
    assert operations[-1]["waited_seconds"] == 300


def test_missing_endpoint_and_non_opend_checks_never_wait(tmp_path: Path) -> None:
    clock = Clock()
    commands: list[list[str]] = []

    def run_cmd(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "ok", "")

    missing = _profile()
    missing["opend"]["services"][0].pop("port")
    outcome, operations = _gate(tmp_path, missing, clock, run_cmd)
    assert outcome["failed_checks"][0]["reason_code"] == "OPEND_ENDPOINT_MISSING"
    assert not any("src.adapters.futu.watchdog" in command for command in commands)
    assert len(operations) == 2 and clock.sleeps == []
    commands.clear()
    outcome, operations = _gate(tmp_path, _profile(opend=False), clock, run_cmd)
    assert outcome["ok"] is True and len(commands) == len(operations) == 2
    assert clock.sleeps == []


def test_large_finite_budget_is_capped_and_actual_wait_is_recorded(tmp_path: Path) -> None:
    config_path = tmp_path / "config.us.json"
    config_path.write_text('{"watchdog":{"retry_timeout_sec":1e9}}', encoding="utf-8")
    clock = Clock()
    commands: list[list[str]] = []

    def run_cmd(command, **kwargs):
        if "src.adapters.futu.watchdog" not in command:
            return subprocess.CompletedProcess(command, 0, "ok", "")
        commands.append(command)
        assert kwargs["timeout"] == (635 if len(commands) == 1 else 630)
        return subprocess.CompletedProcess(command, 2 if len(commands) == 1 else 0,
                                           '{"ok":false}' if len(commands) == 1 else '{"ok":true}', "")

    outcome, operations = _gate(tmp_path, _profile(config_path=config_path), clock, run_cmd)
    assert outcome["ok"] is True and clock.now == 5
    assert operations[-1]["retry_budget_seconds"] == 600
    assert operations[-1]["retry_budget_requested_seconds"] == 1e9
    assert operations[-1]["waited_seconds"] == 5
    assert float(commands[0][commands[0].index("--retry-timeout-sec") + 1]) == 600
    assert float(commands[1][commands[1].index("--retry-timeout-sec") + 1]) == 595


def test_nonfinite_budget_ignored_and_child_time_counts_against_deadline(tmp_path: Path) -> None:
    config_path = tmp_path / "config.us.json"
    for candidate in ("Infinity", "NaN"):
        config_path.write_text('{"watchdog":{"retry_timeout_sec":' + candidate + '}}', encoding="utf-8")
        clock = Clock()
        commands: list[list[str]] = []

        def run_cmd(command, **_kwargs):
            if "src.adapters.futu.watchdog" not in command:
                return subprocess.CompletedProcess(command, 0, "ok", "")
            commands.append(command)
            if len(commands) == 1:
                clock.now += 297
                return subprocess.CompletedProcess(command, 2, '{"ok":false}', "")
            return subprocess.CompletedProcess(command, 0, '{"ok":true}', "")

        outcome, operations = _gate(tmp_path, _profile(config_path=config_path), clock, run_cmd)
        assert outcome["ok"] is True and clock.sleeps == [3]
        assert float(commands[0][commands[0].index("--retry-timeout-sec") + 1]) == 300
        assert float(commands[1][commands[1].index("--retry-timeout-sec") + 1]) == 0
        assert operations[-1]["waited_seconds"] == 300
        assert "retry_budget_requested_seconds" not in operations[-1]


def test_long_json_is_parsed_before_operation_output_is_clipped(tmp_path: Path) -> None:
    clock = Clock()

    def run_cmd(command, **_kwargs):
        if "src.adapters.futu.watchdog" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True, "detail": "x" * 5000}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is True and len(operations[-1]["stdout"]) == 4000
    assert "time.sleep(" not in inspect.getsource(service_upgrade)


def test_malformed_payload_cannot_report_success_or_loop_forever(tmp_path: Path) -> None:
    (tmp_path / "src/adapters/futu").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src/adapters/futu/watchdog.py").write_text("# watchdog\n", encoding="utf-8")
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            return subprocess.CompletedProcess(command, 0, "not-json", "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    operations: list[dict] = []
    outcome = service_upgrade._post_upgrade_service_health(
        profile=_profile(), repo_root=tmp_path, run_cmd=run_cmd, operations=operations,
        monotonic_fn=lambda: 0.0, sleep_fn=lambda _seconds: None)
    assert outcome["ok"] is False and operations[-1]["ok"] is False
    assert probes == operations[-1]["attempts"] == 61


def test_sdk_stdout_log_before_success_json_passes_first_probe(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            return subprocess.CompletedProcess(command, 0, SDK_LOG_LINE + '\n{"ok": true}', "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is True and probes == operations[-1]["attempts"] == 1
    assert clock.sleeps == []


def test_sdk_stdout_log_before_failure_json_retries_then_passes(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            if probes == 1:
                return subprocess.CompletedProcess(
                    command, 2, SDK_LOG_LINE + '\n{"ok": false, "error_code": "OPEND_NOT_READY"}', "")
            return subprocess.CompletedProcess(command, 0, '{"ok": true}', "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is True and probes == operations[-1]["attempts"] == 2
    assert clock.sleeps == [5]


def test_sdk_stdout_log_without_json_remains_fail_closed(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            return subprocess.CompletedProcess(command, 0, SDK_LOG_LINE + "\n", "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is False and operations[-1]["ok"] is False
    assert probes == operations[-1]["attempts"] == 61
    assert clock.now == 300


def test_exhaustion_uses_last_non_port_closed_reason(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            reason = "OPEND_TRD_NOT_LOGINED" if probes == 61 else "OPEND_PORT_CLOSED"
            stdout = json.dumps({"ok": False, "error_code": reason})
            if probes == 61:
                stdout = SDK_LOG_LINE + "\n" + stdout
            return subprocess.CompletedProcess(command, 2, stdout, "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is False and probes == operations[-1]["attempts"] == 61
    assert outcome["failed_checks"][0]["reason_code"] == "OPEND_TRD_NOT_LOGINED"


@pytest.mark.parametrize(
    "hard_code",
    [
        "OPEND_LOGIN_INVALID",
        "OPEND_NEEDS_PHONE_VERIFY",
        "OPEND_NEEDS_PIC_VERIFY",
        "OPEND_RATE_LIMIT",
    ],
)
def test_gate_fails_fast_on_hard_non_retryable_opend_errors(tmp_path: Path, hard_code: str) -> None:
    clock = Clock()
    probes = 0

    def run_cmd(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            return subprocess.CompletedProcess(
                command, 2, json.dumps({"ok": False, "error_code": hard_code}), ""
            )
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd)
    assert outcome["ok"] is False
    assert outcome["failed_checks"][0]["reason_code"] == hard_code
    assert probes == 1
    assert clock.sleeps == []
    assert clock.now == 0
    assert operations[-1]["attempts"] == 1
    assert operations[-1]["waited_seconds"] == 0


def test_gate_fails_fast_on_config_error_while_retrying_transient_api_error(tmp_path: Path) -> None:
    clock = Clock()
    probes = 0

    def run_cmd_config_err(command, **_kwargs):
        nonlocal probes
        if "src.adapters.futu.watchdog" in command:
            probes += 1
            payload = {
                "ok": False,
                "error_code": "OPEND_API_ERROR",
                "action_taken": "fail_fast_config_error",
                "error": "get_global_state failed: ValueError: invalid socket config",
            }
            return subprocess.CompletedProcess(command, 2, json.dumps(payload), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome, operations = _gate(tmp_path, _profile(), clock, run_cmd_config_err)
    assert outcome["ok"] is False
    assert outcome["failed_checks"][0]["reason_code"] == "OPEND_API_ERROR"
    assert probes == 1
    assert clock.sleeps == []
    assert clock.now == 0
    assert operations[-1]["attempts"] == 1

    # Ordinary transient OPEND_API_ERROR without config error signal still retries and recovers.
    clock_transient = Clock()
    transient_probes = 0

    def run_cmd_transient(command, **_kwargs):
        nonlocal transient_probes
        if "src.adapters.futu.watchdog" in command:
            transient_probes += 1
            if transient_probes == 1:
                payload = {
                    "ok": False,
                    "error_code": "OPEND_API_ERROR",
                    "action_taken": "readiness_retry_exhausted",
                    "error": "temporary rpc glitch",
                }
                return subprocess.CompletedProcess(command, 2, json.dumps(payload), "")
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    outcome_ok, operations_ok = _gate(tmp_path, _profile(), clock_transient, run_cmd_transient)
    assert outcome_ok["ok"] is True
    assert transient_probes == 2
    assert clock_transient.sleeps == [5]
    assert operations_ok[-1]["attempts"] == 2


def test_r1_01_health_check_selects_target_layout_and_fails_on_missing_or_symlink_escape(tmp_path: Path) -> None:
    """R1-01: _post_upgrade_service_health selects watchdog -m strictly from trusted target layout:
    new layout -> src.adapters.futu.watchdog; legacy layout (rollback target) -> src.infrastructure.opend_watchdog;
    missing entry or symlink escape -> fails immediately with OPEND_WATCHDOG_ENTRY_MISSING and 0 watchdog runs.
    """
    # 1. New layout (src/adapters/futu/watchdog.py)
    new_root = tmp_path / "rel-new"
    (new_root / "src/adapters/futu").mkdir(parents=True)
    (new_root / "src/adapters/futu/watchdog.py").write_text("# new watchdog\n", encoding="utf-8")
    clock_new = Clock()
    new_cmds: list[list[str]] = []

    def run_new(command, **kwargs):
        if "-m" in command:
            new_cmds.append(list(command))
            assert command[1:3] == ["-m", "src.adapters.futu.watchdog"]
            assert "--ensure" not in command and "--retry-enabled" in command
            assert command[command.index("--retry-interval-sec") + 1] == "5"
            assert float(command[command.index("--retry-timeout-sec") + 1]) == 300.0
            assert command[command.index("--success-threshold") + 1] == "2"
            assert str(kwargs["cwd"]) == str(new_root)
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    out_new, ops_new = _gate(new_root, _profile(), clock_new, run_new, seed_watchdog=False)
    assert out_new["ok"] is True
    assert len(new_cmds) == 1
    assert ops_new[-1]["attempts"] == 1
    assert ops_new[-1]["retry_budget_seconds"] == 300

    # 2. Legacy layout via symlinked current -> releases/v_old (src/infrastructure/opend_watchdog.py)
    old_release = tmp_path / "releases" / "v_old"
    (old_release / "src/infrastructure").mkdir(parents=True)
    (old_release / "src/infrastructure/opend_watchdog.py").write_text("# legacy watchdog\n", encoding="utf-8")
    current_link = tmp_path / "current-old"
    current_link.symlink_to(old_release)
    clock_old = Clock()
    old_cmds: list[list[str]] = []

    def run_old(command, **kwargs):
        if "-m" in command:
            old_cmds.append(list(command))
            assert command[1:3] == ["-m", "src.infrastructure.opend_watchdog"]
            assert "--ensure" not in command and "--retry-enabled" in command
            assert command[command.index("--retry-interval-sec") + 1] == "5"
            assert float(command[command.index("--retry-timeout-sec") + 1]) == 300.0
            assert command[command.index("--success-threshold") + 1] == "2"
            assert str(kwargs["cwd"]) == str(current_link)
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    out_old, ops_old = _gate(current_link, _profile(), clock_old, run_old, seed_watchdog=False)
    assert out_old["ok"] is True
    assert len(old_cmds) == 1
    assert ops_old[-1]["attempts"] == 1

    # 3. Missing watchdog entrypoint -> immediate failure without invoking controller fallback or 300s budget
    missing_root = tmp_path / "rel-missing"
    (missing_root / "src/application").mkdir(parents=True)
    clock_missing = Clock()
    missing_watchdog_calls: list[list[str]] = []

    def run_missing(command, **_kwargs):
        if "-m" in command:
            missing_watchdog_calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    out_missing, _ops_missing = _gate(missing_root, _profile(), clock_missing, run_missing, seed_watchdog=False)
    assert out_missing["ok"] is False
    assert out_missing["failed_checks"][0]["reason_code"] == "OPEND_WATCHDOG_ENTRY_MISSING"
    assert missing_watchdog_calls == []
    assert clock_missing.sleeps == [] and clock_missing.now == 0

    # 4. Out-of-tree symlink escape inside target release -> rejected immediately
    escape_outside = tmp_path / "outside_watchdog.py"
    escape_outside.write_text("# escaped\n", encoding="utf-8")
    escape_root = tmp_path / "rel-escape"
    (escape_root / "src/adapters/futu").mkdir(parents=True)
    (escape_root / "src/adapters/futu/watchdog.py").symlink_to(escape_outside)
    clock_escape = Clock()
    escape_calls: list[list[str]] = []

    def run_escape(command, **_kwargs):
        if "-m" in command:
            escape_calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(command, 0, "ok", "")

    out_escape, _ops_escape = _gate(escape_root, _profile(), clock_escape, run_escape, seed_watchdog=False)
    assert out_escape["ok"] is False
    assert out_escape["failed_checks"][0]["reason_code"] == "OPEND_WATCHDOG_ENTRY_MISSING"
    assert escape_calls == []
    assert clock_escape.sleeps == []


def test_r1_01_service_rollback_to_legacy_and_missing_watchdog_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-01: service_rollback uses target release's legacy watchdog -m and fails+compensates on missing entry."""
    releases = tmp_path / "releases"
    curr_dir = releases / "4.6.128"
    old_dir = releases / "4.6.127"
    (curr_dir / "src/adapters/futu").mkdir(parents=True)
    (curr_dir / "src/adapters/futu/watchdog.py").write_text("# curr\n", encoding="utf-8")
    (curr_dir / "VERSION").write_text("4.6.128\n", encoding="utf-8")
    (old_dir / "src/infrastructure").mkdir(parents=True)
    (old_dir / "src/infrastructure/opend_watchdog.py").write_text("# old\n", encoding="utf-8")
    (old_dir / "VERSION").write_text("4.6.127\n", encoding="utf-8")
    current_link = tmp_path / "current"
    current_link.symlink_to(curr_dir)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    cfg_us = tmp_path / "config.us.json"
    cfg_us.write_text(json.dumps({"watchdog": {"retry_timeout_sec": 1}}), encoding="utf-8")
    profile = _profile(config_path=cfg_us)
    profile["service_provider"] = "systemd"
    real_health = service_upgrade._post_upgrade_service_health

    def _run_rollback(target_dir: Path, target_ver: str):
        watchdog_modules: list[str] = []
        compensated_calls: list[dict] = []
        clock = Clock()

        monkeypatch.setattr(
            service_upgrade,
            "_post_upgrade_service_health",
            lambda **kw: real_health(**kw, monotonic_fn=clock.monotonic, sleep_fn=clock.sleep),
        )
        monkeypatch.setattr(service_upgrade, "_load_service_profile", lambda _rt: dict(profile))
        monkeypatch.setattr(service_upgrade, "classify_release_generation", lambda _d, **_kw: ("v3_builtin", 3, {}))
        monkeypatch.setattr(service_upgrade, "_resolve_upgrade_optional_sdks", lambda **_kw: {"include_feishu": False, "include_longbridge": False})
        monkeypatch.setattr(service_upgrade, "_validate_builtin_and_sdk_runtime", lambda **_kw: None)
        monkeypatch.setattr(service_upgrade, "_prepare_runtime_configs_for_release", lambda **_kw: {"changed": False})
        monkeypatch.setattr(service_upgrade, "_commit_prepared_runtime_configs", lambda **_kw: {"ok": True})
        monkeypatch.setattr(service_upgrade, "_validate_committed_runtime_configs", lambda **_kw: [])
        monkeypatch.setattr(service_upgrade, "_runtime_readiness", lambda **_kw: {"ok": True})
        monkeypatch.setattr(service_upgrade, "_preflight_service_transition", lambda **_kw: None)
        monkeypatch.setattr(
            service_upgrade,
            "_reconcile_services_from_current_release",
            lambda **_kw: {"ok": True, "checked": True, "supported": True, "summary": {"ok": True}},
        )
        monkeypatch.setattr(service_upgrade, "_restart_services_from_loaded_profile", lambda **_kw: ["options-monitor-opend-lx.service"])
        monkeypatch.setattr(
            service_upgrade,
            "_compensate_service_transition",
            lambda **kw: compensated_calls.append(kw) or {"ok": True, "remediation": []},
        )

        def fake_run_cmd(command, **kwargs):
            if "-m" in command:
                mod = command[command.index("-m") + 1]
                watchdog_modules.append(mod)
                assert "--ensure" not in command
                if mod == "src.infrastructure.opend_watchdog" and (target_dir / "src/infrastructure/opend_watchdog.py").is_file():
                    return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
                if mod == "src.adapters.futu.watchdog" and (target_dir / "src/adapters/futu/watchdog.py").is_file():
                    return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
                return subprocess.CompletedProcess(command, 1, "", f"No module named {mod}")
            return subprocess.CompletedProcess(command, 0, "active", "")

        res = service_upgrade.service_rollback(
            repo_root=current_link,
            runtime_root=runtime,
            releases_root=releases,
            to_version=target_ver,
            confirm=True,
            restart_services=True,
            run_cmd=fake_run_cmd,
        )
        return res, watchdog_modules, compensated_calls

    # Rollback to legacy layout -> invokes src.infrastructure.opend_watchdog and succeeds
    res_ok, mods_ok, comp_ok = _run_rollback(old_dir, "4.6.127")
    assert res_ok["ok"] is True, res_ok
    assert mods_ok == ["src.infrastructure.opend_watchdog"]
    assert comp_ok == []

    # Rollback to target missing any watchdog module -> health check fails immediately and triggers compensation
    current_link.unlink()
    current_link.symlink_to(curr_dir)
    broken_dir = releases / "4.6.126"
    (broken_dir / "src/application").mkdir(parents=True)
    (broken_dir / "VERSION").write_text("4.6.126\n", encoding="utf-8")
    res_bad, mods_bad, comp_bad = _run_rollback(broken_dir, "4.6.126")
    assert res_bad["ok"] is False
    assert res_bad["failure_status"] == "rollback_service_health_failed", res_bad
    assert res_bad["status"] == "rollback_failed_restored", res_bad
    assert not str(res_bad.get("error") or "").startswith("TypeError:"), res_bad
    assert res_bad["service_health"]["ok"] is False, res_bad
    failed_checks = res_bad["service_health"].get("failed_checks") or []
    assert len(failed_checks) == 1, failed_checks
    assert failed_checks[0]["reason_code"] == "OPEND_WATCHDOG_ENTRY_MISSING", failed_checks
    health_ops = [
        op
        for op in (res_bad.get("operations") or [])
        if op.get("operation") == "post_upgrade_service_health" and op.get("check") == "opend-login-check"
    ]
    assert len(health_ops) == 1 and health_ops[0]["attempts"] == 0, health_ops
    assert mods_bad == []
    assert len(comp_bad) == 1
