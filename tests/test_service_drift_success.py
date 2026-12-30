from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from src.application.service_drift import (
    _drift_summary, _service_drift_apply_failed, _summary_with_apply_errors,
)
from src.application.service_upgrade import (
    ServiceTransitionError, _reconcile_services_from_current_release, _service_reconcile_failed,
)
from src.interfaces.cli.service_ops import add_service_update_commands, handle_service_update_command


def _summary(**changes):
    facts = dict(
        expected_services=["options-monitor-tick-us.timer"],
        missing_required_units=[], missing_profile_units=[], missing_installed_units=[],
        extra_profile_units=[], extra_installed_units=[], extra_managed_units=[],
        extra_managed_files=[], mismatched_units=[], missing_managed_files=[],
        mismatched_managed_files=[], mode_mismatched_managed_files=[],
        activation_drift_units=[], activation_unknown_units=[], preserved_activation_units=[],
        activation_preservation_conflicts=[], execution_drift_units=[],
        profile_content_changed=False, compatibility_warning_count=0,
    )
    return _drift_summary(**(facts | changes))


@pytest.mark.parametrize("facts", [
    {"extra_installed_units": ["options-monitor-custom.service"]},
    {"compatibility_warning_count": 1},
])
def test_information_warnings_succeed_consistently(facts):
    summary = _summary(**facts)
    result = {"summary": summary, "apply_errors": []}
    assert summary["status"] == "warn"
    assert summary["error_count"] == 0
    assert summary["warning_count"] > 0
    assert summary["ok"] is True
    assert _service_drift_apply_failed(result) is False
    assert _service_reconcile_failed(result) is False


@pytest.mark.parametrize("category", [
    "missing_required_units", "missing_profile_units", "missing_installed_units",
    "extra_profile_units", "extra_managed_units", "extra_managed_files",
    "mismatched_units", "missing_managed_files", "mismatched_managed_files",
    "mode_mismatched_managed_files", "activation_drift_units", "activation_unknown_units",
    "activation_preservation_conflicts", "execution_drift_units", "profile_content_changed",
])
def test_every_unresolved_drift_category_blocks(category):
    facts = {category: True if category == "profile_content_changed" else ["unit"]}
    summary = _summary(**facts)
    result = {"summary": summary, "apply_errors": []}
    assert summary["status"] == "error"
    assert summary["error_count"] > 0
    assert summary["ok"] is False
    assert _service_drift_apply_failed(result) is True
    assert _service_reconcile_failed(result) is True


def test_apply_errors_override_information_success():
    summary = _summary(extra_installed_units=["custom.service"])
    failed = _summary_with_apply_errors(summary, ["reload failed"])
    result = {"summary": failed, "apply_errors": ["reload failed"]}
    assert failed["ok"] is False
    assert failed["status"] == "error"
    assert failed["apply_error_count"] == 1
    assert failed["warning_count"] == summary["warning_count"]
    assert _service_drift_apply_failed(result) is True
    assert _service_reconcile_failed(result) is True


@pytest.mark.parametrize("summary, expected_ok", [
    ({"ok": True, "status": "warn"}, True),
    ({"ok": False, "status": "warn"}, False),
    ({"status": "ok"}, False),
    ({"ok": "true", "status": "ok"}, False),
])
def test_consumers_use_owner_boolean_not_status(tmp_path, summary, expected_ok):
    result = {"summary": summary, "apply_errors": []}
    assert _service_drift_apply_failed(result) is (not expected_ok)
    assert _service_reconcile_failed(result) is (not expected_ok)
    parser = argparse.ArgumentParser()
    add_service_update_commands(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["service", "drift", "--runtime-root", str(tmp_path)])
    response = handle_service_update_command(args, service_drift_fn=lambda **_: result)
    assert response["ok"] is expected_ok
    exit_code = 0 if expected_ok else 2

    def child(command, **_kwargs):
        return subprocess.CompletedProcess(command, exit_code, stdout=json.dumps(response), stderr="")

    kwargs = dict(repo_link=tmp_path, target_dir=tmp_path, runtime=tmp_path,
                  activation_policy="ensure-active", run_cmd=child)
    if expected_ok:
        reconciled = _reconcile_services_from_current_release(**kwargs)
        assert _service_reconcile_failed(reconciled) is False
        assert reconciled["summary"]["status"] == "warn"
    else:
        with pytest.raises(ServiceTransitionError):
            _reconcile_services_from_current_release(**kwargs)


@pytest.fixture
def runtime_drift_query(tmp_path, monkeypatch, request):
    from src.application import service_drift as drift_owner
    from src.application.agent_tools import diagnostics, runtime_status_impl as status_owner
    from src.application.settings import EffectiveEnv
    from src.application.tool_execution import execute_tool

    root = tmp_path / "runtime"
    shared = root / "output_shared" / "state"
    (shared / "current").mkdir(parents=True)
    config_path = root / "config.us.json"
    data_path = root / "portfolio.runtime.json"
    env_path = root / "empty.env"
    config = {
        "accounts": ["fixture"],
        "portfolio": {"data_config": str(data_path)},
        "notifications": {},
        "trade_intake": {"enabled": False},
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    data_path.write_text("{}", encoding="utf-8")
    env_path.write_text("", encoding="utf-8")
    (shared / "last_run.json").write_text(
        json.dumps({"status": "ok", "no_send": True}), encoding="utf-8",
    )
    (shared / "current" / "tick_cron_last_result.us.current.json").write_text(
        json.dumps({"status": "ok"}), encoding="utf-8",
    )
    for name, path in {
        "OM_ENV_FILE": env_path,
        "OM_DATA_CONFIG": data_path,
        "OM_RUNTIME_ROOT": root,
        "OM_SYSTEMD_UNIT_ROOT": root / "units",
    }.items():
        monkeypatch.setenv(name, str(path))

    def load_config(*, config_key, config_path: str, require_identity):
        assert config_key == "us"
        assert Path(config_path) == root / "config.us.json"
        assert require_identity is False
        return Path(config_path), config

    def ledger_store(path):
        assert path == data_path
        return {"runtime_root": str(root)}

    def effective_env(*, repo_root, env_file, mask_path):
        assert repo_root == root
        assert env_file is None
        return (
            EffectiveEnv(values={}, sources={}, env_file=env_path, env_file_loaded=True),
            {"entries": {}, "warnings": [], "env_file_loaded": True},
        )

    monkeypatch.setattr(diagnostics, "repo_base", lambda: root)
    monkeypatch.setattr(diagnostics, "load_runtime_config", load_config)
    monkeypatch.setattr(status_owner, "ledger_store_payload", ledger_store)
    monkeypatch.setattr(status_owner, "build_wheel_activation_readiness", lambda **_: {})
    monkeypatch.setattr(status_owner, "build_effective_env_with_status", effective_env)
    monkeypatch.setattr(status_owner, "_bot_runtime_summary", lambda **_: {
        "config": {"enabled": False}, "llm": {"enabled": False}, "audit": {},
    })
    monkeypatch.setattr(status_owner, "build_channel_status", lambda **_: {"channels": {}})
    monkeypatch.setattr(status_owner, "_config_authority_payload", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(status_owner, "system_alert_delivery_status", lambda *_args, **_kwargs: {"status": "ok"})

    forbidden_calls = []

    def forbidden(name):
        def fail(*_args, **_kwargs):
            forbidden_calls.append(name)
            raise AssertionError(f"unexpected I/O boundary: {name}")
        return fail

    for name in (
        "preview_trade_intake_reconciliation_from_sqlite",
        "resolve_notification_delivery_route", "resolve_secret_status",
        "service_status_from_profile", "_tick_unit_execution_status",
    ):
        monkeypatch.setattr(status_owner, name, forbidden(name))
    if getattr(request, "param", None) != "actual-owner":
        for name in ("_expected_bundle_from_profile", "_effective_profile_with_legacy_feishu_credential"):
            monkeypatch.setattr(drift_owner, name, forbidden(name))
    for module in (status_owner, drift_owner):
        monkeypatch.setattr(module, "subprocess", SimpleNamespace(
            run=forbidden(f"{module.__name__}.subprocess.run"),
            TimeoutExpired=subprocess.TimeoutExpired,
        ))

    payload = {
        "config_key": "us", "config_path": str(config_path), "accounts": ["fixture"],
        "report_dir": str(root / "output_shared" / "reports"),
        "state_dir": str(shared), "shared_state_dir": str(shared),
        "accounts_root": str(root / "output_accounts"), "runs_root": str(root / "output_runs"),
        "include_service_status": False,
    }

    def inventory():
        return {
            path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
            for path in root.rglob("*")
        }

    def query(drift_result=None):
        before = inventory()
        config_before = deepcopy(config)
        observed = []

        def upstream(**kwargs):
            assert kwargs == {
                "repo_root": None, "runtime_root": root, "profile_path": None, "profile": None,
            }
            result = drift_owner.service_drift_status(**kwargs) if drift_result is None else drift_result
            observed.append((result, deepcopy(result)))
            return result

        monkeypatch.setattr(status_owner, "service_drift_status", upstream)
        envelope = execute_tool("runtime_status", payload)
        assert forbidden_calls == []
        assert inventory() == before
        assert config == config_before
        assert len(observed) == 1
        result, result_before = observed[0]
        assert result == result_before
        return envelope, result

    return root, query


def _assert_runtime_drift_result(envelope, source, *, warning_code=None):
    from src.application.runtime_status_cli import (
        format_runtime_status_journal_summary, format_runtime_status_summary,
    )

    assert envelope["ok"] is True
    assert envelope["error"] is None
    data = envelope["data"]
    codes = [warning_code] if warning_code else []
    assert data["summary"]["ok"] is (warning_code is None)
    assert data["summary"]["warning_codes"] == codes
    assert data["summary"]["warning_count"] == len(codes)
    assert envelope["warnings"] == [f"runtime_status:{code}" for code in codes]
    owner_summary = source["summary"]
    public_summary = data["service_drift"]["summary"]
    assert public_summary == {
        **{key: owner_summary[key] for key in ("ok", "status", "warning_count", "error_count")
           if key in owner_summary},
        "missing_installed_count": len(source.get("missing_installed_units") or []),
        "missing_required_count": len(source.get("missing_required_units") or []),
    }
    overall = "OK" if warning_code is None else "FAIL"
    formatted = [format_runtime_status_summary(envelope), format_runtime_status_journal_summary(envelope)]
    for output in formatted:
        assert f"overall: {overall}" in output
        assert f"service drift: status={owner_summary['status']}" in output
    return json.dumps({"data": data, "warnings": envelope["warnings"]}), formatted


@pytest.mark.parametrize("facts, owner_ok, owner_status, count", [
    pytest.param({}, True, "ok", 0, id="clean"),
    pytest.param({"mismatched_units": ["PRIVATE_DRIFT_UNIT"]}, False, "error", 1, id="mismatched-unit"),
    pytest.param({"missing_managed_files": ["PRIVATE_DRIFT_FILE"]}, False, "error", 1, id="missing-managed-file"),
    pytest.param({"execution_drift_units": ["PRIVATE_DRIFT_UNIT"]}, False, "error", 1, id="execution-drift"),
    pytest.param({"extra_installed_units": ["PRIVATE_DRIFT_UNIT"]}, True, "warn", 1, id="extra-unowned-unit"),
    pytest.param({"compatibility_warning_count": 1}, True, "warn", 1, id="compatibility-warning"),
])
def test_runtime_status_retains_canonical_drift(runtime_drift_query, facts, owner_ok, owner_status, count):
    root, query = runtime_drift_query
    summary = _summary(**facts)
    assert summary["ok"] is owner_ok
    assert summary["status"] == owner_status
    assert summary["warning_count"] == count
    assert summary["error_count"] == (0 if owner_ok else 1)
    envelope, source = query({**facts, "summary": summary, "profile_path": str(root / "private-profile.json")})
    public_json, formatted = _assert_runtime_drift_result(
        envelope, source, warning_code="SERVICE_DRIFT" if count else None,
    )
    for output in [public_json, *formatted]:
        assert "PRIVATE_DRIFT" not in output
        assert str(root / "private-profile.json") not in output


@pytest.mark.parametrize("summary", [
    pytest.param({"ok": False, "status": "ok"}, id="false"),
    pytest.param({"status": "ok"}, id="missing"),
    pytest.param({"ok": "true", "status": "ok"}, id="string"),
    pytest.param({"ok": 1, "status": "ok"}, id="numeric"),
])
def test_runtime_status_requires_boolean_drift_success(runtime_drift_query, summary):
    # Invalid owner-success controls are distinct from canonical producer cases above.
    _root, query = runtime_drift_query
    envelope, source = query({"summary": summary})
    _assert_runtime_drift_result(envelope, source, warning_code="SERVICE_DRIFT")


@pytest.mark.parametrize("summary_has_required", [
    pytest.param(True, id="summary"), pytest.param(False, id="top-level-fallback"),
])
def test_runtime_status_required_drift_warning_takes_priority(runtime_drift_query, summary_has_required):
    _root, query = runtime_drift_query
    missing = ["PRIVATE_REQUIRED_UNIT"]
    summary = _summary(missing_required_units=missing, activation_unknown_units=["PRIVATE_UNKNOWN_UNIT"])
    if not summary_has_required:
        summary.pop("missing_required_units")
    envelope, source = query({
        "summary": summary, "missing_required_units": missing,
        "activation_unknown_units": ["PRIVATE_UNKNOWN_UNIT"],
    })
    public_json, formatted = _assert_runtime_drift_result(
        envelope, source, warning_code="SERVICE_DRIFT_REQUIRED_UNIT_MISSING",
    )
    assert envelope["data"]["service_drift"]["summary"]["missing_required_count"] == 1
    for output in [public_json, *formatted]:
        assert "PRIVATE_REQUIRED_UNIT" not in output
        assert "PRIVATE_UNKNOWN_UNIT" not in output


@pytest.mark.parametrize("provider, profile, reason", [
    pytest.param("", {}, "service_profile_missing", id="missing-profile"),
    pytest.param("unsupported", {}, "unsupported_service_provider", id="unsupported-provider"),
    pytest.param("systemd", {"services": []}, "service_profile_has_no_services", id="empty-services"),
    pytest.param("launchd", {"services": []}, "service_profile_has_no_services", id="empty-launchd"),
    pytest.param("systemd", {"services": [], "feishu_ws": {"enabled": False},
                              "wechat_clawbot": {"enabled": False}},
                 "service_profile_has_no_services", id="disabled-empty-services"),
])
def test_runtime_status_keeps_actual_skipped_drift_healthy(runtime_drift_query, provider, profile, reason):
    from src.application.service_drift import _build_drift

    root, query = runtime_drift_query
    source = _build_drift({
        "profile": profile, "profile_on_disk": profile, "provider": provider,
        "profile_path": root / "service.profile.json", "repo_root": root, "runtime_root": root,
        "systemd_unit_root": root / "units", "activation_policy": "ensure-active",
        "preserved_activation_states": {},
    })
    assert source["reason"] == reason
    assert source["summary"] == {
        "ok": True, "status": "skipped", "error_count": 0, "warning_count": 0,
        "activation_unknown_count": 0,
    }
    assert source["activation_unknown_units"] == []
    envelope, source = query(source)
    _assert_runtime_drift_result(envelope, source)
    assert envelope["data"]["service_drift"]["reason"] == reason


def test_runtime_status_retains_real_drift_check_exception(runtime_drift_query, monkeypatch):
    from src.application import service_drift as drift_owner

    root, query = runtime_drift_query
    calls = []
    private_path = root / "PRIVATE_DRIFT_EXCEPTION"

    def fail_before_io(**kwargs):
        calls.append(kwargs)
        assert kwargs["runtime_root"] == root
        assert kwargs["repo_root"] is None
        assert kwargs["profile_path"] is None
        assert kwargs["profile"] is None
        raise PermissionError(f"synthetic unreadable profile: {private_path}")

    monkeypatch.setattr(drift_owner, "_load_profile_and_paths", fail_before_io)
    envelope, source = query()
    assert len(calls) == 1
    assert source["reason"] == "service_drift_check_failed"
    assert source["error"] == f"PermissionError: synthetic unreadable profile: {private_path}"
    assert source["summary"]["ok"] is False
    assert source["summary"]["status"] == "error"
    assert source["summary"]["error_count"] == 1
    assert source["summary"]["activation_unknown_count"] == 0
    assert source["activation_unknown_units"] == []
    public_json, formatted = _assert_runtime_drift_result(envelope, source, warning_code="SERVICE_DRIFT")
    assert envelope["data"]["service_drift"]["reason"] == "service_drift_check_failed"
    for output in [public_json, *formatted]:
        assert "PRIVATE_DRIFT_EXCEPTION" not in output
        assert "PermissionError" not in output
        assert str(private_path) not in output


@pytest.mark.parametrize("runtime_drift_query", ["actual-owner"], indirect=True)
def test_runtime_status_retains_actual_unknown_drift(runtime_drift_query, tmp_path, monkeypatch):
    from src.application.service_drift import service_drift
    from tests.service_deploy_test_support import _synthetic_drift_context

    _root, query = runtime_drift_query
    target = "options-monitor-projection-verify.timer"
    with monkeypatch.context() as producer_patch:
        fixture = _synthetic_drift_context(producer_patch, tmp_path / "producer")
        calls = []

        def run_cmd(command, **kwargs):
            command = list(command)
            calls.append(command)
            if (kwargs != {"capture_output": True, "text": True, "timeout": 60, "check": False}
                    or len(command) != 3 or command[0] != "systemctl"
                    or command[1] not in {"is-enabled", "is-active"}
                    or command[2] not in fixture["timers"]):
                fixture["fail"]("unexpected producer query")()
            value = "enabled" if command[1] == "is-enabled" else "active"
            if command[1:] == ["is-active", target]:
                value = ""
            return subprocess.CompletedProcess(command, 0, stdout=value, stderr="")

        before = fixture["inventory"]()
        source = service_drift(
            repo_root=fixture["repo"], runtime_root=fixture["runtime"],
            profile_path=fixture["profile_path"], systemd_unit_root=fixture["units"], run_cmd=run_cmd,
        )
        assert fixture["forbidden"] == []
        assert fixture["inventory"]() == before
    assert ["systemctl", "is-active", target] in calls
    assert source["activation_unknown_units"] == [target]
    assert source["summary"]["activation_unknown_count"] == 1
    assert source["summary"]["error_count"] == source["summary"]["warning_count"] == 1
    assert source["summary"]["ok"] is False and source["summary"]["status"] == "error"
    assert source["profile_content_changed"] is False
    original = deepcopy(source)
    envelope, observed = query(source)
    assert observed is source and observed == original
    public_json, formatted = _assert_runtime_drift_result(envelope, observed, warning_code="SERVICE_DRIFT")
    for output in [public_json, *formatted]:
        assert target not in output
        assert source["profile_path"] not in output
    assert fixture["inventory"]() == before


@pytest.mark.parametrize("include_timer", [
    pytest.param(False, id="credential-only"), pytest.param(True, id="credential-and-timer"),
])
def test_secret_migration_unknown_filter_preserves_credential_exclusion(include_timer):
    from src.application.service_drift import FEISHU_AGENT_CREDENTIAL_SERVICE, _unrelated_secret_migration_drift

    timer = "options-monitor-projection-verify.timer"
    units = [FEISHU_AGENT_CREDENTIAL_SERVICE, *([timer] if include_timer else [])]
    source = {"activation_unknown_units": units}
    before = deepcopy(source)
    result = _unrelated_secret_migration_drift(source)
    assert result == ({"activation_unknown_units": [timer]} if include_timer else {})
    assert source == before


@pytest.mark.parametrize("action", ["is-active", "is-enabled", "show"])
def test_systemctl_status_queries_never_use_sudo(action):
    from src.application.service_drift import _run_systemctl

    calls = []
    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=1, stdout="", stderr="Access denied")

    ctx = {"profile": {"deploy_user": "liuxie"}}
    result = _run_systemctl(ctx, [action, "options-monitor-upgrade.timer"], run_cmd=runner)
    assert result["ok"] is False
    assert calls == [["systemctl", action, "options-monitor-upgrade.timer"]]

    _run_systemctl(ctx, ["restart", "options-monitor-feishu-ws.service"], run_cmd=runner)
    assert calls[-1] == ["sudo", "-n", "systemctl", "restart", "options-monitor-feishu-ws.service"]


def test_auto_upgrade_disable_and_enable_converge_profile_and_retire_units(
    tmp_path: Path,
) -> None:
    import os
    from datetime import datetime, timezone

    from src.application.quality.runtime_checks import build_runtime_checks
    from src.application.service_deploy import load_service_profile, render_service_bundle
    from src.application.service_drift import service_drift, set_service_auto_upgrade
    from tests.service_deploy_test_support import _write_systemd_units_from_bundle

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    units = tmp_path / "units"
    repo.mkdir()
    runtime.mkdir()
    bundle = render_service_bundle(
        target="systemd",
        repo_root=repo,
        runtime_root=runtime,
        accounts=["lx"],
        markets=["us"],
        config_paths={"us": runtime / "config.us.json"},
        include_auto_upgrade=True,
    )
    _write_systemd_units_from_bundle(bundle, units)
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(
        next(item["content"] for item in bundle["files"] if item["kind"] == "service_profile"),
        encoding="utf-8",
    )

    state = {
        "options-monitor-upgrade.timer": ("disabled", "inactive"),
    }
    systemctl_calls: list[list[str]] = []

    def run_cmd(command, **_kwargs):
        cmd = list(command)
        systemctl_calls.append(cmd)
        action = cmd[-2] if len(cmd) >= 2 and cmd[-2] in {"is-enabled", "is-active"} else None
        if action == "is-enabled":
            enabled_val = state.get(cmd[-1], ("enabled", "active"))[0]
            return subprocess.CompletedProcess(cmd, 0 if enabled_val == "enabled" else 1, stdout=enabled_val, stderr="")
        if action == "is-active":
            active_val = state.get(cmd[-1], ("enabled", "active"))[1]
            return subprocess.CompletedProcess(cmd, 0 if active_val == "active" else 3, stdout=active_val, stderr="")
        if "enable" in cmd and "--now" in cmd:
            state[cmd[-1]] = ("enabled", "active")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "disable" in cmd and "--now" in cmd:
            state[cmd[-1]] = ("disabled", "inactive")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    # RT-OM-003 stays strictly fail-closed while upgrade timer is inactive in profile.
    now = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
    rt_checks = build_runtime_checks(
        runtime_statuses=[
            {
                "service_profile": {
                    "services": [
                        {"name": "options-monitor-trade-intake.service", "status": "ok", "stdout": "active"},
                        {"name": "options-monitor-upgrade.timer", "status": "warn", "stdout": "inactive"},
                    ]
                }
            }
        ],
        observed_at_utc=now.isoformat(),
        now=now,
    )
    rt003 = next(item for item in rt_checks if item["check_id"] == "RT-OM-003")
    assert rt003["status"] == "fail"
    assert rt003["reason_code"] == "TIMER_INACTIVE"

    # Dry-run disable previews retirement without mutating files or systemd.
    preview = set_service_auto_upgrade(
        enabled=False,
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        confirm=False,
        systemd_unit_root=units,
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert preview["ok"] is True
    assert preview["status"] == "dry_run"
    assert preview["changed"] is False
    assert preview["target_drift"]["extra_managed_units"] == [
        "options-monitor-upgrade.service",
        "options-monitor-upgrade.timer",
    ]
    assert (units / "options-monitor-upgrade.timer").is_file()
    assert not any("disable" in cmd or "daemon-reload" in cmd for cmd in systemctl_calls)

    # Confirmed disable updates profile and retires timer before service.
    systemctl_calls.clear()
    disabled = set_service_auto_upgrade(
        enabled=False,
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        confirm=True,
        systemd_unit_root=units,
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert disabled["ok"] is True
    assert disabled["status"] == "disabled"
    assert disabled["changed"] is True
    assert Path(disabled["backup_path"]).is_file()
    assert not (units / "options-monitor-upgrade.timer").exists()
    assert not (units / "options-monitor-upgrade.service").exists()
    disable_targets = [cmd[-1] for cmd in systemctl_calls if "disable" in cmd]
    assert disable_targets == [
        "options-monitor-upgrade.timer",
        "options-monitor-upgrade.service",
    ]
    updated_profile = load_service_profile(profile_path)
    assert "auto_upgrade" not in updated_profile
    assert all("upgrade" not in item["name"] for item in updated_profile["services"])

    # Clean post-disable drift and idempotent re-run.
    clean_drift = service_drift(
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        systemd_unit_root=units,
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert clean_drift["summary"]["ok"] is True

    again = set_service_auto_upgrade(
        enabled=False,
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        confirm=True,
        systemd_unit_root=units,
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert again["ok"] is True
    assert again["status"] == "already_converged"
    assert again["changed"] is False

    # Re-enable installs and activates upgrade timer cleanly.
    enabled = set_service_auto_upgrade(
        enabled=True,
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        confirm=True,
        systemd_unit_root=units,
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert enabled["ok"] is True
    assert enabled["status"] == "enabled"
    assert enabled["changed"] is True
    assert (units / "options-monitor-upgrade.timer").is_file()
    assert (units / "options-monitor-upgrade.service").is_file()
    re_enabled_profile = load_service_profile(profile_path)
    assert re_enabled_profile["auto_upgrade"]["enabled"] is True


def test_cli_service_auto_upgrade_dispatches_dry_run_and_confirm(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    add_service_update_commands(parser.add_subparsers(dest="command"))
    captured: list[dict[str, object]] = []

    def fake_toggle(**kwargs):
        captured.append(kwargs)
        return {
            "ok": True,
            "status": "disabled" if kwargs["confirm"] else "dry_run",
            "changed": bool(kwargs["confirm"]),
            "backup_path": str(tmp_path / "profile.bak") if kwargs["confirm"] else None,
        }

    dry_args = parser.parse_args(["service", "auto-upgrade", "--disable", "--runtime-root", str(tmp_path)])
    dry_resp = handle_service_update_command(dry_args, set_service_auto_upgrade_fn=fake_toggle)
    assert dry_resp["tool_name"] == "service.auto-upgrade"
    assert dry_resp["ok"] is True
    assert dry_resp["data"]["dry_run"] is True
    assert dry_resp["data"]["write_applied"] is False
    assert captured[-1]["enabled"] is False
    assert captured[-1]["confirm"] is False

    confirm_args = parser.parse_args(["service", "auto-upgrade", "--enable", "--runtime-root", str(tmp_path), "--confirm"])
    confirm_resp = handle_service_update_command(confirm_args, set_service_auto_upgrade_fn=fake_toggle)
    assert confirm_resp["ok"] is True
    assert confirm_resp["data"]["dry_run"] is False
    assert confirm_resp["data"]["write_applied"] is True
    assert captured[-1]["enabled"] is True
    assert captured[-1]["confirm"] is True


@pytest.mark.parametrize("bad_flag", ["--yes", "--conf"])
def test_cli_service_auto_upgrade_rejects_yes_and_abbreviated_confirm(
    tmp_path: Path, bad_flag: str
) -> None:
    from src.interfaces.cli import main as cli

    with pytest.raises(SystemExit) as excinfo:
        cli.parse_args(
            ["service", "auto-upgrade", "--disable", "--runtime-root", str(tmp_path), bad_flag]
        )
    assert excinfo.value.code == 2


def _make_systemd_auto_upgrade_fixture(
    tmp_path: Path, *, include_auto_upgrade: bool = True, use_repo_symlink: bool = False
) -> dict[str, Path]:
    from src.application.service_deploy import render_service_bundle
    from tests.service_deploy_test_support import _write_systemd_units_from_bundle

    if use_repo_symlink:
        release = tmp_path / "releases" / "v1"
        release.mkdir(parents=True)
        repo = tmp_path / "current"
        repo.symlink_to(release, target_is_directory=True)
    else:
        repo = tmp_path / "repo"
        repo.mkdir()
    runtime = tmp_path / "runtime"
    units = tmp_path / "units"
    runtime.mkdir()
    bundle = render_service_bundle(
        target="systemd",
        repo_root=repo,
        runtime_root=runtime,
        accounts=["lx"],
        markets=["us"],
        config_paths={"us": runtime / "config.us.json"},
        include_auto_upgrade=include_auto_upgrade,
    )
    _write_systemd_units_from_bundle(bundle, units)
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(
        next(item["content"] for item in bundle["files"] if item["kind"] == "service_profile"),
        encoding="utf-8",
    )
    return {"repo": repo, "runtime": runtime, "units": units, "profile_path": profile_path}


def test_auto_upgrade_profile_write_enospc_preserves_profile_and_aborts_unit_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import os
    from src.application import service_drift as drift_mod

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)
    original_bytes = fx["profile_path"].read_bytes()
    real_fdopen = os.fdopen
    systemctl_calls: list[list[str]] = []

    class _EnospcHandle:
        def __init__(self, inner) -> None:
            self._inner = inner

        def fileno(self) -> int:
            return self._inner.fileno()

        def write(self, data: bytes) -> int:
            self._inner.write(data[:10])
            self._inner.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self) -> None:
            self._inner.flush()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    def fail_enospc_fdopen(fd, mode="r", *args, **kwargs):
        handle = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "wb":
            return _EnospcHandle(handle)
        return handle

    monkeypatch.setattr(drift_mod.os, "fdopen", fail_enospc_fdopen)

    def run_cmd(command, **_kwargs):
        systemctl_calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    out = drift_mod.set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert out["ok"] is False
    assert out["reason"] == "service_profile_write_failed"
    assert fx["profile_path"].read_bytes() == original_bytes
    assert (fx["units"] / "options-monitor-upgrade.timer").is_file()
    assert (fx["units"] / "options-monitor-upgrade.service").is_file()
    assert systemctl_calls == []
    # Temporary file must be cleaned up.
    assert not list(fx["runtime"].glob(".service.profile.json.tmp-*"))


def test_auto_upgrade_timer_retire_failure_blocks_service_delete_and_rolls_back_profile(
    tmp_path: Path,
) -> None:
    import os
    from src.application.service_drift import set_service_auto_upgrade

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)
    original_bytes = fx["profile_path"].read_bytes()
    systemctl_calls: list[list[str]] = []

    def failing_timer_disable(command, **_kwargs):
        cmd = list(command)
        systemctl_calls.append(cmd)
        if cmd[-2:] == ["--now", "options-monitor-upgrade.timer"] or (
            "disable" in cmd and cmd[-1] == "options-monitor-upgrade.timer"
        ):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed to stop timer")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=failing_timer_disable,
    )
    assert out["ok"] is False
    assert out["status"] == "rolled_back"
    assert out["reason"] == "auto_upgrade_retire_failed"
    assert out["rollback"]["ok"] is True
    assert fx["profile_path"].read_bytes() == original_bytes
    assert (fx["units"] / "options-monitor-upgrade.timer").is_file()
    assert (fx["units"] / "options-monitor-upgrade.service").is_file()
    assert not any("options-monitor-upgrade.service" in cmd for cmd in systemctl_calls)
    assert not any("daemon-reload" in cmd for cmd in systemctl_calls)


def test_auto_upgrade_isolated_unit_root_without_run_cmd_never_calls_host_systemctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from src.application import service_drift as drift_mod

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)

    def forbidden_subprocess(*args, **kwargs):
        raise AssertionError(f"unexpected host subprocess call: {args!r}")

    monkeypatch.setattr(drift_mod.subprocess, "run", forbidden_subprocess)

    preview = drift_mod.set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=False,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=None,
    )
    assert preview["ok"] is True
    assert preview["status"] == "dry_run"

    applied = drift_mod.set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=None,
    )
    assert applied["ok"] is True
    assert applied["status"] == "disabled"
    assert not (fx["units"] / "options-monitor-upgrade.timer").exists()
    assert not (fx["units"] / "options-monitor-upgrade.service").exists()


def test_auto_upgrade_rejects_cross_instance_runtime_root_and_symlink_profile_but_allows_repo_symlink(
    tmp_path: Path,
) -> None:
    import os
    from src.application.service_drift import set_service_auto_upgrade

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True, use_repo_symlink=True)
    original_bytes = fx["profile_path"].read_bytes()
    other_runtime = tmp_path / "other_runtime"
    other_runtime.mkdir()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("systemctl must not be called on rejected profile")

    # Cross-instance runtime_root mismatch must fail closed with zero side effects.
    mismatch = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=other_runtime,
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        run_cmd=forbidden,
    )
    assert mismatch["ok"] is False
    assert mismatch["reason"] == "service_instance_conflict"
    assert fx["profile_path"].read_bytes() == original_bytes
    assert not list(fx["runtime"].glob("*.bak"))

    # Symlink profile_path must fail closed with zero side effects.
    link_profile = tmp_path / "link.json"
    link_profile.symlink_to(fx["profile_path"])
    symlink_res = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=link_profile,
        confirm=True,
        systemd_unit_root=fx["units"],
        run_cmd=forbidden,
    )
    assert symlink_res["ok"] is False
    assert symlink_res["reason"] == "service_path_unsafe"
    assert fx["profile_path"].read_bytes() == original_bytes
    assert not list(fx["runtime"].glob("*.bak"))

    # Legal repo symlink (current -> releases/v1) with matching runtime_root succeeds.
    ok_preview = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=False,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=None,
    )
    assert ok_preview["ok"] is True
    assert ok_preview["status"] == "dry_run"


def test_auto_upgrade_toggle_never_touches_unrelated_masked_timer(tmp_path: Path) -> None:
    import os
    from src.application.service_drift import set_service_auto_upgrade

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)
    calls: list[list[str]] = []

    def run_cmd(command, **_kwargs):
        cmd = list(command)
        calls.append(cmd)
        if "options-monitor-tick-us.timer" in cmd:
            raise AssertionError(f"unrelated masked timer must never be touched: {cmd}")
        if "is-enabled" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="disabled\n", stderr="")
        if "is-active" in cmd:
            return subprocess.CompletedProcess(cmd, 3, stdout="inactive\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    disabled = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert disabled["ok"] is True
    assert disabled["status"] == "disabled"

    enabled = set_service_auto_upgrade(
        enabled=True,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=run_cmd,
    )
    assert enabled["ok"] is True
    assert enabled["status"] == "enabled"
    assert calls and all("tick-us" not in " ".join(cmd) for cmd in calls)


def test_auto_upgrade_toggle_rejects_launchd_fail_closed(tmp_path: Path) -> None:
    from src.application.service_deploy import render_service_bundle
    from src.application.service_drift import set_service_auto_upgrade

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    repo.mkdir()
    runtime.mkdir()
    bundle = render_service_bundle(
        target="launchd",
        repo_root=repo,
        runtime_root=runtime,
        accounts=["lx"],
        markets=["us"],
        include_auto_upgrade=False,
    )
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(
        next(item["content"] for item in bundle["files"] if item["kind"] == "service_profile"),
        encoding="utf-8",
    )
    original_bytes = profile_path.read_bytes()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("launchctl must not be called for unsupported launchd toggle")

    res = set_service_auto_upgrade(
        enabled=True,
        repo_root=repo,
        runtime_root=runtime,
        profile_path=profile_path,
        confirm=True,
        run_cmd=forbidden,
    )
    assert res["ok"] is False
    assert res["supported"] is False
    assert res["status"] == "blocked"
    assert res["reason"] == "auto_upgrade_toggle_requires_systemd"
    assert profile_path.read_bytes() == original_bytes
    assert not list(runtime.glob("*.bak"))


def test_auto_upgrade_rollback_restores_and_verifies_timer_state_on_service_retire_failure(
    tmp_path: Path,
) -> None:
    import os
    from src.application.service_drift import set_service_auto_upgrade

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)
    original_bytes = fx["profile_path"].read_bytes()
    timer_state = {"enabled": "enabled", "active": "active"}
    calls: list[list[str]] = []

    def stateful_runner(command, **_kwargs):
        cmd = list(command)
        calls.append(cmd)
        if "is-enabled" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            rc = 0 if timer_state["enabled"] == "enabled" else 1
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{timer_state['enabled']}\n", stderr="")
        if "is-active" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            rc = 0 if timer_state["active"] == "active" else 3
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{timer_state['active']}\n", stderr="")
        if "disable" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            timer_state["enabled"] = "disabled"
            timer_state["active"] = "inactive"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "disable" in cmd and cmd[-1] == "options-monitor-upgrade.service":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="service stop failed")
        if "enable" in cmd and "--now" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            timer_state["enabled"] = "enabled"
            timer_state["active"] = "active"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=stateful_runner,
    )
    assert out["ok"] is False
    assert out["status"] == "rolled_back"
    assert out["rollback"]["ok"] is True
    assert out["changed"] is False
    assert timer_state == {"enabled": "enabled", "active": "active"}
    assert fx["profile_path"].read_bytes() == original_bytes
    assert (fx["units"] / "options-monitor-upgrade.timer").is_file()
    assert (fx["units"] / "options-monitor-upgrade.service").is_file()
    assert any(
        "enable" in cmd and "--now" in cmd and cmd[-1] == "options-monitor-upgrade.timer"
        for cmd in calls
    )


def test_auto_upgrade_rollback_marks_rollback_failed_when_timer_state_not_restored(
    tmp_path: Path,
) -> None:
    import os
    from src.application.service_drift import set_service_auto_upgrade

    fx = _make_systemd_auto_upgrade_fixture(tmp_path, include_auto_upgrade=True)
    timer_state = {"enabled": "enabled", "active": "active"}

    def broken_restore_runner(command, **_kwargs):
        cmd = list(command)
        if "is-enabled" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            rc = 0 if timer_state["enabled"] == "enabled" else 1
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{timer_state['enabled']}\n", stderr="")
        if "is-active" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            rc = 0 if timer_state["active"] == "active" else 3
            return subprocess.CompletedProcess(cmd, rc, stdout=f"{timer_state['active']}\n", stderr="")
        if "disable" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            timer_state["enabled"] = "disabled"
            timer_state["active"] = "inactive"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "disable" in cmd and cmd[-1] == "options-monitor-upgrade.service":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="service stop failed")
        if "enable" in cmd and "--now" in cmd and cmd[-1] == "options-monitor-upgrade.timer":
            # Simulate systemctl returning 0 while failing to actually reactivate timer.
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    out = set_service_auto_upgrade(
        enabled=False,
        repo_root=fx["repo"],
        runtime_root=fx["runtime"],
        profile_path=fx["profile_path"],
        confirm=True,
        systemd_unit_root=fx["units"],
        managed_root_uid=os.getuid(),
        managed_root_gid=os.getgid(),
        run_cmd=broken_restore_runner,
    )
    assert out["ok"] is False
    assert out["status"] == "rollback_failed"
    assert out["rollback"]["ok"] is False
    assert out["changed"] is True
    assert any("verify options-monitor-upgrade.timer" in err for err in out["rollback"]["errors"])


def test_auto_upgrade_readonly_isolated_unit_root_never_calls_host_sudo_on_disable_or_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from src.application import service_drift as drift_mod

    host_calls: list[list[str]] = []

    def forbidden_subprocess(command, *args, **kwargs):
        host_calls.append(list(command) if isinstance(command, (list, tuple)) else [str(command)])
        raise AssertionError(f"unexpected host subprocess call: {command!r}")

    monkeypatch.setattr(drift_mod.subprocess, "run", forbidden_subprocess)

    # Direction 1: disable against chmod 0555 isolated unit root must not call `sudo -n rm`.
    disable_dir = tmp_path / "disable_case"
    disable_dir.mkdir()
    fx_disable = _make_systemd_auto_upgrade_fixture(disable_dir, include_auto_upgrade=True)
    disable_orig = fx_disable["profile_path"].read_bytes()
    fx_disable["units"].chmod(0o555)
    try:
        out_disable = drift_mod.set_service_auto_upgrade(
            enabled=False,
            repo_root=fx_disable["repo"],
            runtime_root=fx_disable["runtime"],
            profile_path=fx_disable["profile_path"],
            confirm=True,
            systemd_unit_root=fx_disable["units"],
            managed_root_uid=os.getuid(),
            managed_root_gid=os.getgid(),
            run_cmd=None,
        )
    finally:
        fx_disable["units"].chmod(0o755)

    assert host_calls == []
    assert out_disable["ok"] is False
    assert out_disable["status"] == "rolled_back"
    assert out_disable["reason"] == "auto_upgrade_retire_failed"
    assert out_disable["rollback"]["ok"] is True
    assert fx_disable["profile_path"].read_bytes() == disable_orig

    # Direction 2: enable against chmod 0555 isolated unit root must not call `sudo -n install -d`.
    enable_dir = tmp_path / "enable_case"
    enable_dir.mkdir()
    fx_enable = _make_systemd_auto_upgrade_fixture(enable_dir, include_auto_upgrade=False)
    enable_orig = fx_enable["profile_path"].read_bytes()
    fx_enable["units"].chmod(0o555)
    try:
        out_enable = drift_mod.set_service_auto_upgrade(
            enabled=True,
            repo_root=fx_enable["repo"],
            runtime_root=fx_enable["runtime"],
            profile_path=fx_enable["profile_path"],
            confirm=True,
            systemd_unit_root=fx_enable["units"],
            managed_root_uid=os.getuid(),
            managed_root_gid=os.getgid(),
            run_cmd=None,
        )
    finally:
        fx_enable["units"].chmod(0o755)

    assert host_calls == []
    assert out_enable["ok"] is False
    assert out_enable["status"] == "rolled_back"
    assert out_enable["reason"] == "auto_upgrade_unit_write_failed"
    assert out_enable["rollback"]["ok"] is True
    assert fx_enable["profile_path"].read_bytes() == enable_orig
