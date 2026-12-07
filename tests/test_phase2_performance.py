import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from src.application import config_yaml, runtime_config_freshness, service_deploy
from src.application.secret_store.contracts import SecretStatus, SnapshotSecretProvider
from src.application.secret_store import runtime as secret_runtime
from src.application.settings import effective
from tests.test_notification_perception_read_tool import _row
from tests.test_runtime_config_identity import _build_us_yaml_runtime


def test_cli_and_tool_lookup_import_only_requested_modules():
    subprocess.run(
        [sys.executable, "-c", """
import sys
from src.interfaces.cli.main import parse_args
assert parse_args(["version"]).command == "version"
assert "src.interfaces.cli.operator_ops" not in sys.modules
from src.application import agent_tool_registry as registry
assert registry.get_tool_definition("notification_perception_read").name == "notification_perception_read"
assert "src.application.agent_tools.positions" not in sys.modules
assert registry._TOOL_MODULE_BY_NAME.keys() == registry.AGENT_TOOL_REGISTRY.keys()
for module in registry.AGENT_TOOL_MODULES:
    for tool in module.TOOLS:
        if tool.enabled:
            assert registry._TOOL_MODULE_BY_NAME[tool.name] == module.__name__.split(".")[-1]
"""],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )


def test_systemd_status_batch_reused_by_a_later_snapshot_consumer(monkeypatch):
    calls = []
    names = [f"fixture-{idx}.service" for idx in range(24)]
    profile = {"service_provider": "systemd", "services": names}

    def runner(command, **kwargs):
        calls.append(command)
        rows = [
            f"Id={name}\nActiveState={'inactive' if name == names[-1] else 'active'}"
            f"\nUnitFileState={'disabled' if name == names[-1] else 'enabled'}\nResult=success\nExecMainStatus=0"
            for name in names
        ]
        return SimpleNamespace(stdout="\n\n".join(rows), stderr="", returncode=0)

    monkeypatch.setattr(service_deploy, "_STATUS_RUNNER", runner)
    with service_deploy._service_status_read_scope():
        first = service_deploy.service_status_from_profile(profile, include_status=True, run_cmd=runner)
        second = service_deploy.service_status_from_profile(profile, include_status=True, include_enabled=True, run_cmd=runner)
        assert service_deploy._systemd_properties([names[-1]])[names[-1]]["Result"] == "success"
    assert len(calls) == 1
    assert calls[0][1:4] == ["show", "--property=Id,ActiveState,UnitFileState,Result,ExecMainStatus", "--"]
    assert [row["status"] for row in first["services"]] == ["ok"] * 23 + ["warn"]
    assert second["services"][-1]["enabled"]["stdout"] == "disabled"


def test_yaml_freshness_reuses_verified_bytes_but_checks_tampered_metadata(tmp_path, monkeypatch):
    runtime = _build_us_yaml_runtime(tmp_path)
    source = tmp_path / "config.yaml"
    config = json.loads(runtime.read_text())
    item = next(item for item in config["_generated"]["sources"] if item.get("effective"))

    def check():
        return runtime_config_freshness._check_yaml_effective_source(item, repo_root=tmp_path, market="us")

    assert check() is None
    replacement = tmp_path / "replacement.yaml"
    replacement.write_bytes(source.read_bytes())
    replacement.replace(source)
    with monkeypatch.context() as patch:
        def unexpected_parse(path):
            raise AssertionError(path)
        patch.setattr(config_yaml, "_load_yaml_config_snapshot", unexpected_parse)
        assert check() is None
        item["effective"]["sha256"] = "0" * 64
        assert check()["code"] == "source_changed"
    original = source.stat()
    source.write_text(source.read_text().replace("NVDA", "MSFT"))
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert check()["code"] == "source_changed"


def test_secret_status_caches_provenance_after_get():
    calls = []

    class Provider:
        backend_name = "synthetic"

        def get(self, name, **kwargs):
            return "fixture"

        def status(self, name, **kwargs):
            calls.append(name)
            return SecretStatus(name, True, self.backend_name, "memory")

    provider = SnapshotSecretProvider(Provider())
    assert provider.get("credential") == "fixture"
    assert provider.status("credential") == provider.status("credential")
    assert calls == ["credential"]


def test_explicit_secret_status_snapshot_ends_with_the_status_read(monkeypatch):
    calls = []

    class Provider:
        def status(self, name, *, legacy_env_name):
            calls.append(legacy_env_name)
            return SecretStatus(name, True, "synthetic", "memory")

    monkeypatch.setattr(secret_runtime, "_provider_for", lambda **kwargs: Provider())
    with secret_runtime._secret_status_read_scope():
        for _ in range(3):
            assert secret_runtime.resolve_secret_status("credential", environ={}, legacy_env_name="A").configured
        assert secret_runtime.resolve_secret_status("credential", environ={}, legacy_env_name="B").configured
    assert secret_runtime.resolve_secret_status("credential", environ={}, legacy_env_name="A").configured
    assert calls == ["A", "B", "A"]


def test_effective_env_reuses_parse_and_defensively_copies_metadata(tmp_path, monkeypatch):
    path = tmp_path / "options-monitor.env"
    path.write_text("FLAG=1\nFLAG=2\n")
    parse = effective._parse_env_file_with_metadata
    calls = []

    def parse_once(text):
        calls.append(text)
        return parse(text)

    monkeypatch.setattr(effective, "_parse_env_file_with_metadata", parse_once)
    first = effective.build_effective_env(environ={}, env_file=path)
    first.values["FLAG"] = "3"
    first.env_file_duplicate_keys[0].clear()
    second = effective.build_effective_env(environ={}, env_file=path)
    assert second.values["FLAG"] == "2"
    assert second.env_file_duplicate_keys[0]
    assert len(calls) == 1
    path.write_text("FLAG=5\n")
    assert effective.build_effective_env(environ={}, env_file=path).values["FLAG"] == "5"
    assert len(calls) == 2


def test_effective_env_drops_cached_values_when_file_loses_read_permission(tmp_path):
    path = tmp_path / "options-monitor.env"
    path.write_text("FLAG=1\n")
    assert effective.build_effective_env(environ={}, env_file=path).values["FLAG"] == "1"
    path.chmod(0)
    result = effective.build_effective_env(environ={}, env_file=path)
    assert result.env_file_loaded is False
    assert "FLAG" not in result.values
    assert result.warnings


def test_audit_heap_preserves_ties_escaped_json_and_malformed_count(tmp_path):
    from src.application.notification_perception_read import read_notification_perception_events

    path = tmp_path / "output_shared/state/audit_events.jsonl"
    path.parent.mkdir(parents=True)
    rows = []
    for idx in range(25):
        row = _row(f"run-{idx}", "notification_prepared", "chat")
        row["event_at_utc"] = "2026-09-23T12:00:00+00:00"
        rows.append(json.dumps(row).replace("notification_perception", "\\u006eotification_perception"))
    path.write_text("\n".join([*rows, "{broken", "[]", ""]))
    result = read_notification_perception_events(
        repo_root=tmp_path, start_utc="2026-09-23T00:00:00Z", end_utc="2026-09-24T00:00:00Z", limit=3,
    )
    assert [event["run_id"] for event in result["events"]] == ["run-24", "run-23", "run-22"]
    assert result["summary"]["malformed_count"] == 2
