"""Automatic deployment excludes both legacy roles. Existing assets require review."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from subprocess import CompletedProcess

import pytest

from scripts import om_root_upgrade as root
from src.application import service_deploy as deploy, service_drift as drift, service_upgrade as upgrade
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import healthcheck_impl, runtime_status_impl
from src.application.channels import status as channels
from src.application.quality.runtime_checks import build_runtime_checks
from src.application.service_lifecycle import service_lifecycle, launchd_upgrade_state
from src.application.service_deploy import (
    managed_systemd_unit_names,
    render_service_bundle,
    render_service_bundle_from_profile,
)

BOT_UNIT = "options-monitor-group-query-bot-gq-main.service"
API_UNIT = "options-monitor-group-query-api-gq-main.service"
FEISHU_SECRET = "group_query_bot.feishu.app_secret"
LLM_SECRET = "group_query_bot.llm.api_key"
API_SECRET = "group_query_bot.query_api.token"


def _render(tmp_path, *, target="systemd", **options):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    runtime = tmp_path / "runtime"
    base = dict(target=target, repo_root=repo, runtime_root=runtime,
                accounts=["fixture"], markets=["us"],
                use_default_deploy_user=False,
                deploy_home=tmp_path / "home")
    base.update(options)
    return render_service_bundle(**base)


def _instances(tmp_path):
    return [{"instance_id": "gq-main",
             "bot_config": str(tmp_path / "bot.json"),
             "api_config": str(tmp_path / "api.json")}]


def _files(bundle):
    return {item["relative_path"]: item for item in bundle["files"]}


def _profile(bundle):
    return json.loads(_files(bundle)["service.profile.json"]["content"])


def test_default_render_has_no_group_query_units(tmp_path):
    bundle = _render(tmp_path)

    assert not any("group-query" in path for path in _files(bundle))
    profile = _profile(bundle)
    assert "group_query_bot_instances" not in profile
    assert [entry["name"] for entry in profile["services"] if "group-query" in entry["name"]] == []
    assert not any("group-query" in unit
                   for unit in managed_systemd_unit_names(accounts=["fixture"]))


NORMAL = "options-monitor-feishu-ws.service"


def forbidden(*args, **kwargs):
    pytest.fail("unexpected external operation")


@pytest.mark.parametrize("target", ["systemd", "launchd"])
def test_no_generation_or_legacy_replay(tmp_path, target):
    options = {"include_secret_credentials": target == "systemd"}
    bundle = _render(tmp_path, target=target, group_query_bot_instances=[], **options)
    assert "group-query" not in json.dumps(bundle)
    assert "group_query_bot." not in json.dumps(bundle)
    with pytest.raises(ValueError, match=deploy.GROUP_QUERY_REVIEW):
        _render(tmp_path, target=target, group_query_bot_instances=_instances(tmp_path), **options)
    profile = _profile(bundle)
    profile["group_query_bot_instances"] = _instances(tmp_path)
    with pytest.raises(ValueError, match=deploy.GROUP_QUERY_REVIEW):
        render_service_bundle_from_profile(provider=target, profile=profile, repo_root=tmp_path, runtime_root=tmp_path)
    assert not managed_systemd_unit_names(accounts=[], group_query_bot_instance_ids=["gq-main"]) & {BOT_UNIT, API_UNIT}


@pytest.mark.parametrize("fragment", [
    {"services": [BOT_UNIT]}, {"services": [{"name": API_UNIT}]},
    {"services": [{"label": "com.options-monitor." + BOT_UNIT.removesuffix(".service")}]},
    {"restart": {"services": [API_UNIT]}}, {"restart_services": [BOT_UNIT]},
    {"restart": {"restart_services": [{"name": API_UNIT}]}},
    {"restart": {"command_prefix": ["systemctl", "restart", BOT_UNIT]}},
    {"restart_command": "systemctl restart " + API_UNIT},
    {"restart": {"sudoers": ["fixture ALL=(root) NOPASSWD: /bin/systemctl restart " + BOT_UNIT]}},
    {"secret_credentials": {"service_credentials": {BOT_UNIT: [FEISHU_SECRET, LLM_SECRET, API_SECRET]}}},
    {"secret_credentials": {"service_credentials": {API_UNIT: [API_SECRET]}}},
    {"group_query_bot_instances": [{"instance_id": "old"}]},
])
def test_partial_legacy_profiles_block_mutations_before_commands(tmp_path, fragment, monkeypatch):
    profile = {"service_provider": "systemd", **fragment}
    path = tmp_path / "service.profile.json"
    path.write_text(json.dumps(profile))
    monkeypatch.setattr(root, "PROFILE", path)
    with pytest.raises(ValueError, match=deploy.GROUP_QUERY_REVIEW):
        root.deployment_profile()
    args = dict(repo_root=tmp_path, runtime_root=tmp_path, run_cmd=forbidden, confirm=True)
    for action in ("install", "start", "stop"):
        with pytest.raises(AgentToolError, match=deploy.GROUP_QUERY_REVIEW):
            service_lifecycle(action, **args)
    for operation in (upgrade.service_upgrade, upgrade.service_rollback):
        result = operation(**args)
        assert result["status"] == deploy.GROUP_QUERY_REVIEW and not result["operations"]
    for override in (None, {"service_provider": "systemd", "services": [NORMAL]}):
        result = drift.service_drift(**args, profile=override, systemd_unit_root=tmp_path)
        assert result["reason"] == deploy.GROUP_QUERY_REVIEW and not result["operations"]
    migrated = drift.migrate_service_credentials(**args, secret_credential_delivery="runtime-files",
                                                 systemd_unit_root=tmp_path)
    assert not migrated["ok"] and migrated["reason"] == deploy.GROUP_QUERY_REVIEW
    with pytest.raises(AgentToolError, match=deploy.GROUP_QUERY_REVIEW):
        launchd_upgrade_state(profile={"service_provider": "launchd"}, repo_root=tmp_path,
                              runtime_root=tmp_path, run_cmd=forbidden)
    with pytest.raises(upgrade.ServiceTransitionError, match=deploy.GROUP_QUERY_REVIEW):
        upgrade._reconcile_services_from_current_release(repo_link=tmp_path, target_dir=tmp_path,
            runtime=tmp_path, activation_policy="ensure_active", run_cmd=forbidden)
    with pytest.raises(upgrade.ServiceTransitionError, match=deploy.GROUP_QUERY_REVIEW):
        upgrade._restore_services_from_release(previous_dir=tmp_path, repo_link=tmp_path, runtime_root=tmp_path,
            previous_profile=profile, restart_services=True, activation_policy="ensure_active",
            preserved_activation_states={}, run_cmd=forbidden, operations=[])
    assert path.read_text() == json.dumps(profile)
    assert list(tmp_path.iterdir()) == [path]


def test_only_normal_service_is_probed_and_restarted(tmp_path):
    names = [BOT_UNIT, NORMAL, API_UNIT]
    profile = {"service_provider": "systemd", "services": names, "restart": {"services": names}}
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "active", "")

    status = deploy.service_status_from_profile(profile, include_status=True, run_cmd=runner)
    assert status["manual_review_required"] == deploy.GROUP_QUERY_REVIEW
    assert [s["name"] for s in status["services"]] == [NORMAL]
    assert upgrade._restart_services_from_loaded_profile(profile=profile, run_cmd=runner, operations=[]) == [NORMAL]
    assert calls and all(cmd[-1] == NORMAL for cmd in calls)
    assert calls[-1][-2:] == ["restart", NORMAL]


@pytest.mark.parametrize("unit", [BOT_UNIT, API_UNIT])
def test_orphan_dropin_and_stale_bundle_protected(tmp_path, unit):
    directory = tmp_path / (unit + ".d")
    directory.mkdir()
    path = directory / drift.SECRET_CREDENTIAL_DROPIN
    path.write_text("fixture")
    assert drift._installed_managed_files(provider="systemd", expected_files={},
                                          ctx={"systemd_unit_root": tmp_path}) == []
    assert path.read_text() == "fixture"
    assert not root.allowed_name(unit)
    with pytest.raises(ValueError):
        root.unit_path(str(path.relative_to(tmp_path)))
    with pytest.raises(ValueError):
        root.handle(["-n", "systemctl", "restart", unit], None, {}, [unit])
    with pytest.raises(ValueError, match=deploy.GROUP_QUERY_REVIEW):
        deploy.write_service_bundle({"files": [{"relative_path": "first"}, {"relative_path": unit}]}, tmp_path)
    assert not (tmp_path / "first").exists()


def test_instance_ids_that_share_a_unit_name_are_rejected(tmp_path):
    instances = [
        {"instance_id": "gq_main", "bot_config": str(tmp_path / "bot.json"),
         "api_config": str(tmp_path / "api.json")},
        {"instance_id": "gq-main", "bot_config": str(tmp_path / "bot2.json"),
         "api_config": str(tmp_path / "api2.json")},
    ]
    with pytest.raises(ValueError):
        _render(tmp_path, group_query_bot_instances=instances)


@pytest.mark.parametrize("instances", [
    [{"instance_id": "gq-main", "bot_config": "/tmp/bot.json"}],
    [{"instance_id": "gq-main", "bot_config": "/tmp/bot.json",
      "api_config": "/tmp/api.json", "extra": "unexpected"}],
    [{"instance_id": "gq main", "bot_config": "/tmp/bot.json",
      "api_config": "/tmp/api.json"}],
    [{"instance_id": "gq-main", "bot_config": "/tmp/bot.json",
      "api_config": "/tmp/api.json"},
     {"instance_id": "gq-main", "bot_config": "/tmp/bot2.json",
      "api_config": "/tmp/api2.json"}],
])
def test_invalid_instance_declarations_are_rejected(tmp_path, instances):
    with pytest.raises(ValueError):
        _render(tmp_path, group_query_bot_instances=instances)


def test_manual_review_survives_health_and_channel_summaries(tmp_path):
    profile = {"service_provider": "systemd", "services": [BOT_UNIT, NORMAL, API_UNIT]}
    path = tmp_path / "service.profile.json"
    path.write_text(json.dumps(profile))
    review = deploy.GROUP_QUERY_REVIEW
    data = {"profile_path": str(path)}
    _, meta = channels._merge_service_profile_payload(data, base=tmp_path, runtime_root=tmp_path)
    assert meta["manual_review_required"] == review
    ws, _ = healthcheck_impl._feishu_ws_service_check(data, mask_path=str)
    assert ws["value"]["manual_review_required"] == review
    assert ws["value"]["service_present"]
    status = deploy.service_status_from_profile(profile)
    assert runtime_status_impl._status_safe_service_profile(status)["manual_review_required"] == review
    assert not upgrade._compact_service_health({"ok": True}, profile=profile)["ok"]
    assert upgrade._post_upgrade_service_health(profile=profile, repo_root=tmp_path, run_cmd=forbidden,
                                                 operations=[])["status"] == review
    status["services"][0]["status"] = "ok"
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    checks = build_runtime_checks(runtime_statuses=[{"service_profile": status}],
                                  observed_at_utc=now.isoformat(), now=now)
    assert checks[0]["status"] == "unknown"
    assert checks[0]["observed"]["manual_review_required"]


def test_bundle_write_cannot_replace_existing_legacy_profile(tmp_path):
    path = tmp_path / "service.profile.json"
    original = json.dumps({"services": [API_UNIT]})
    path.write_text(original)
    with pytest.raises(ValueError, match=deploy.GROUP_QUERY_REVIEW):
        deploy.write_service_bundle(_render(tmp_path), tmp_path)
    assert path.read_text() == original and not (tmp_path / "systemd").exists()


def test_saved_profile_alone_blocks_compensation_and_embedded_restart(tmp_path):
    profile = {"services": [BOT_UNIT], "restart": {"command_prefix": ["systemctl", "restart", API_UNIT]}}
    with pytest.raises(upgrade.ServiceTransitionError, match=deploy.GROUP_QUERY_REVIEW):
        upgrade._restore_services_from_release(previous_dir=tmp_path, repo_link=tmp_path, runtime_root=tmp_path,
            previous_profile=profile, restart_services=True, activation_policy="ensure_active",
            preserved_activation_states={}, run_cmd=forbidden, operations=[])
    with pytest.raises(upgrade.ServiceTransitionError, match=deploy.GROUP_QUERY_REVIEW):
        upgrade._restart_services_from_loaded_profile(profile={**profile, "service_provider": "systemd"},
                                                       run_cmd=forbidden, operations=[])


def test_finding_09_independent_group_query_units_excluded_from_drift_and_legacy_feishu_cred(
    tmp_path, monkeypatch
):
    # Independent decoupled group-query systemd units + legacy drop-in coexist on host
    unit_dir = tmp_path / "systemd-units"
    unit_dir.mkdir()
    for unit in (BOT_UNIT, API_UNIT):
        (unit_dir / unit).write_text("[Unit]\nDescription=independent\n")
    dropin_dir = unit_dir / f"{BOT_UNIT}.d"
    dropin_dir.mkdir()
    (dropin_dir / drift.FEISHU_AGENT_CREDENTIAL_DROPIN).write_text("[Service]\n")
    legacy_dir = tmp_path / "legacy-cred"
    legacy_dir.mkdir()
    fake_legacy_unit = legacy_dir / "options-monitor-feishu-agent-credential.service"
    fake_legacy_unit.write_text("[Unit]\n")
    monkeypatch.setattr(drift, "LEGACY_FEISHU_AGENT_CREDENTIAL_UNIT_PATH", fake_legacy_unit)

    # _installed_units excludes independent group-query units (matches _installed_managed_files)
    assert drift._installed_units(
        provider="systemd",
        expected_files={},
        ctx={"systemd_unit_root": unit_dir},
    ) == []

    # _effective_profile_with_legacy_feishu_credential ignores group-query drop-ins
    clean_profile = {"service_provider": "systemd", "services": [NORMAL]}
    effective, notes = drift._effective_profile_with_legacy_feishu_credential(
        clean_profile,
        ctx={"provider": "systemd", "systemd_unit_root": unit_dir},
    )
    assert "feishu_agent_credential" not in effective
    assert notes == []

    # Clean OM bundle + coexisting independent group-query units produce zero extra_installed_units
    om_root = tmp_path / "om"
    om_root.mkdir()
    bundle = _render(om_root)
    profile = _profile(bundle)
    unit_root = tmp_path / "etc-systemd"
    unit_root.mkdir()
    (unit_root / BOT_UNIT).write_text("[Unit]\nDescription=independent bot\n")
    (unit_root / API_UNIT).write_text("[Unit]\nDescription=independent api\n")
    for item in bundle["files"]:
        if item.get("kind") == "systemd_unit":
            name = item["relative_path"].split("/")[-1]
            (unit_root / name).write_text(item["content"])
    expected_units = {
        item["relative_path"].split("/")[-1]: item
        for item in bundle["files"]
        if item.get("kind") == "systemd_unit"
    }
    installed = drift._installed_units(
        provider="systemd",
        expected_files=expected_units,
        ctx={"systemd_unit_root": unit_root},
    )
    assert BOT_UNIT not in installed
    assert API_UNIT not in installed
    assert set(installed) == set(expected_units)
    assert profile["service_provider"] == "systemd"


@pytest.mark.parametrize("kind", ["managed_dir", "managed_symlink", "source_dir", "source_symlink"])
def test_legacy_group_query_plugin_install_blocks_upgrade_and_rollback_selection(tmp_path, kind):
    from src.application.plugin_runtime import plugin_store, source_plugin_store

    release_dir = tmp_path / "releases" / "4.6.122"
    release_dir.mkdir(parents=True)
    (release_dir / "VERSION").write_text("4.6.122\n", encoding="utf-8")
    assert upgrade._managed_plugin_selection(release_dir) == []

    store = plugin_store(release_dir) if kind.startswith("managed_") else source_plugin_store(release_dir)
    store.mkdir(parents=True, exist_ok=True)
    target = store / "group-query-bot"
    if kind.endswith("_dir"):
        target.mkdir()
    else:
        target.symlink_to(tmp_path / "dangling-target")

    with pytest.raises(upgrade.ServiceTransitionError, match=deploy.GROUP_QUERY_REVIEW) as exc_info:
        upgrade._managed_plugin_selection(release_dir)
    assert exc_info.value.status == deploy.GROUP_QUERY_REVIEW

