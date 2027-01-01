from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import release_acceptance as acceptance
from src.application import agent_tool_contracts, plugin_runtime, service_deploy, service_upgrade


@pytest.fixture
def target(tmp_path):
    repo, runtime = tmp_path / "stable", tmp_path / "runtime"
    repo.mkdir()
    runtime.mkdir()
    (repo / "VERSION").write_text("1.0.0\n")
    profile = {"service_provider": "systemd", "runtime_root": str(runtime),
               "restart": {"services": ["options-monitor-trade-intake.service"]},
               "env_file": "/fixture/private.env", "app_secret": "PROFILE_SECRET_MARKER"}
    (runtime / "service.profile.json").write_text(json.dumps(profile))
    state = SimpleNamespace(calls=[], rows=[], timers={}, timer_names=None, timer_rows=None,
        service_overrides={}, verify=None, drift=None, failed="", timeout=None, health_failure=False)
    for i in range(5):
        name = f"options-monitor-fixture-{i}.timer"
        state.timers[name] = {key: "" for key in acceptance.TIMER_PROPERTIES}
        state.timers[name].update(Id=name, LoadState="loaded", UnitFileState="enabled" if i == 4 else "disabled",
            ActiveState="active" if i == 4 else "inactive", SubState="waiting" if i == 4 else "dead", Result="success")

    def update(version):
        (repo / "VERSION").write_text(version)
        (runtime / "upgrade_status.json").write_text(json.dumps({"ok": True, "status": "ok", "target_version": version,
            "runtime_prepare": {"duration_seconds": 12 if version == "1.0.0" else 2,
                "dependency_hash": "same-dependencies", "installer": "cache", "venv_reused": True,
                "password": "METRICS_SECRET_MARKER"}, "operations": ["STATUS_SECRET_MARKER"]}))
        state.rows = []
        for key, item in plugin_runtime.PLUGINS.items():
            installed = key not in {"wechat", "broker-longbridge"}
            source = ("managed" if key in {"feishu", "market-opend", "broker-futu"} else "release_source") if installed else None
            state.rows.append({"id": key, "distribution": item["distribution"], "installed": installed,
                "compatible": True if installed else None, "version": version if source == "managed" else "0.1.0" if installed else None,
                "source": source, "status": "installed" if installed else "not_installed"})

    update("1.0.0")
    def owner_inventory(**kwargs):
        assert kwargs["repo_root"] == repo.resolve()
        return {"ok": all(row.get("status") not in {"invalid", "incompatible"} for row in state.rows), "plugins": deepcopy(state.rows)}

    owners = SimpleNamespace(runtime=plugin_runtime, contracts=agent_tool_contracts, deploy=service_deploy,
        distribution=SimpleNamespace(list_plugins=owner_inventory), upgrade=SimpleNamespace(
            load_upgrade_status=service_upgrade.load_upgrade_status, upgrade_status_path=service_upgrade.upgrade_status_path,
            _restart_service_names=service_upgrade._restart_service_names,
            _child_env_from_profile=service_upgrade._child_env_from_profile,
            _post_upgrade_service_health=service_upgrade._post_upgrade_service_health))

    def properties(rows):
        return "\n\n".join("\n".join(f"{key}={value}" for key, value in row.items()) for row in rows) + "\n"

    def envelope(name, data):
        return {"schema_version": agent_tool_contracts.SCHEMA_VERSION, "tool_name": name, "ok": True,
                "data": data, "warnings": [], "error": None}

    def runner(command, **kwargs):
        state.calls.append((list(command), kwargs))
        assert "PYTHONPATH" not in kwargs["env"] and "PYTHONHOME" not in kwargs["env"]
        assert kwargs["env"]["OM_PYTHON"] == sys.executable
        assert kwargs["timeout"] > 0
        rc, output = 0, ""
        if state.timeout and state.timeout in command:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"wss://fixture/ws?token=URL_SECRET_MARKER",
                stderr=b'Authorization: Bearer HEADER_SECRET_MARKER\napp_secret="STDERR_SECRET_MARKER"')
        if command[0] == "systemctl":
            if command[1] == "list-unit-files":
                output = "\n".join(name + " disabled disabled" for name in
                    (state.timer_names if state.timer_names is not None else state.timers))
            elif command[1] == "show":
                names = [item for item in command if item.endswith((".timer", ".service"))]
                assert names, "Never issue unqualified systemctl show"
                if "UnitFileState" in command[3]:
                    output = properties(state.timer_rows if state.timer_rows is not None else [state.timers[name] for name in names])
                else:
                    rows = []
                    for name in names:
                        row = dict(Id=name, LoadState="loaded", ActiveState="active", SubState="running", Result="success",
                            ExecMainStatus="0", MainPID="4242", NRestarts="3", WorkingDirectory=str(repo))
                        row.update(state.service_overrides)
                        rows.append(row)
                    output = properties(rows)
            elif command[1] in {"is-active", "is-enabled"}:
                rc = 3 if state.health_failure else 0
                output = "active" if command[1] == "is-active" else "enabled"
            elif command[1] == "--failed":
                output = state.failed
            else:
                raise AssertionError(command)
        elif "inbound" in command and "feishu-ws" in command and "--check" in command:
            output = json.dumps({"ok": True})  # canonical channel probe, never executed here
        elif command[1:3] == ["-m", "pip"]:
            assert command == [sys.executable, "-m", "pip", "check"]
        elif command[1:3] == ["update", "verify"]:
            assert kwargs["timeout"] == 180 and "--no-check-latest" in command
            value = state.verify if state.verify is not None else envelope("update.verify", {"ok": True, "status": "ok"})
            output = value if isinstance(value, str) else json.dumps(value)
        elif command[1:3] == ["service", "drift"]:
            assert command[command.index("--profile-path") + 1] == str(runtime / "service.profile.json")
            value = state.drift if state.drift is not None else envelope("service.drift", {
                "checked": True, "supported": True, "summary": {"ok": True, "status": "warn", "error_count": 0, "warning_count": 1},
                "compatibility_warnings": [{"code": "retired_units", "units": list(state.timers)[:4]}]})
            output = value if isinstance(value, str) else json.dumps(value)
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, rc, output, "")

    def collect(post=True, **kwargs):
        method = acceptance.collect_acceptance if post else acceptance.collect_baseline
        if post:
            kwargs.setdefault("expected_version", "2.0.0")
            kwargs.setdefault("proc_cwd", lambda pid: str(repo))
        return method(repo, runtime, runner=runner, owners=owners, **kwargs)

    baseline = collect(False)
    assert baseline["status"] == "passed", baseline
    update("2.0.0")
    state.calls.clear()
    return SimpleNamespace(repo=repo, runtime=runtime, state=state, owners=owners,
                           baseline=baseline, collect=collect, envelope=envelope, runner=runner)


def test_mixed_plugins_disabled_timers_fresh_owner_and_warning_are_accepted(target, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/fixture/wrong")
    monkeypatch.setenv("PYTHONHOME", "/fixture/wrong")
    post = target.collect()
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "passed", summary
    assert len(post["plugins"]["plugins"]) == len(plugin_runtime.PLUGINS)
    assert sum(row["UnitFileState"] == "disabled" for row in post["timers"]["rows"]) == 4
    assert summary["warnings"][0]["code"] == "retired_units"
    assert post["services"][0]["NRestarts"] == "3"  # observation, not a zero-only gate
    assert post["health"]["ok"] and len(post["health"]["checks"]) >= 2
    assert any(command[:2] == ["systemctl", "is-active"] for command, _ in target.state.calls)
    assert all(not set(command) & {"--ensure", "--confirm", "restart", "reconcile"} for command, _ in target.state.calls)
    comparison = summary["comparison"]
    assert comparison["dependency_hash_unchanged"] is True
    assert comparison["duration_difference_seconds"] == -10
    assert comparison["current_installer"] == "cache" and comparison["current_venv_reused"] is True


@pytest.mark.parametrize("fault,expected", [
    ("duplicate", "missing_data"), ("missing", "missing_data"),
    ("invalid", "failed"), ("incompatible", "failed"), ("selection", "failed"), ("managed", "failed"),
])
def test_bad_plugin_inventory_or_selection_never_passes(target, fault, expected):
    rows = target.state.rows
    if fault == "duplicate":
        rows.append(deepcopy(rows[0]))
    elif fault == "missing":
        rows.pop()
    elif fault == "invalid":
        rows[0].update(installed=None, compatible=False, status="invalid")
    elif fault == "incompatible":
        rows[0].update(compatible=False, status="incompatible")
    elif fault == "selection":
        rows[0].update(installed=False, compatible=None, version=None, source=None, status="not_installed")
    else:
        next(row for row in rows if row["source"] == "managed")["source"] = "release_source"
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == expected


@pytest.mark.parametrize("fault,expected", [("enable", "failed"), ("lost", "failed"),
    ("missing_row", "missing_data"), ("duplicate_row", "missing_data"), ("duplicate_name", "missing_data")])
def test_timer_preservation_requires_complete_installed_rows(target, fault, expected):
    state = target.state
    name = next(iter(state.timers))
    if fault == "enable":
        state.timers[name].update(UnitFileState="enabled", ActiveState="active")
    elif fault == "lost":
        state.timers.pop(name)
    elif fault == "missing_row":
        state.timer_rows = list(state.timers.values())[1:]
    elif fault == "duplicate_row":
        state.timer_rows = list(state.timers.values()) + [state.timers[name]]
    else:
        state.timer_names = list(state.timers) + [name]
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == expected


def test_zero_timers_is_valid_and_does_not_issue_unqualified_show(target):
    target.state.timers.clear()
    empty_baseline = target.collect(False)
    post = target.collect()
    assert acceptance.summarize(post, empty_baseline)["status"] == "passed"
    assert post["timers"] == {"names": [], "rows": []}
    assert not any("UnitFileState" in " ".join(command) for command, _ in target.state.calls)


@pytest.mark.parametrize("fault", ["profile", "services", "checks", "signature", "unsupported"])
def test_skipped_or_missing_health_is_missing_data(target, fault):
    if fault in {"profile", "services"}:
        profile = {} if fault == "profile" else {"service_provider": "systemd", "services": []}
        (target.runtime / "service.profile.json").write_text(json.dumps(profile))
    elif fault == "signature":
        target.owners.upgrade._post_upgrade_service_health = lambda: None
    else:
        target.owners.upgrade._post_upgrade_service_health = lambda **kwargs: {
            "ok": fault != "unsupported", "status": "unsupported" if fault == "unsupported" else "ok", "checks": []}
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == "missing_data"


@pytest.mark.parametrize("fault", ["cwd", "service", "health", "failed_units"])
def test_live_service_failures_are_independent_of_apply_success(target, fault):
    kwargs = {}
    if fault == "cwd":
        kwargs["proc_cwd"] = lambda pid: str(target.repo.parent / "old-release")
    elif fault == "service":
        target.state.service_overrides["ExecMainStatus"] = "1"
    elif fault == "health":
        target.state.health_failure = True
    else:
        target.state.failed = "options-monitor-broken.service loaded failed failed\n"
    assert acceptance.summarize(target.collect(**kwargs), target.baseline)["status"] == "failed"


def test_unreadable_process_cwd_is_missing_data(target):
    def unavailable(pid):
        raise PermissionError("fixture proc cwd unavailable")
    assert acceptance.summarize(target.collect(proc_cwd=unavailable), target.baseline)["status"] == "missing_data"


@pytest.mark.parametrize("name", ["verify", "drift"])
@pytest.mark.parametrize("fault,expected", [("json", "missing_data"), ("tool", "missing_data"),
    ("schema", "missing_data"), ("error", "failed"), ("data", "missing_data"), ("false", "failed")])
def test_cli_envelope_and_distinct_payloads_are_checked(target, name, fault, expected):
    tool = "update.verify" if name == "verify" else "service.drift"
    data = {"ok": True, "status": "ok"} if name == "verify" else {
        "checked": True, "supported": True, "summary": {"ok": True, "status": "ok", "error_count": 0}}
    value = target.envelope(tool, data)
    if fault == "json":
        value = "not JSON"
    elif fault == "tool":
        value["tool_name"] = "different.tool"
    elif fault == "schema":
        value["schema_version"] = "unknown"
    elif fault == "error":
        value.update(ok=False, error={"code": "fixture_failure"})
    elif fault == "data":
        value["data"] = None
    elif name == "verify":
        value["data"]["ok"] = False
    else:
        value["data"]["summary"].update(ok=False, error_count=1)
    setattr(target.state, name, value)
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == expected


def test_prior_unknown_does_not_invent_a_hash_match(target):
    target.baseline["upgrade"] = {"runtime_prepare": None}
    summary = acceptance.summarize(target.collect(), target.baseline)
    assert summary["status"] == "passed"
    assert summary["comparison"]["prior_duration_seconds"] is None
    assert summary["comparison"]["dependency_hash_unchanged"] is None


@pytest.mark.parametrize("fault", ["missing", "target", "duration"])
def test_current_metrics_must_belong_to_target_and_be_present(target, fault):
    path = target.runtime / "upgrade_status.json"
    value = json.loads(path.read_text())
    if fault == "missing":
        value["runtime_prepare"].pop("dependency_hash")
    elif fault == "target":
        value["target_version"] = "old-version"
    else:
        value["runtime_prepare"]["duration_seconds"] = None
    path.write_text(json.dumps(value))
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == "missing_data"


def test_baseline_target_mismatch_is_missing_data_and_failure_dominates(target):
    target.baseline["host"] = "different-host"
    summary = acceptance.summarize(target.collect(), target.baseline)
    assert summary["status"] == "missing_data"
    assert summary["comparison"]["prior_duration_seconds"] is None
    assert summary["comparison"]["dependency_hash_unchanged"] is None
    target.state.failed = "fixture.service loaded failed failed"
    assert acceptance.summarize(target.collect(), target.baseline)["status"] == "failed"


def test_summaries_do_not_rerun_commands_and_outputs_are_indexed(target, tmp_path, monkeypatch):
    post = target.collect()
    def forbidden(*args, **kwargs):
        raise AssertionError("Summary must not execute a probe")
    monkeypatch.setattr(subprocess, "run", forbidden)
    summary = acceptance.summarize(post, target.baseline)
    assert acceptance.summarize(post, target.baseline) == summary
    folder = tmp_path / "evidence"
    files = acceptance.write_outputs(folder, post, summary)
    assert len(files) == 4
    index = json.loads((folder / "evidence-index.json").read_text())
    assert index["collection_id"] == post["collection_id"]
    for row in index["files"]:
        data = (folder / row["file"]).read_bytes()
        assert len(data) == row["size_bytes"] and hashlib.sha256(data).hexdigest() == row["sha256"]
        assert stat.S_IMODE((folder / row["file"]).stat().st_mode) == 0o600
    text = "\n".join((folder / name).read_text() for name in files)
    assert "PROFILE_SECRET_MARKER" not in text and "METRICS_SECRET_MARKER" not in text and "STATUS_SECRET_MARKER" not in text
    original = (folder / "acceptance-evidence.json").read_bytes()
    with pytest.raises(ValueError, match="never overwritten"):
        acceptance.write_outputs(folder, post, summary)
    assert (folder / "acceptance-evidence.json").read_bytes() == original


def test_timeout_stderr_and_partial_output_are_redacted_before_writing(target, tmp_path):
    target.state.timeout = "verify"
    post = target.collect()
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "failed"
    folder = tmp_path / "timeout"
    names = acceptance.write_outputs(folder, post, summary)
    text = "\n".join((folder / name).read_text() for name in names)
    for marker in ("URL_SECRET_MARKER", "HEADER_SECRET_MARKER", "STDERR_SECRET_MARKER"):
        assert marker not in text
    assert "REDACTED" in text and any(row.get("timed_out") for row in post["commands"])


def test_interruption_writes_incomplete_sanitized_partial_evidence(target, tmp_path, monkeypatch, capsys):
    before = tmp_path / "before.json"
    before.write_text(json.dumps(target.baseline))
    original = acceptance.collect_acceptance
    def interrupt_runner(command, **kwargs):
        if command[1:3] == ["-m", "pip"]:
            raise KeyboardInterrupt("wss://fixture/?token=INTERRUPT_SECRET_MARKER")
        return target.runner(command, **kwargs)
    def interrupted(repo, runtime, **kwargs):
        return original(repo, runtime, owners=target.owners, runner=interrupt_runner,
                        proc_cwd=lambda pid: str(target.repo), **kwargs)
    monkeypatch.setattr(acceptance, "collect_acceptance", interrupted)
    output = tmp_path / "partial"
    rc = acceptance.main(["accept", "--repo-root", str(target.repo), "--runtime-root", str(target.runtime),
        "--expected-version", "2.0.0", "--baseline", str(before), "--output-dir", str(output)])
    assert rc == 2
    assert json.loads(capsys.readouterr().out)["status"] == "missing_data"
    payload = json.loads((output / "acceptance-evidence.json").read_text())
    assert payload["complete"] is False
    assert "INTERRUPT_SECRET_MARKER" not in (output / "acceptance-evidence.json").read_text()


def test_staged_cli_uses_target_owners_and_target_python(tmp_path):
    repo, runtime, bin_dir = tmp_path / "release", tmp_path / "runtime", tmp_path / "bin"
    app = repo / "src/application"
    app.mkdir(parents=True)
    runtime.mkdir()
    bin_dir.mkdir()
    (repo / "src/__init__.py").write_text("")
    (app / "__init__.py").write_text("")
    (repo / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    (repo / "VERSION").write_text("2.0.0")
    (runtime / "service.profile.json").write_text(json.dumps({"service_provider": "systemd", "runtime_root": str(runtime)}))
    (app / "plugin_runtime.py").write_text('PLUGINS = {"target-fixture": {"distribution": "target-owned"}}\n')
    (app / "plugin_distribution.py").write_text('''def list_plugins(**kwargs):
    return {"ok": True, "plugins": [{"id": "target-fixture", "distribution": "target-owned", "installed": True,
        "version": "2.0.0", "source": "managed", "compatible": True, "status": "installed"}]}
''')
    (app / "agent_tool_contracts.py").write_text('SCHEMA_VERSION = "1.0"\n')
    (app / "service_deploy.py").write_text('import json\ndef load_service_profile(path): return json.loads(path.read_text())\n')
    (app / "service_upgrade.py").write_text('''import os
from pathlib import Path
def load_upgrade_status(**kwargs): return None
def upgrade_status_path(root): return Path(root) / "upgrade_status.json"
def _restart_service_names(profile): return ["options-monitor-target.service"]
def _child_env_from_profile(profile): return {"PATH": os.environ["PATH"]}
''')
    systemctl = bin_dir / "systemctl"
    systemctl.write_text("#!/bin/sh\nexit 0\n")
    systemctl.chmod(0o755)
    output = tmp_path / "before"
    proc = subprocess.run([str(repo / ".venv/bin/python"), "-I", str(Path(acceptance.__file__)), "baseline",
        "--repo-root", str(repo), "--runtime-root", str(runtime), "--output-dir", str(output)], cwd=tmp_path,
        env={**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "PYTHONPATH": "/fixture/wrong"},
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads((output / "baseline.json").read_text())
    assert payload["canonical_plugins"] == {"target-fixture": "target-owned"}
    assert payload["resolved_repo_root"] == str(repo) and payload["version"] == "2.0.0"


def test_current_upgrade_snapshot_is_saved_before_verify(target):
    def runner(command, **kwargs):
        if command[1:3] == ["update", "verify"]:
            (target.runtime / "upgrade_status.json").write_text('{"target_version": "later-snapshot"}')
        return target.runner(command, **kwargs)
    post = acceptance.collect_acceptance(target.repo, target.runtime, expected_version="2.0.0",
        owners=target.owners, runner=runner, proc_cwd=lambda pid: str(target.repo))
    assert acceptance.summarize(post, target.baseline)["status"] == "passed"
    assert post["upgrade"]["target_version"] == "2.0.0"


def test_canonical_channel_health_commands_are_preserved(target):
    path = target.runtime / "service.profile.json"
    profile = json.loads(path.read_text())
    profile["restart"]["services"].append("options-monitor-feishu-ws.service")
    path.write_text(json.dumps(profile))
    post = target.collect()
    assert acceptance.summarize(post, target.baseline)["status"] == "passed"
    assert any(row["check"] == "feishu-ws-check" for row in post["health"]["checks"])
    assert any("feishu-ws" in command and "--check" in command for command, _ in target.state.calls)


@pytest.mark.parametrize("fault,status,rc", [("none", "passed", 0), ("failure", "failed", 1), ("missing", "missing_data", 2),
    ("timer", "failed", 1), ("selection", "failed", 1), ("baseline", "missing_data", 2)])
def test_main_reports_real_acceptance_exit_status(target, tmp_path, monkeypatch, capsys, fault, status, rc):
    original = acceptance.collect_acceptance
    def bound(repo, runtime, **kwargs):
        return original(repo, runtime, owners=target.owners, runner=target.runner,
                        proc_cwd=lambda pid: str(target.repo), **kwargs)
    monkeypatch.setattr(acceptance, "collect_acceptance", bound)
    if fault == "failure":
        target.state.failed = "fixture.service loaded failed failed"
    elif fault == "missing":
        target.state.verify = "invalid JSON"
    elif fault == "timer":
        target.state.timers.pop(next(iter(target.state.timers)))
    elif fault == "selection":
        target.state.rows[0].update(installed=False, compatible=None, version=None, source=None, status="not_installed")
    elif fault == "baseline":
        target.baseline["host"] = "different-host"
    before = tmp_path / "baseline.json"
    before.write_text(json.dumps(target.baseline))
    output = tmp_path / "after"
    output.mkdir()  # an existing empty output directory is supported
    result = acceptance.main(["accept", "--repo-root", str(target.repo), "--runtime-root", str(target.runtime),
        "--expected-version", "2.0.0", "--baseline", str(before), "--output-dir", str(output)])
    assert result == rc
    assert json.loads(capsys.readouterr().out)["status"] == status
    for name in ("acceptance-evidence.json", "acceptance-summary.json", "upgrade-comparison.json", "evidence-index.json"):
        assert json.loads((output / name).read_text())["status"] == status
    durable = json.loads((output / "acceptance-evidence.json").read_text())
    if fault == "timer":
        assert any(row["name"] == "timer_activation_preserved" and row["status"] == "failed" for row in durable["checks"])


def test_invalid_input_and_existing_output_are_not_collected(target, tmp_path, capsys):
    output = tmp_path / "existing"
    output.mkdir()
    marker = output / "keep.txt"
    marker.write_text("keep")
    assert acceptance.main(["baseline", "--repo-root", str(target.repo), "--runtime-root", str(target.runtime),
                            "--output-dir", str(output)]) == 2
    assert marker.read_text() == "keep" and not target.state.calls
    assert "never overwritten" in capsys.readouterr().err


@pytest.mark.parametrize("legacy_installed,expected_status", [(False, "passed"), (True, "failed")])
def test_cross_version_retired_plugin_baseline_acceptance(target, legacy_installed, expected_status):
    legacy_baseline = deepcopy(target.baseline)
    legacy_baseline["canonical_plugins"]["group-query-bot"] = "om-group-query-bot-plugin"
    legacy_baseline["plugins"]["plugins"].append({
        "id": "group-query-bot",
        "distribution": "om-group-query-bot-plugin",
        "installed": legacy_installed,
        "compatible": True if legacy_installed else None,
        "version": "1.0.0" if legacy_installed else None,
        "source": "managed" if legacy_installed else None,
        "status": "installed" if legacy_installed else "not_installed",
    })
    post = target.collect()
    summary = acceptance.summarize(post, legacy_baseline)
    assert summary["status"] == expected_status
    selection_check = next(item for item in summary["checks"] if item["name"] == "plugin_selection_preserved")
    assert selection_check["status"] == expected_status


@pytest.fixture
def real_drift_target(tmp_path, monkeypatch):
    import argparse
    from functools import partial
    from src.application import service_drift as drift_mod
    from src.interfaces.cli import service_ops

    releases = tmp_path / "releases"
    old_release = releases / "1.0.0"
    new_release = releases / "2.0.0"
    old_release.mkdir(parents=True)
    new_release.mkdir(parents=True)
    (old_release / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (new_release / "VERSION").write_text("2.0.0\n", encoding="utf-8")
    stable = tmp_path / "current"
    stable.symlink_to(old_release, target_is_directory=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    units = tmp_path / "systemd-units"
    units.mkdir()
    (runtime / "config.us.json").write_text(json.dumps({"accounts": ["lx"]}), encoding="utf-8")

    bundle = service_deploy.render_service_bundle(
        target="systemd",
        repo_root=stable,
        runtime_root=runtime,
        accounts=["lx"],
        markets=["us"],
        config_paths={"us": runtime / "config.us.json"},
    )
    for item in bundle["files"]:
        if item["kind"] in {"systemd_service", "systemd_timer"}:
            name = Path(item["install_path"]).name
            (units / name).write_text(item["content"], encoding="utf-8")
        elif item["kind"] == "service_profile":
            (runtime / "service.profile.json").write_text(item["content"], encoding="utf-8")

    timer_names = sorted(
        Path(item["install_path"]).name
        for item in bundle["files"]
        if item["kind"] == "systemd_timer"
    )
    timer_states: dict[str, tuple[str, str]] = {
        name: ("enabled", "active") for name in timer_names
    }
    paused_timer = "options-monitor-tick-us.timer"
    stopped_timer = "options-monitor-auto-close-us.timer"
    timer_states[paused_timer] = ("disabled", "inactive")
    timer_states[stopped_timer] = ("disabled", "inactive")
    profile_path = runtime / "service.profile.json"
    profile_doc = json.loads(profile_path.read_text(encoding="utf-8"))
    profile_doc["paused_units"] = sorted([paused_timer, stopped_timer])
    profile_path.write_text(json.dumps(profile_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    mutating_systemctl_calls: list[list[str]] = []
    drift_commands: list[list[str]] = []
    state = SimpleNamespace(
        calls=[],
        drift_commands=drift_commands,
        mutating_systemctl_calls=mutating_systemctl_calls,
        timer_names=list(timer_names),
        timer_states=timer_states,
        paused_timer=paused_timer,
        stopped_timer=stopped_timer,
        failed="",
    )

    def _timer_property_rows(names: list[str]) -> list[dict[str, str]]:
        rows = []
        for name in names:
            if name not in timer_states:
                row = {key: "" for key in acceptance.TIMER_PROPERTIES}
                row.update(
                    Id=name,
                    LoadState="not-found",
                    UnitFileState="",
                    ActiveState="inactive",
                    SubState="dead",
                    Result="success",
                )
                rows.append(row)
                continue
            unit_file_state, active_state = timer_states[name]
            row = {key: "" for key in acceptance.TIMER_PROPERTIES}
            row.update(
                Id=name,
                LoadState="masked" if unit_file_state == "masked" else "loaded",
                UnitFileState=unit_file_state,
                ActiveState=active_state,
                SubState="waiting" if active_state == "active" else "dead",
                Result="success" if active_state != "failed" else "exit-code",
            )
            rows.append(row)
        return rows

    def _properties(rows: list[dict[str, str]]) -> str:
        return "\n\n".join(
            "\n".join(f"{key}={value}" for key, value in row.items()) for row in rows
        ) + "\n"

    def _fake_systemctl(command, **_kwargs):
        cmd = list(command)
        verb = next(
            (
                token
                for token in cmd
                if token
                in {
                    "is-enabled",
                    "is-active",
                    "show",
                    "list-unit-files",
                    "--failed",
                    "enable",
                    "disable",
                    "start",
                    "stop",
                    "restart",
                    "unmask",
                    "mask",
                    "daemon-reload",
                }
            ),
            None,
        )
        if verb in {"enable", "disable", "start", "stop", "restart", "unmask", "mask", "daemon-reload"}:
            mutating_systemctl_calls.append(cmd)
            raise AssertionError(f"Read-only acceptance must never mutate systemd: {cmd}")
        if verb == "is-enabled":
            unit = cmd[-1]
            val = timer_states[unit][0] if unit in timer_states else "enabled"
            return subprocess.CompletedProcess(cmd, 0 if val == "enabled" else 1, stdout=val + "\n", stderr="")
        if verb == "is-active":
            unit = cmd[-1]
            val = timer_states[unit][1] if unit in timer_states else "active"
            return subprocess.CompletedProcess(cmd, 0 if val == "active" else 3, stdout=val + "\n", stderr="")
        if verb == "show":
            names = [token for token in cmd if token.endswith((".timer", ".service"))]
            if "UnitFileState" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout=_properties(_timer_property_rows(names)), stderr="")
            rows = [
                {
                    "Id": name,
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "ExecMainStatus": "0",
                    "MainPID": "4242",
                    "NRestarts": "0",
                    "WorkingDirectory": str(stable),
                }
                for name in names
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=_properties(rows), stderr="")
        if verb == "list-unit-files":
            output = "\n".join(f"{name} {timer_states[name][0]} disabled" for name in state.timer_names)
            return subprocess.CompletedProcess(cmd, 0, stdout=output + "\n", stderr="")
        if verb == "--failed":
            return subprocess.CompletedProcess(cmd, 0, stdout=state.failed, stderr="")
        raise AssertionError(f"Unexpected systemctl command: {cmd}")

    monkeypatch.setenv("OM_SYSTEMD_UNIT_ROOT", str(units))
    monkeypatch.setattr(service_upgrade, "service_drift", partial(drift_mod.service_drift, systemd_unit_root=units))

    def _run_real_service_drift_cli(command: list[str]) -> subprocess.CompletedProcess[str]:
        drift_commands.append(list(command))
        parser = argparse.ArgumentParser()
        service_ops.add_service_update_commands(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args(command[1:])
        try:
            response = service_ops.handle_service_update_command(
                parsed,
                service_drift_fn=partial(
                    drift_mod.service_drift,
                    systemd_unit_root=units,
                    run_cmd=_fake_systemctl,
                ),
                capture_preserved_timer_activation_states_fn=partial(
                    service_upgrade.capture_preserved_timer_activation_states,
                    run_cmd=_fake_systemctl,
                ),
            )
            rc = 0 if response.get("ok") is True else 2
            return subprocess.CompletedProcess(command, rc, stdout=json.dumps(response), stderr="")
        except agent_tool_contracts.AgentToolError as exc:
            payload = agent_tool_contracts.build_response(
                tool_name="om",
                ok=False,
                error=agent_tool_contracts.build_error_payload(exc),
            )
            return subprocess.CompletedProcess(command, 2, stdout=json.dumps(payload), stderr="")

    def _plugin_rows(version: str) -> list[dict]:
        return [
            {
                "id": key,
                "distribution": item["distribution"],
                "installed": True,
                "compatible": True,
                "version": version,
                "source": "builtin" if item.get("delivery") == "builtin" else "managed",
                "status": "builtin" if item.get("delivery") == "builtin" else "installed",
            }
            for key, item in plugin_runtime.PLUGINS.items()
        ]

    def _owner_inventory(**kwargs):
        version = (kwargs["repo_root"] / "VERSION").read_text(encoding="utf-8").strip()
        return {"ok": True, "plugins": _plugin_rows(version)}

    owners = SimpleNamespace(
        runtime=plugin_runtime,
        contracts=agent_tool_contracts,
        deploy=service_deploy,
        distribution=SimpleNamespace(list_plugins=_owner_inventory),
        upgrade=SimpleNamespace(
            load_upgrade_status=service_upgrade.load_upgrade_status,
            upgrade_status_path=service_upgrade.upgrade_status_path,
            _restart_service_names=service_upgrade._restart_service_names,
            _child_env_from_profile=service_upgrade._child_env_from_profile,
            _post_upgrade_service_health=service_upgrade._post_upgrade_service_health,
        ),
    )

    def _runner(command, **kwargs):
        state.calls.append((list(command), kwargs))
        if command[0] == "systemctl":
            return _fake_systemctl(command, **kwargs)
        if command[1:3] == ["-m", "pip"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[1:3] == ["update", "verify"]:
            payload = {
                "schema_version": agent_tool_contracts.SCHEMA_VERSION,
                "tool_name": "update.verify",
                "ok": True,
                "data": {"ok": True, "status": "ok"},
                "warnings": [],
                "error": None,
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[1:3] == ["service", "drift"]:
            return _run_real_service_drift_cli(command)
        raise AssertionError(command)

    def _verified_upgrade_payload(**overrides) -> dict:
        reconcile = {
            "checked": True,
            "supported": True,
            "provider": "systemd",
            "confirmed": True,
            "repo_root": str(stable),
            "runtime_root": str(runtime.resolve()),
            "profile_path": str((runtime / "service.profile.json").resolve()),
            "activation_policy": "preserve-existing",
            "preserved_activation_units": sorted([paused_timer, stopped_timer]),
            "apply_errors": [],
            "summary": {
                "ok": True,
                "status": "ok",
                "error_count": 0,
                "warning_count": 0,
                "preserved_activation_count": 2,
            },
        }
        payload = {
            "schema_version": 1,
            "operation": "upgrade",
            "ok": True,
            "status": "upgraded",
            "confirmed": True,
            "changed": True,
            "symlink_switched": True,
            "repo_root_is_symlink": True,
            "repo_root": str(stable),
            "runtime_root": str(runtime.resolve()),
            "target_dir": str(new_release.resolve()),
            "previous_dir": str(old_release.resolve()),
            "current_version": "1.0.0",
            "target_version": "2.0.0",
            "activation_policy": "preserve-existing",
            "preserve_activation_state": True,
            "preserved_activation_units": sorted([paused_timer, stopped_timer]),
            "runtime_prepare": {
                "duration_seconds": 3,
                "dependency_hash": "same-dependencies",
                "installer": "cache",
                "venv_reused": True,
            },
            "service_reconcile": reconcile,
            "updated_at": "2026-12-30T12:00:00Z",
        }
        payload.update(overrides)
        return payload

    def _write_status(payload: dict | str | None) -> None:
        path = runtime / "upgrade_status.json"
        if payload is None:
            path.unlink(missing_ok=True)
        elif isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")

    _write_status(
        {
            "ok": True,
            "status": "upgraded",
            "target_version": "1.0.0",
            "runtime_prepare": {
                "duration_seconds": 10,
                "dependency_hash": "same-dependencies",
                "installer": "cache",
                "venv_reused": True,
            },
        }
    )
    baseline = acceptance.collect_baseline(stable, runtime, runner=_runner, owners=owners)
    assert baseline["status"] == "passed", baseline

    # Switch symlink to the upgraded 2.0.0 release.
    stable.unlink()
    stable.symlink_to(new_release, target_is_directory=True)
    _write_status(_verified_upgrade_payload(preserve_activation_state=False, activation_policy="ensure-active"))
    state.calls.clear()
    drift_commands.clear()

    def _collect_accept(**kwargs):
        kwargs.setdefault("expected_version", "2.0.0")
        kwargs.setdefault("proc_cwd", lambda pid: str(stable))
        return acceptance.collect_acceptance(stable, runtime, runner=_runner, owners=owners, **kwargs)

    return SimpleNamespace(
        stable=stable,
        old_release=old_release,
        new_release=new_release,
        runtime=runtime,
        units=units,
        state=state,
        owners=owners,
        baseline=baseline,
        runner=_runner,
        collect_accept=_collect_accept,
        verified_upgrade_payload=_verified_upgrade_payload,
        write_status=_write_status,
    )


def test_explicit_preserve_activation_state_passes_with_paused_timers_without_mutation(
    real_drift_target, tmp_path, monkeypatch, capsys
):
    fx = real_drift_target
    before = tmp_path / "baseline.json"
    before.write_text(json.dumps(fx.baseline), encoding="utf-8")
    output = tmp_path / "after-explicit"

    original = acceptance.collect_acceptance

    def bound(repo, runtime, **kwargs):
        return original(
            repo,
            runtime,
            owners=fx.owners,
            runner=fx.runner,
            proc_cwd=lambda pid: str(fx.stable),
            **kwargs,
        )

    monkeypatch.setattr(acceptance, "collect_acceptance", bound)
    rc = acceptance.main(
        [
            "accept",
            "--repo-root",
            str(fx.stable),
            "--runtime-root",
            str(fx.runtime),
            "--expected-version",
            "2.0.0",
            "--baseline",
            str(before),
            "--output-dir",
            str(output),
            "--preserve-activation-state",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert "--confirm" not in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert fx.state.timer_states[fx.state.paused_timer] == ("disabled", "inactive")
    assert fx.state.timer_states[fx.state.stopped_timer] == ("disabled", "inactive")
    evidence = json.loads((output / "acceptance-evidence.json").read_text(encoding="utf-8"))
    assert evidence["drift_preserve_activation_state"] == {"enabled": True, "source": "explicit"}
    assert evidence["drift_summary"]["activation_policy"] == "preserve-existing"
    assert evidence["drift_summary"]["preserved_activation_count"] == 2
    assert evidence["drift_summary"]["error_count"] == 0


def test_default_strict_mode_reports_drift_for_paused_timer(real_drift_target):
    fx = real_drift_target
    post = fx.collect_accept()
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "failed"
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" not in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert post["drift_preserve_activation_state"] == {"enabled": False, "source": "default"}
    assert any(row["name"] == "service.drift" and row["status"] == "failed" for row in post["checks"])


@pytest.mark.parametrize("mode", ["explicit", "inherited"])
@pytest.mark.parametrize("drift_fault", ["unit_content", "profile_content", "missing_unit", "failed_timer"])
def test_preserve_activation_state_still_fails_on_real_config_or_timer_drift(
    real_drift_target, mode, drift_fault
):
    fx = real_drift_target
    if mode == "inherited":
        fx.write_status(fx.verified_upgrade_payload())
    if drift_fault == "unit_content":
        unit = fx.units / "options-monitor-tick-us.service"
        unit.write_text(unit.read_text(encoding="utf-8") + "\n# real drift\n", encoding="utf-8")
    elif drift_fault == "profile_content":
        profile_path = fx.runtime / "service.profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["timeout_seconds"] = 999
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
    elif drift_fault == "missing_unit":
        (fx.units / "options-monitor-projection-verify.timer").unlink()
    else:
        fx.state.timer_states["options-monitor-projection-verify.timer"] = ("enabled", "failed")

    kwargs = {"preserve_activation_state": True} if mode == "explicit" else {}
    post = fx.collect_accept(**kwargs)
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "failed"
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert any(row["name"] == "service.drift_command" and row["status"] == "failed" for row in post["checks"])


def test_verified_upgrade_evidence_inherits_preserve_and_respects_510_warnings(real_drift_target):
    fx = real_drift_target
    (fx.units / "options-monitor-custom.service").write_text("[Unit]\nDescription=custom\n", encoding="utf-8")
    payload = fx.verified_upgrade_payload()
    payload["service_reconcile"]["summary"].update(status="warn", warning_count=1, error_count=0, ok=True)
    fx.write_status(payload)

    post = fx.collect_accept()
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "passed", summary
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert post["drift_preserve_activation_state"] == {
        "enabled": True,
        "source": "inherited_upgrade_status",
    }
    assert post["drift_summary"]["ok"] is True
    assert post["drift_summary"]["status"] == "warn"
    assert post["drift_summary"]["error_count"] == 0
    assert post["drift_summary"]["activation_policy"] == "preserve-existing"

    # Explicit preserve_activation_state=False overrides verified upgrade evidence and enforces strict drift.
    fx.state.drift_commands.clear()
    strict_post = fx.collect_accept(preserve_activation_state=False)
    strict_summary = acceptance.summarize(strict_post, fx.baseline)
    assert strict_summary["status"] == "failed"
    assert "--preserve-activation-state" not in fx.state.drift_commands[0]
    assert strict_post["drift_preserve_activation_state"] == {
        "enabled": False,
        "source": "explicit_disabled",
    }


@pytest.mark.parametrize(
    "fault",
    [
        "missing_file",
        "corrupt_json",
        "non_object_json",
        "preserve_missing",
        "preserve_false",
        "preserve_string_true",
        "preserve_int_one",
        "policy_missing",
        "policy_ensure_active",
        "ok_false",
        "ok_int_one",
        "operation_rollback",
        "status_runtime_prepared",
        "status_already_current",
        "status_ok_legacy",
        "confirmed_false",
        "changed_false",
        "symlink_switched_false",
        "repo_root_not_symlink_flag",
        "target_version_mismatch",
        "actual_version_mismatch",
        "repo_root_mismatch",
        "runtime_root_mismatch",
        "target_dir_mismatch",
        "preserved_units_not_list",
        "reconcile_missing",
        "reconcile_empty",
        "reconcile_policy_mismatch",
        "reconcile_not_confirmed",
        "reconcile_provider_launchd",
        "reconcile_summary_not_ok",
        "reconcile_summary_error_count",
        "reconcile_apply_errors",
        "reconcile_repo_root_mismatch",
        "reconcile_runtime_root_mismatch",
        "reconcile_profile_path_mismatch",
        "stable_not_symlink",
    ],
)
def test_missing_false_or_unverified_upgrade_evidence_never_inherits_preserve(real_drift_target, tmp_path, fault):
    fx = real_drift_target
    payload = fx.verified_upgrade_payload()
    if fault == "missing_file":
        fx.write_status(None)
    elif fault == "corrupt_json":
        fx.write_status("{not-json")
    elif fault == "non_object_json":
        fx.write_status("[]")
    else:
        if fault == "preserve_missing":
            payload.pop("preserve_activation_state")
        elif fault == "preserve_false":
            payload["preserve_activation_state"] = False
        elif fault == "preserve_string_true":
            payload["preserve_activation_state"] = "true"
        elif fault == "preserve_int_one":
            payload["preserve_activation_state"] = 1
        elif fault == "policy_missing":
            payload.pop("activation_policy")
        elif fault == "policy_ensure_active":
            payload["activation_policy"] = "ensure-active"
        elif fault == "ok_false":
            payload["ok"] = False
        elif fault == "ok_int_one":
            payload["ok"] = 1
        elif fault == "operation_rollback":
            payload["operation"] = "rollback"
            payload["status"] = "rolled_back"
        elif fault == "status_runtime_prepared":
            payload["status"] = "runtime_prepared"
            payload["symlink_switched"] = False
        elif fault == "status_already_current":
            payload["status"] = "already_current"
            payload["changed"] = False
        elif fault == "status_ok_legacy":
            payload["status"] = "ok"
        elif fault == "confirmed_false":
            payload["confirmed"] = False
        elif fault == "changed_false":
            payload["changed"] = False
        elif fault == "symlink_switched_false":
            payload["symlink_switched"] = False
        elif fault == "repo_root_not_symlink_flag":
            payload["repo_root_is_symlink"] = False
        elif fault == "target_version_mismatch":
            payload["target_version"] = "1.9.9"
        elif fault == "actual_version_mismatch":
            (fx.new_release / "VERSION").write_text("1.9.9\n", encoding="utf-8")
        elif fault == "repo_root_mismatch":
            payload["repo_root"] = str(tmp_path / "other-current")
        elif fault == "runtime_root_mismatch":
            payload["runtime_root"] = str(tmp_path / "other-runtime")
        elif fault == "target_dir_mismatch":
            payload["target_dir"] = str(fx.old_release.resolve())
        elif fault == "preserved_units_not_list":
            payload["preserved_activation_units"] = fx.state.paused_timer
        elif fault == "reconcile_missing":
            payload.pop("service_reconcile")
        elif fault == "reconcile_empty":
            payload["service_reconcile"] = {}
        elif fault == "reconcile_policy_mismatch":
            payload["service_reconcile"]["activation_policy"] = "ensure-active"
        elif fault == "reconcile_not_confirmed":
            payload["service_reconcile"]["confirmed"] = False
        elif fault == "reconcile_provider_launchd":
            payload["service_reconcile"]["provider"] = "launchd"
        elif fault == "reconcile_summary_not_ok":
            payload["service_reconcile"]["summary"]["ok"] = False
        elif fault == "reconcile_summary_error_count":
            payload["service_reconcile"]["summary"]["error_count"] = 1
        elif fault == "reconcile_apply_errors":
            payload["service_reconcile"]["apply_errors"] = ["reload failed"]
        elif fault == "reconcile_repo_root_mismatch":
            payload["service_reconcile"]["repo_root"] = str(tmp_path / "other-current")
        elif fault == "reconcile_runtime_root_mismatch":
            payload["service_reconcile"]["runtime_root"] = str(tmp_path / "other-runtime")
        elif fault == "reconcile_profile_path_mismatch":
            payload["service_reconcile"]["profile_path"] = str(tmp_path / "other.profile.json")
        elif fault == "stable_not_symlink":
            fx.stable.unlink()
            fx.stable.mkdir()
            (fx.stable / "VERSION").write_text("2.0.0\n", encoding="utf-8")
            payload["target_dir"] = str(fx.stable.resolve())
        fx.write_status(payload)

    post = fx.collect_accept()
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "failed"
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" not in fx.state.drift_commands[0]
    assert post["drift_preserve_activation_state"] == {"enabled": False, "source": "default"}


def test_preserve_activation_state_does_not_mask_baseline_timer_state_change(real_drift_target):
    fx = real_drift_target
    fx.write_status(fx.verified_upgrade_payload())
    # A timer that was active in baseline unexpectedly became disabled during upgrade.
    fx.state.timer_states["options-monitor-projection-verify.timer"] = ("disabled", "inactive")
    post = fx.collect_accept()
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "failed"
    assert any(row["name"] == "service.drift_command" and row["status"] == "failed" for row in summary["checks"])
    assert any(row["name"] == "timer_activation_preserved" and row["status"] == "failed" for row in summary["checks"])


def test_baseline_rejects_preserve_activation_state_flag(target, tmp_path, capsys):
    output = tmp_path / "baseline-out"
    rc = acceptance.main(
        [
            "baseline",
            "--repo-root",
            str(target.repo),
            "--runtime-root",
            str(target.runtime),
            "--output-dir",
            str(output),
            "--preserve-activation-state",
        ]
    )
    assert rc == 2
    assert not target.state.calls
    assert "accept" in capsys.readouterr().err


@pytest.mark.parametrize(
    "preserve_arg,drift_overrides",
    [
        (True, {"activation_policy": "ensure-active", "preserved_activation_units": []}),
        (False, {"activation_policy": "preserve-existing", "preserved_activation_units": []}),
        (True, {"activation_policy": "preserve-existing", "confirmed": True, "preserved_activation_units": []}),
    ],
)
def test_drift_response_policy_or_confirmed_mismatch_fails_acceptance(target, preserve_arg, drift_overrides):
    target.state.drift = target.envelope(
        "service.drift",
        {
            "checked": True,
            "supported": True,
            "summary": {
                "ok": True,
                "status": "ok",
                "error_count": 0,
                "warning_count": 0,
                "preserved_activation_count": 0,
            },
            **drift_overrides,
        },
    )
    post = target.collect(preserve_activation_state=preserve_arg)
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "failed"
    assert any(row["name"] == "service.drift" and row["status"] == "failed" for row in summary["checks"])


def test_real_service_ops_reconcile_output_satisfies_verified_inheritance_contract(real_drift_target):
    fx = real_drift_target
    # Produce a real confirmed service.drift payload via service_ops + service_drift (offline fake systemctl).
    reconcile_proc = fx.runner(
        [
            str(fx.stable / "om"),
            "service",
            "drift",
            "--repo-root",
            str(fx.stable),
            "--runtime-root",
            str(fx.runtime),
            "--profile-path",
            str(fx.runtime / "service.profile.json"),
            "--confirm",
            "--preserve-activation-state",
        ]
    )
    assert reconcile_proc.returncode == 0
    reconcile_envelope = json.loads(reconcile_proc.stdout)
    assert reconcile_envelope["ok"] is True
    payload = fx.verified_upgrade_payload(service_reconcile=reconcile_envelope["data"])
    fx.write_status(payload)
    fx.state.drift_commands.clear()

    post = fx.collect_accept()
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "passed", summary
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert "--confirm" not in fx.state.drift_commands[0]
    assert post["drift_preserve_activation_state"] == {
        "enabled": True,
        "source": "inherited_upgrade_status",
    }
    assert fx.state.mutating_systemctl_calls == []


@pytest.mark.parametrize("mode", ["explicit", "inherited"])
def test_unknown_timer_state_fails_closed_even_with_preserve_activation_state(real_drift_target, mode):
    fx = real_drift_target
    if mode == "inherited":
        fx.write_status(fx.verified_upgrade_payload())
    fx.state.timer_states[fx.state.paused_timer] = ("unknown", "inactive")
    kwargs = {"preserve_activation_state": True} if mode == "explicit" else {}
    post = fx.collect_accept(**kwargs)
    summary = acceptance.summarize(post, fx.baseline)
    assert summary["status"] == "failed"
    assert len(fx.state.drift_commands) == 1
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert any(row["name"] == "service.drift_command" and row["status"] == "failed" for row in post["checks"])
    assert fx.state.mutating_systemctl_calls == []


def test_non_boolean_preserve_activation_state_arg_fails_closed(target):
    post = target.collect(preserve_activation_state="true")
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "missing_data"
    assert any(row["name"] == "collection" and row["status"] == "missing_data" for row in post["checks"])
    assert not any(cmd[1:3] == ["service", "drift"] for cmd, _ in target.state.calls)


@pytest.mark.parametrize("mode", ["explicit", "inherited"])
def test_added_managed_timer_paused_is_rejected_under_preserve_activation_state(real_drift_target, mode):
    fx = real_drift_target
    added_timer = "options-monitor-projection-verify.timer"
    # Baseline did not contain the newly introduced managed timer.
    baseline_without_new = deepcopy(fx.baseline)
    baseline_without_new["timers"]["names"] = [
        name for name in baseline_without_new["timers"]["names"] if name != added_timer
    ]
    baseline_without_new["timers"]["rows"] = [
        row for row in baseline_without_new["timers"]["rows"] if row["Id"] != added_timer
    ]
    # After upgrade, the newly introduced managed timer is declared paused & disabled/inactive instead of active.
    fx.state.timer_states[added_timer] = ("disabled", "inactive")
    profile_path = fx.runtime / "service.profile.json"
    profile_doc = json.loads(profile_path.read_text(encoding="utf-8"))
    profile_doc["paused_units"] = sorted(set(profile_doc.get("paused_units") or []) | {added_timer})
    profile_path.write_text(json.dumps(profile_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode == "inherited":
        fx.write_status(fx.verified_upgrade_payload())
    kwargs = {"preserve_activation_state": True} if mode == "explicit" else {}

    post = fx.collect_accept(**kwargs)
    summary = acceptance.summarize(post, baseline_without_new)
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert any(row["name"] == "service.drift" and row["status"] == "passed" for row in post["checks"])
    assert any(row["name"] == "timer_activation_preserved" and row["status"] == "passed" for row in summary["checks"])
    assert added_timer in post["drift_preserved_activation_units"]
    assert any(
        row["name"] == "preserved_timer_baseline_membership"
        and row["status"] == "failed"
        and added_timer in row.get("detail", "")
        for row in summary["checks"]
    )
    assert summary["status"] == "failed"


@pytest.mark.parametrize("mode", ["explicit", "inherited"])
def test_added_managed_timer_active_and_unmanaged_custom_timer_pass_under_preserve(real_drift_target, mode):
    fx = real_drift_target
    added_managed = "options-monitor-projection-verify.timer"
    unmanaged_timer = "options-monitor-custom.timer"
    # Baseline had neither the newly added managed timer nor the unmanaged custom timer.
    baseline_without_new = deepcopy(fx.baseline)
    baseline_without_new["timers"]["names"] = [
        name for name in baseline_without_new["timers"]["names"] if name != added_managed
    ]
    baseline_without_new["timers"]["rows"] = [
        row for row in baseline_without_new["timers"]["rows"] if row["Id"] != added_managed
    ]
    # Newly added managed timer is properly enabled/active; unmanaged custom timer is disabled/inactive (#510 warning).
    fx.state.timer_states[added_managed] = ("enabled", "active")
    fx.state.timer_states[unmanaged_timer] = ("disabled", "inactive")
    fx.state.timer_names.append(unmanaged_timer)
    (fx.units / unmanaged_timer).write_text("[Unit]\nDescription=custom timer\n", encoding="utf-8")
    if mode == "inherited":
        fx.write_status(fx.verified_upgrade_payload())
    kwargs = {"preserve_activation_state": True} if mode == "explicit" else {}

    post = fx.collect_accept(**kwargs)
    summary = acceptance.summarize(post, baseline_without_new)
    assert summary["status"] == "passed", summary
    assert "--preserve-activation-state" in fx.state.drift_commands[0]
    assert fx.state.mutating_systemctl_calls == []
    assert added_managed in summary["added_timers"]
    assert unmanaged_timer in summary["added_timers"]
    assert added_managed not in post["drift_preserved_activation_units"]
    assert unmanaged_timer not in post["drift_preserved_activation_units"]
    assert post["drift_summary"]["status"] == "warn"
    assert post["drift_summary"]["error_count"] == 0
    assert any(
        row["name"] == "preserved_timer_baseline_membership" and row["status"] == "passed"
        for row in summary["checks"]
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_list",
        "non_list",
        "duplicate_unit",
        "missing_count",
        "count_mismatch",
        "dropped_before_summarize",
    ],
)
def test_preserve_missing_or_invalid_preserved_units_evidence_never_passes(target, fault):
    drift_data = {
        "checked": True,
        "supported": True,
        "activation_policy": "preserve-existing",
        "confirmed": False,
        "preserved_activation_units": [next(iter(target.state.timers))],
        "summary": {
            "ok": True,
            "status": "ok",
            "error_count": 0,
            "warning_count": 0,
            "preserved_activation_count": 1,
        },
    }
    if fault == "missing_list":
        drift_data.pop("preserved_activation_units")
    elif fault == "non_list":
        drift_data["preserved_activation_units"] = "options-monitor-fixture-0.timer"
    elif fault == "duplicate_unit":
        unit = next(iter(target.state.timers))
        drift_data["preserved_activation_units"] = [unit, unit]
        drift_data["summary"]["preserved_activation_count"] = 2
    elif fault == "missing_count":
        drift_data["summary"].pop("preserved_activation_count")
    elif fault == "count_mismatch":
        drift_data["summary"]["preserved_activation_count"] = 0

    target.state.drift = target.envelope("service.drift", drift_data)
    post = target.collect(preserve_activation_state=True)
    if fault == "dropped_before_summarize":
        post.pop("drift_preserved_activation_units", None)
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "missing_data"


def test_baseline_active_timer_reported_as_preserved_fails_membership_check(target):
    active_timer = next(
        name for name, row in target.state.timers.items() if row["UnitFileState"] == "enabled"
    )
    target.state.drift = target.envelope(
        "service.drift",
        {
            "checked": True,
            "supported": True,
            "activation_policy": "preserve-existing",
            "confirmed": False,
            "preserved_activation_units": [active_timer],
            "summary": {
                "ok": True,
                "status": "ok",
                "error_count": 0,
                "warning_count": 0,
                "preserved_activation_count": 1,
            },
        },
    )
    post = target.collect(preserve_activation_state=True)
    summary = acceptance.summarize(post, target.baseline)
    assert summary["status"] == "failed"
    assert any(row["name"] == "timer_activation_preserved" and row["status"] == "passed" for row in summary["checks"])
    assert any(
        row["name"] == "preserved_timer_baseline_membership"
        and row["status"] == "failed"
        and active_timer in row.get("detail", "")
        for row in summary["checks"]
    )


@pytest.mark.parametrize("mode", ["explicit", "inherited"])
def test_masked_timer_with_load_state_masked_remains_blocked_by_load_state_gate(real_drift_target, mode):
    fx = real_drift_target
    # Real systemd reports LoadState=masked for masked timer units.
    fx.state.timer_states[fx.state.paused_timer] = ("masked", "inactive")
    baseline = acceptance.collect_baseline(fx.stable, fx.runtime, runner=fx.runner, owners=fx.owners)
    assert baseline["status"] == "failed"
    assert any(row["name"] == "timers" and row["status"] == "failed" for row in baseline["checks"])

    if mode == "inherited":
        fx.write_status(fx.verified_upgrade_payload())
    kwargs = {"preserve_activation_state": True} if mode == "explicit" else {}
    post = fx.collect_accept(**kwargs)
    assert post["status"] == "failed"
    assert any(row["name"] == "timers" and row["status"] == "failed" for row in post["checks"])
    summary = acceptance.summarize(post, baseline)
    assert summary["status"] == "failed"


def test_preserve_cli_help_notes_load_state_gate_without_overclaiming_masked(capsys):
    with pytest.raises(SystemExit) as excinfo:
        acceptance.main(["--help"])
    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert "--preserve-activation-state" in help_text
    assert "LoadState=loaded" in help_text
    assert "masked" not in help_text.lower()
