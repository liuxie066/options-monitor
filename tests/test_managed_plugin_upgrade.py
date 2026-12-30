"""Managed wheels survive the real upgrade facade; all transport/services are offline."""
from __future__ import annotations

import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
from types import SimpleNamespace
import venv

import pytest
from packaging.requirements import Requirement

from src.application import plugin_distribution as distribution, plugin_release as release, runtime_bundle, service_upgrade as upgrade
from src.application.plugin_runtime import PLUGINS, external_plugin_ids, plugin_store, read_managed_plugin
from tests.plugin_release_helpers import copy_channel_core, copy_provider_core, provider_test_dependencies, wheel_files, write_wheel
from tests.test_pm_package_upgrade import OfflineRuntime, _bundled_runtime, transition


ROOT = Path(__file__).resolve().parents[1]


def _publication(version: str, *, broken: str | None = None):
    """Real plugin sources with verified wheel METADATA/RECORD/digests."""
    catalog = {"schema_version": 1, "repository": runtime_bundle.REPOSITORY,
               "om_version": version, "tag": f"v{version}", "commit": "a" * 40, "plugins": []}
    assets = {}
    for plugin_id in external_plugin_ids():
        item = PLUGINS[plugin_id]
        module, name = item["module"], item["distribution"].replace("-", "_")
        source = ROOT / "plugins" / item["source"] / "src"
        files = wheel_files(item["distribution"], module, version)
        files.update({p.relative_to(source).as_posix(): p.read_bytes() for p in (source / module).rglob("*.py")})
        if plugin_id == broken:
            files[f"{module}/__init__.py"] = b"raise ImportError('broken target wheel')\n"
        buffer = io.BytesIO()
        write_wheel(buffer, files)
        asset = f"{name}-{version}-py3-none-any.whl"
        assets[asset] = buffer.getvalue()
        catalog["plugins"].append({"id": plugin_id, "distribution": item["distribution"], "module": module,
                                   "version": version, "requires_python": ">=3.12", "asset": asset,
                                   "sha256": hashlib.sha256(assets[asset]).hexdigest(), "size": len(assets[asset])})
    assets["om-plugins.json"] = json.dumps(catalog).encode()
    base = f"https://github.com/{runtime_bundle.REPOSITORY}/releases/download/v{version}/"
    release = {"tag_name": f"v{version}", "draft": False, "prerelease": False,
               "assets": [{"name": name, "state": "uploaded", "size": len(data),
                           "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                           "browser_download_url": base + name} for name, data in assets.items()]}
    return release, {base + name: data for name, data in assets.items()}


def _release_code(release: Path):
    paths = ["src/__init__.py", "src/application/__init__.py", "src/application/plugin_runtime.py",
             "src/application/position_advice_plugin.py",
             "src/application/portfolio_management.py", "src/application/portfolio_management_contract.py",
             "domain/__init__.py", "domain/domain/__init__.py"]
    paths += [f"domain/domain/{name}.py" for name in (
        "close_advice", "option_position_identity", "expiration_dates", "symbol_identity", "trade_contract_identity", "money",
    )]
    for name in paths:
        destination = release / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    shutil.copytree(ROOT / "domain/domain/position_advice", release / "domain/domain/position_advice",
                    dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    copy_channel_core(ROOT, release)
    copy_provider_core(ROOT, release)
    for plugin_id in external_plugin_ids():
        item = PLUGINS[plugin_id]
        destination = release / "plugins" / item["source"] / "pyproject.toml"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "plugins" / item["source"] / "pyproject.toml", destination)
        shutil.copytree(ROOT / "plugins" / item["source"] / "src", destination.parent / "src",
                        dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))


def _inventory(path: Path):
    return {p.relative_to(path).as_posix(): p.read_bytes()
            for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts}


def _python_proxy(executable: Path, runtime_python: Path):
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text(f'#!/bin/sh\nexec {shlex.quote(str(runtime_python))} "$@"\n')
    executable.chmod(0o755)


def _offline_import(command, **kwargs):
    assert command[1:3] == ["-I", "-c"], "only isolated import checks may execute"
    prelude = (
        "import socket, urllib.request\n"
        "def forbidden(*args, **kwargs): raise AssertionError('network during import validation')\n"
        "socket.socket.connect = socket.socket.connect_ex = forbidden\n"
        "urllib.request.urlopen = forbidden\n"
    )
    return subprocess.run([*command[:3], prelude + command[3], *command[4:]], **kwargs)


@pytest.fixture(scope="module")
def managed_python(tmp_path_factory):
    # CI installs development plugins into its controller environment. Targets
    # model fresh runtime environments, so their real subprocesses must not
    # inherit that package ownership from sys.executable.
    environment = tmp_path_factory.mktemp("managed-target-python")
    venv.EnvBuilder(with_pip=False).create(environment)
    # Use the API model by default; an explicit site exercises the real SDK closure.
    sdk_site = os.environ.get("OM_CHANNEL_TEST_SDK_SITE")
    if not sdk_site:
        sdk = tmp_path_factory.mktemp("managed-sdk-api")
        files = {
            "lark_oapi/__init__.py": (
                "from types import SimpleNamespace\n"
                "def forbidden(*args, **kwargs): raise AssertionError('SDK call during validation')\n"
                "ws = SimpleNamespace(Client=forbidden)\n"
                "EventDispatcherHandler = SimpleNamespace(builder=forbidden)\n"
            ),
            "lark_oapi/core/__init__.py": "",
            "lark_oapi/core/enum.py": "class LogLevel:\n    INFO = 1\n",
            "lark_oapi-1.6.5.dist-info/METADATA": "Name: lark-oapi\nVersion: 1.6.5\n",
        }
        for name, contents in files.items():
            path = sdk / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        (sdk / "lark_oapi-1.6.5.dist-info/RECORD").write_text(
            "".join(f"{name},,\n" for name in files)
        )
        sdk_site = str(sdk)
    site = next((environment / "lib").glob("python*/site-packages"))
    provider_test_dependencies(site)
    pending, checked = ["lark-oapi", "packaging"], set()
    while pending:
        name = pending.pop()
        if name.lower().replace("_", "-") in checked:
            continue
        checked.add(name.lower().replace("_", "-"))
        dist = (next(importlib.metadata.Distribution.discover(name=name, path=[sdk_site]), None)
                if name != "packaging" else importlib.metadata.distribution(name))
        assert dist is not None, f"SDK dependency missing: {name} in {sdk_site}"
        assert dist.files, f"SDK dependency has no file inventory: {name}"
        for path in dist.files:
            if ".." in path.parts or path.suffix == ".pyc":
                continue
            source, destination = Path(dist.locate_file(path)), site / path
            if source.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
        for declaration in dist.requires or ():
            requirement = Requirement(declaration)
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
                pending.append(requirement.name)
    return environment / "bin/python"


@pytest.fixture(params=["source", "bundle"])
def managed_transition(monkeypatch, transition, request, managed_python):
    previous, target, current, events = transition
    for release in (previous, target):
        _release_code(release)
        _python_proxy(release / ".venv/bin/python", managed_python)
    bundled = request.param == "bundle"
    if bundled:
        for release in (previous, target):
            # Published bundles contain core/runtime files, never plugin source packages.
            shutil.rmtree(release / "plugins")
            _bundled_runtime(release)
            _python_proxy(release / runtime_bundle.PYTHON, managed_python)
            manifest_path = release / runtime_bundle.MANIFEST
            manifest = json.loads(manifest_path.read_text())
            manifest["files"][runtime_bundle.PYTHON] = runtime_bundle.sha256(release / runtime_bundle.PYTHON)
            manifest_path.write_text(json.dumps(manifest))
        monkeypatch.setattr(upgrade, "_materialize_runtime_bundle", lambda **_: {"method": "fixture"})
        monkeypatch.setattr(runtime_bundle, "validate_runtime", lambda root: {"ok": True})
    releases, downloads = {}, {}
    for version in ("1.0.0", "1.0.1"):
        release, data = _publication(version)
        releases["v" + version] = release
        downloads.update(data)
    requests = []

    class Response(io.BytesIO):
        def __init__(self, url, data):
            super().__init__(data)
            self.url = url

        def geturl(self):
            return self.url

    def urlopen(request, **kwargs):
        url = request if isinstance(request, str) else request.full_url
        requests.append(url)
        if url.startswith(f"https://api.github.com/repos/{runtime_bundle.REPOSITORY}/releases/tags/"):
            return Response(url, json.dumps(releases[url.rsplit("/", 1)[1]]).encode())
        assert url in downloads, f"unexpected network request: {url}"
        return Response(url, downloads[url])

    monkeypatch.setattr(runtime_bundle, "build_opener", lambda *handlers: SimpleNamespace(open=urlopen))
    monkeypatch.setattr(distribution, "_environment_version", lambda _: None)
    run_state = {"upgrading": False}
    staged_commands = []

    def staged_import(command, **kwargs):
        if run_state["upgrading"]:
            assert command[0] == str(upgrade._release_python(target)), "staged validation must use target Python"
            assert command[4] == str(target)
            if "validate_plugin_import" in command[3]:
                staged_commands.append(command)
                events.append("managed_staged_validate")
        return _offline_import(command, **kwargs)

    monkeypatch.setattr(distribution, "subprocess", SimpleNamespace(run=staged_import, TimeoutExpired=subprocess.TimeoutExpired))
    runtime = current.parent / "runtime"
    runtime.mkdir()
    config = runtime / "config.us.json"
    config.write_text(json.dumps({"portfolio_management": {"enabled": False}, "close_advice": {"enabled": False}}))
    profile = runtime / "service.profile.json"
    profile.write_text(json.dumps({"service_provider": "systemd", "config_paths": {"us": str(config)}}))
    for name, event, result in (
        ("_reconcile_services_from_current_release", "services", {"summary": {"ok": True}}),
        ("_restart_services_from_loaded_profile", "restart", []),
        ("_post_upgrade_service_health", "health", {"ok": True}),
    ):
        monkeypatch.setattr(upgrade, name, lambda _event=event, _result=result, **_: events.append(_event) or _result)
    old_switch = upgrade._switch_current_symlink

    def switch(**kwargs):
        events.append("switch")
        return old_switch(**kwargs)

    monkeypatch.setattr(upgrade, "_switch_current_symlink", switch)
    offline = OfflineRuntime(previous, installed=False)
    offline.message_packages = [False, False]
    offline.provider_packages = []
    target_interpreter = {"python": managed_python}
    validation_commands = []

    def runner(command, **kwargs):
        if "-c" in command and "plugin_installed" in command[command.index("-c") + 1] and "position-advice" in command[command.index("-c") + 1]:
            return _offline_import(command, **kwargs)
        if "-c" in command and "for key,name in" in command[command.index("-c") + 1]:
            return subprocess.CompletedProcess(command, 0, json.dumps(offline.provider_packages), "")
        if "-c" in command and "for key in" in command[command.index("-c") + 1]:
            return _offline_import(command, **kwargs)
        if "-c" in command and "read_managed_plugin" in command[command.index("-c") + 1]:
            assert command[0] == str(upgrade._release_python(target))
            assert kwargs.get("timeout") == 180
            assert "sys.dont_write_bytecode = True" in command[command.index("-c") + 1]
            validation_commands.append(command)
            events.append("managed_validate")
            # Run the actual isolated target import check, with the validated test interpreter.
            return _offline_import(command, **kwargs)
        if command[0] == str(upgrade._release_python(previous)) and "-c" in command and (
            "om-feishu-channel-plugin" in command[command.index("-c") + 1]
        ):
            return subprocess.CompletedProcess(command, 0, json.dumps(offline.message_packages), "")
        if bundled and command[0] == str(previous / runtime_bundle.PYTHON):
            return subprocess.CompletedProcess(command, 0, offline.probe_output, "")
        result = offline(command, **kwargs)
        if command[:3] == [sys.executable, "-m", "venv"] or command[:2] == ["uv", "venv"]:
            _python_proxy(Path(command[-1]) / "bin/python", target_interpreter["python"])
        return result

    def run(*, confirm=True, plugin_asset_dir=None):
        run_state["upgrading"] = True
        try:
            return upgrade.service_upgrade(
                repo_root=current, runtime_root=runtime, releases_root=target.parent, cache_root=current.parent / "cache",
                target_version="1.0.1", confirm=confirm, run_cmd=runner, plugin_asset_dir=plugin_asset_dir,
            )
        finally:
            run_state["upgrading"] = False

    def install(plugin_id, root=previous):
        return distribution.install_plugin(plugin_id, repo_root=root, confirm=True,
                                           python_executable=upgrade._release_python(root))

    install("market-opend")
    events.clear()
    requests.clear()
    return SimpleNamespace(previous=previous, target=target, current=current, events=events, runtime=runtime,
                           config=config, profile=profile, requests=requests, releases=releases, downloads=downloads,
                           offline=offline, validation_commands=validation_commands, run=run, install=install,
                           bundled=bundled, staged_commands=staged_commands, target_interpreter=target_interpreter, runner=runner)


@pytest.mark.parametrize("selected", [(), ("pm",), ("feishu",), ("wechat",),
                                     ("feishu", "wechat"), external_plugin_ids()])
@pytest.mark.parametrize("enabled", [False, True])
def test_managed_selection_rotates_wheels_independently_of_config(managed_transition, selected, enabled):
    ctx = managed_transition
    selected = tuple(key for key in external_plugin_ids() if key in {*selected, "market-opend"})
    for plugin_id in selected:
        ctx.install(plugin_id)
    ctx.config.write_text(json.dumps({"portfolio_management": {"enabled": enabled}, "close_advice": {"enabled": enabled},
                                     "channels": {name: {"enabled": enabled, "receive_enabled": enabled,
                                                         "notify_enabled": enabled}
                                                  for name in ("feishu", "wechat_clawbot")}}))
    old_store = _inventory(plugin_store(ctx.previous))
    old_bundle = _inventory(ctx.target) if ctx.bundled else None
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()
    ctx.requests.clear()

    result = ctx.run()

    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert _inventory(plugin_store(ctx.previous)) == old_store
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    for plugin_id in external_plugin_ids():
        receipt = read_managed_plugin(ctx.target, plugin_id)
        if plugin_id in selected:
            assert receipt["om_version"] == receipt["version"] == "1.0.1"
            assert receipt["wheel_sha256"] != read_managed_plugin(ctx.previous, plugin_id)["wheel_sha256"]
            assert receipt["repo_root"] == str(ctx.target.resolve())
        else:
            assert receipt is None
    if selected:
        assert ctx.validation_commands
        assert len(ctx.staged_commands) == len(selected)
        assert ctx.events.index("managed_staged_validate") < ctx.events.index("managed_validate")
        assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")
        assert ctx.events.index("switch") < ctx.events.index("services") < ctx.events.index("restart")
        assert all("/v1.0.1/" in url or url.endswith("/v1.0.1") for url in ctx.requests)
        assert len([url for url in ctx.requests if url.endswith(".whl")]) == len(selected)
    else:
        assert ctx.requests == []
    assert not ctx.offline.pm_installs
    assert not any("./plugins/position-advice" in cmd for cmd in ctx.offline.commands)
    assert not any(f"./plugins/{name}-channel" in cmd for cmd in ctx.offline.commands
                   for name in ("feishu", "wechat"))
    if ctx.bundled:
        assert _inventory(ctx.target) == old_bundle
        runtime_bundle.load_manifest(ctx.target, verify_files=True)
    else:
        expected = upgrade._dependency_hash(ctx.target, include_server=True, installer_mode="pip")
        assert result["runtime_prepare"]["dependency_hash"] == expected
        assert not result["runtime_prepare"]["dependency_context"].get("include_pm")
        assert not result["runtime_prepare"]["dependency_context"].get("include_position_advice")
        assert not result["runtime_prepare"]["dependency_context"].get("include_feishu")
        assert not result["runtime_prepare"]["dependency_context"].get("include_wechat")


def test_upgrade_tolerates_target_catalog_that_adds_an_unknown_official_plugin(managed_transition, monkeypatch):
    ctx = managed_transition
    # The shipped controller knows one fewer official plugin than the target
    # catalog; that older code must not block the managed-plugin migration.
    monkeypatch.setattr(release, "OFFICIAL_PLUGINS",
                        tuple(item for item in release.OFFICIAL_PLUGINS if item[0] != "wechat"))
    result = ctx.run()
    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert read_managed_plugin(ctx.target, "market-opend")["om_version"] == "1.0.1"
    wheels = [url for url in ctx.requests if url.endswith(".whl")]
    assert len(wheels) == 1 and "om_market_opend_plugin" in wheels[0]


def test_new_controller_migrates_legacy_eight_plugin_instance_across_catalog_shrink_while_old_controller_blocks(
    managed_transition, monkeypatch,
):
    """8->6 external wheel shrink (position-advice built-in + group-query-bot retired) blocks old
    controllers before switch, while the new controller previews cleanly and preserves retained plugins.
    """
    ctx = managed_transition
    ctx.install("feishu")
    # Model an authentic pre-retirement v1 8-plugin previous release whose managed selection
    # contains only retained plugins (market-opend + feishu), never group-query-bot.
    legacy_runtime = ctx.previous / "src/application/plugin_runtime.py"
    original_runtime = legacy_runtime.read_text(encoding="utf-8")
    start_marker = "PLUGIN_CATALOG_SCHEMA_VERSION = 2\n"
    end_marker = 'PLUGINS = PLUGIN_CATALOG["plugins"]\n'
    assert start_marker in original_runtime and end_marker in original_runtime
    legacy_catalog_text = (
        "PLUGINS = {\n"
        '    "pm": {"distribution": "om-pm-plugin", "module": "om_pm_plugin", "source": "portfolio-management"},\n'
        '    "position-advice": {"distribution": "om-position-advice-plugin", "module": "om_position_advice_plugin", "source": "position-advice"},\n'
        '    "feishu": {"distribution": "om-feishu-channel-plugin", "module": "om_feishu_channel", "source": "feishu-channel"},\n'
        '    "wechat": {"distribution": "om-wechat-channel-plugin", "module": "om_wechat_channel", "source": "wechat-channel"},\n'
        '    "group-query-bot": {"distribution": "om-group-query-bot-plugin", "module": "om_group_query_bot", "source": "group-query-bot"},\n'
        '    "market-opend": {"distribution": "om-market-opend-plugin", "module": "om_market_opend", "source": "market-opend", "kind": "market"},\n'
        '    "broker-futu": {"distribution": "om-broker-futu-plugin", "module": "om_broker_futu", "source": "broker-futu"},\n'
        '    "broker-longbridge": {"distribution": "om-broker-longbridge-plugin", "module": "om_broker_longbridge", "source": "broker-longbridge"},\n'
        "}\n"
    )
    patched_runtime = (
        original_runtime[: original_runtime.index(start_marker)]
        + legacy_catalog_text
        + original_runtime[original_runtime.index(end_marker) + len(end_marker) :]
    )
    legacy_runtime.write_text(patched_runtime, encoding="utf-8")
    ctx.config.write_text(json.dumps({
        "market": "us",
        "portfolio_management": {"enabled": False},
        "close_advice": {"enabled": False},
    }))
    if ctx.bundled:
        manifest_path = ctx.previous / runtime_bundle.MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["src/application/plugin_runtime.py"] = runtime_bundle.sha256(legacy_runtime)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    target_catalog = json.loads(
        next(data for url, data in ctx.downloads.items() if url.endswith("/v1.0.1/om-plugins.json")).decode("utf-8")
    )
    assert len(target_catalog["plugins"]) == 6

    # 1. Old 8-plugin controller boundary: allow_additional=True still rejects missing known plugins.
    old_official = release.OFFICIAL_PLUGINS + (
        ("position-advice", "om-position-advice-plugin", "om_position_advice_plugin", "position-advice"),
        ("group-query-bot", "om-group-query-bot-plugin", "om_group_query_bot", "group-query-bot"),
    )
    with monkeypatch.context() as mp:
        mp.setattr(release, "OFFICIAL_PLUGINS", old_official)
        with pytest.raises(ValueError, match="duplicate or missing official plugin"):
            release.validate_catalog(target_catalog, om_version="1.0.1", allow_additional=True)
        blocked = ctx.run(confirm=True)
        assert not blocked["ok"] and not blocked["symlink_switched"] and not blocked["changed"]
        assert "duplicate or missing official plugin" in str(blocked.get("error") or "")
        assert ctx.current.resolve() == ctx.previous
        assert "switch" not in ctx.events
        assert read_managed_plugin(ctx.target, "market-opend") is None
        assert read_managed_plugin(ctx.target, "feishu") is None

    # 2. New controller migration path: dry-run preview does not switch or mutate target.
    ctx.events.clear()
    ctx.requests.clear()
    ctx.staged_commands.clear()
    ctx.validation_commands.clear()
    preview = ctx.run(confirm=False)
    assert preview["ok"] and preview["status"] == "dry_run" and preview["changed"] is False
    assert ctx.current.resolve() == ctx.previous
    assert ctx.events == []
    assert read_managed_plugin(ctx.target, "market-opend") is None
    assert read_managed_plugin(ctx.target, "feishu") is None

    # 3. Confirmed apply preserves retained managed plugins, validates them, and switches current.
    applied = ctx.run(confirm=True)
    assert applied["ok"], applied
    assert ctx.current.resolve() == ctx.target
    for plugin_id in ("market-opend", "feishu"):
        receipt = read_managed_plugin(ctx.target, plugin_id)
        assert receipt is not None and receipt["om_version"] == receipt["version"] == "1.0.1"
    for plugin_id in set(PLUGINS) - {"market-opend", "feishu"}:
        assert read_managed_plugin(ctx.target, plugin_id) is None
    assert not (plugin_store(ctx.target) / "group-query-bot").exists()
    assert not (plugin_store(ctx.target) / "position-advice").exists()
    assert len(ctx.staged_commands) == 2 and ctx.validation_commands
    assert ctx.events.index("managed_staged_validate") < ctx.events.index("managed_validate") < ctx.events.index("switch")


@pytest.mark.parametrize("plugin_id", ["feishu", "wechat"])
@pytest.mark.parametrize("other_pip", [False, True])
def test_managed_channels_exclude_source_flags_without_losing_other_pip_selection(
    managed_transition, plugin_id, other_pip,
):
    ctx = managed_transition
    ctx.install(plugin_id)
    # The managed choice wins over duplicate metadata, while the other pip choice survives.
    ctx.offline.message_packages = [plugin_id == "feishu" or other_pip, plugin_id == "wechat" or other_pip]
    before = _inventory(plugin_store(ctx.previous))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()

    result = ctx.run()

    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    if ctx.bundled and other_pip:
        assert not result["ok"] and not result["symlink_switched"]
        assert ctx.current.resolve() == ctx.previous
        assert not ctx.validation_commands
        assert "configs" not in ctx.events and "services" not in ctx.events
        return
    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert read_managed_plugin(ctx.target, plugin_id) is not None
    other = "wechat" if plugin_id == "feishu" else "feishu"
    assert read_managed_plugin(ctx.target, other) is None
    for name in ("feishu", "wechat"):
        source = f"./plugins/{name}-channel"
        commands = [cmd for cmd in ctx.offline.commands if "install" in cmd and
                    (source in cmd or ctx.offline.source_wheels.get(cmd[-1]) == source)]
        assert bool(commands) is (name == other and other_pip)
    assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")


@pytest.mark.parametrize("plugin_id,module", [("feishu", "ws_client"), ("wechat", "ilink_client")])
def test_target_channel_exports_are_validated_even_when_package_root_imports(managed_transition, plugin_id, module):
    ctx = managed_transition
    ctx.install(plugin_id)
    ctx.install(plugin_id, ctx.target)
    directory = plugin_store(ctx.target) / plugin_id
    entry = PLUGINS[plugin_id]["module"] + f"/{module}.py"
    (directory / "site" / entry).write_text("# root imports but the transport API is missing\n")
    path = directory / "receipt.json"
    receipt = json.loads(path.read_text())
    receipt["files"][entry] = runtime_bundle.sha256(directory / "site" / entry)
    path.write_text(json.dumps(receipt))
    assert read_managed_plugin(ctx.target, plugin_id) is not None
    before = _inventory(plugin_store(ctx.previous))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()

    result = ctx.run()

    assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
    assert ctx.current.resolve() == ctx.previous
    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert ctx.validation_commands
    assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart", "health"))


def test_missing_target_sdk_blocks_previously_installed_managed_feishu_before_switch(managed_transition, tmp_path):
    ctx = managed_transition
    ctx.install("feishu")
    ctx.install("feishu", ctx.target)
    environment = tmp_path / "target-without-sdk"
    venv.EnvBuilder(with_pip=False).create(environment)
    python = environment / "bin/python"
    ctx.target_interpreter["python"] = python
    if ctx.bundled:
        _python_proxy(upgrade._release_python(ctx.target), python)
        path = ctx.target / runtime_bundle.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["files"][runtime_bundle.PYTHON] = runtime_bundle.sha256(ctx.target / runtime_bundle.PYTHON)
        path.write_text(json.dumps(manifest))
    before = _inventory(plugin_store(ctx.previous))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()

    result = ctx.run()

    assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
    assert ctx.current.resolve() == ctx.previous
    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert ctx.validation_commands
    assert "lark_oapi" in result["operations"][-1]["stderr"]
    assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart", "health"))


@pytest.mark.parametrize("dependency_install_fails", [False, True])
@pytest.mark.parametrize("installer", ["pip", "uv"])
def test_fresh_target_missing_sdk_stages_dependencies_without_source_install(
    managed_transition, managed_python, monkeypatch, tmp_path, dependency_install_fails, installer,
):
    ctx = managed_transition
    ctx.install("feishu")
    environment = tmp_path / "fresh-target"
    venv.EnvBuilder(with_pip=False).create(environment)
    python = environment / "bin/python"
    ctx.target_interpreter["python"] = python
    if ctx.bundled:
        _python_proxy(upgrade._release_python(ctx.target), python)
        path = ctx.target / runtime_bundle.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["files"][runtime_bundle.PYTHON] = runtime_bundle.sha256(ctx.target / runtime_bundle.PYTHON)
        path.write_text(json.dumps(manifest))
    before = _inventory(plugin_store(ctx.previous))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()
    sdk_site = next((managed_python.parent.parent / "lib").glob("python*/site-packages"))
    original = distribution.subprocess.run
    installations = []
    monkeypatch.setattr(distribution.shutil, "which", lambda name: "/tools/uv" if installer == "uv" else None)

    def offline_install(command, **kwargs):
        if "--target" in command:
            if installer == "uv":
                assert command[:6] == ["/tools/uv", "--no-config", "--no-cache", "--no-python-downloads", "pip", "install"]
                assert command[command.index("--python") + 1] == str(upgrade._release_python(ctx.target))
            else:
                assert command[:4] == [str(upgrade._release_python(ctx.target)), "-I", "-m", "pip"]
                assert "--isolated" in command
            destination = Path(command[command.index("--target") + 1])
            assert destination.is_relative_to(plugin_store(ctx.target))
            assert not destination.is_relative_to(ctx.target)
            assert Path(command[command.index("-c") + 1]) == ctx.target / "constraints/runtime-bundle.txt"
            installations.append(command)
            if dependency_install_fails:
                return subprocess.CompletedProcess(command, 1, "", "offline dependency installation failed")
            shutil.copytree(sdk_site, destination, ignore=shutil.ignore_patterns("__pycache__"))
            return subprocess.CompletedProcess(command, 0, "", "")
        return original(command, **kwargs)

    monkeypatch.setattr(distribution, "subprocess", SimpleNamespace(run=offline_install,
                                                                  TimeoutExpired=subprocess.TimeoutExpired))

    result = ctx.run()

    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert bool(installations) is (not ctx.bundled)
    assert not any("./plugins/feishu-channel" in cmd for cmd in ctx.offline.commands)
    if ctx.bundled or dependency_install_fails:
        assert not result["ok"] and not result["symlink_switched"] and not result["changed"]
        assert ctx.current.resolve() == ctx.previous
        assert read_managed_plugin(ctx.target, "feishu") is None
        assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart", "health"))
    else:
        assert result["ok"], result
        assert ctx.current.resolve() == ctx.target
        assert "lark_oapi/__init__.py" in read_managed_plugin(ctx.target, "feishu")["dependency_files"]
        assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")


@pytest.mark.parametrize("managed_transition", ["source"], indirect=True)
def test_upgrade_reuses_previous_managed_sdk_without_download_or_old_release_dependency(
    managed_transition, managed_python, monkeypatch, tmp_path,
):
    ctx = managed_transition
    environment = tmp_path / "runtime-without-sdk"
    venv.EnvBuilder(with_pip=False).create(environment)
    python = environment / "bin/python"
    site = next((environment / "lib").glob("python*/site-packages"))
    shutil.copytree(Path(importlib.util.find_spec("packaging").origin).parent, site / "packaging")
    provider_test_dependencies(site)
    _python_proxy(upgrade._release_python(ctx.previous), python)
    ctx.target_interpreter["python"] = python
    sdk_site = next((managed_python.parent.parent / "lib").glob("python*/site-packages"))
    original = distribution.subprocess.run
    downloads = []

    def offline_install(command, **kwargs):
        if "--target" in command:
            downloads.append(command)
            assert len(downloads) == 1, "upgrade must reuse the previous SDK without downloading it again"
            shutil.copytree(sdk_site, Path(command[command.index("--target") + 1]),
                            ignore=shutil.ignore_patterns("__pycache__"))
            return subprocess.CompletedProcess(command, 0, "", "")
        return original(command, **kwargs)

    monkeypatch.setattr(distribution, "subprocess", SimpleNamespace(
        run=offline_install, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    ctx.install("feishu")
    previous_receipt = read_managed_plugin(ctx.previous, "feishu")
    before = _inventory(plugin_store(ctx.previous))

    result = ctx.run()

    assert len(downloads) == 1
    assert result["ok"], result.get("error", result)
    assert _inventory(plugin_store(ctx.previous)) == before
    target_receipt = read_managed_plugin(ctx.target, "feishu")
    assert target_receipt["dependency_files"] == previous_receipt["dependency_files"]
    assert target_receipt["version"] == "1.0.1"
    assert target_receipt["repo_root"] == str(ctx.target)
    assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")
    shutil.rmtree(plugin_store(ctx.previous))
    operations = []
    upgrade._validate_target_managed_plugins(
        target_dir=ctx.target, selected=["market-opend", "feishu"],
        run_cmd=ctx.runner, operations=operations,
    )
    assert operations and all(operation["ok"] for operation in operations)


@pytest.mark.parametrize("failure", ["receipt", "missing_wheel", "digest", "import", "target_loader", "target_version"])
@pytest.mark.parametrize("plugin_id", ["pm", "feishu", "wechat"])
def test_managed_failures_leave_previous_store_config_and_services_untouched(managed_transition, failure, plugin_id):
    ctx = managed_transition
    ctx.install(plugin_id)
    prefix = PLUGINS[plugin_id]["distribution"].replace("-", "_") + "-"
    if failure == "receipt":
        (plugin_store(ctx.previous) / plugin_id / "receipt.json").write_text("{invalid")
    elif failure == "missing_wheel":
        ctx.releases["v1.0.1"]["assets"] = [a for a in ctx.releases["v1.0.1"]["assets"] if not a["name"].startswith(prefix)]
    elif failure == "digest":
        url = next(url for url in ctx.downloads if f"/v1.0.1/{prefix}" in url)
        ctx.downloads[url] += b"corrupted download"
    elif failure == "import":
        release, data = _publication("1.0.1", broken=plugin_id)
        ctx.releases["v1.0.1"] = release
        ctx.downloads.update(data)
    elif failure == "target_loader":
        (ctx.target / "src/__init__.py").write_text("# target fails to register its managed finder\n")
        if ctx.bundled:
            path = ctx.target / runtime_bundle.MANIFEST
            manifest = json.loads(path.read_text())
            manifest["files"]["src/__init__.py"] = runtime_bundle.sha256(ctx.target / "src/__init__.py")
            path.write_text(json.dumps(manifest))
    elif failure == "target_version":
        ctx.install(plugin_id, ctx.target)
        path = plugin_store(ctx.target) / plugin_id / "receipt.json"
        receipt = json.loads(path.read_text())
        receipt["version"] = "0.1.0"  # valid file inventory, incompatible host/wheel version
        path.write_text(json.dumps(receipt))
    before = _inventory(plugin_store(ctx.previous))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()

    result = ctx.run()

    assert not result["ok"], result
    assert not result["symlink_switched"] and not result["changed"]
    assert ctx.current.resolve() == ctx.previous
    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart", "health"))
    status = upgrade.load_upgrade_status(runtime_root=ctx.runtime)
    assert status["ok"] is False and status["symlink_switched"] is False


@pytest.mark.parametrize("plugin_id", [key for key in external_plugin_ids() if key != "market-opend"])
def test_explicit_managed_uninstall_does_not_resurrect_target_residue(managed_transition, plugin_id):
    ctx = managed_transition
    ctx.install(plugin_id)
    ctx.install(plugin_id, ctx.target)  # left by a previous interrupted attempt
    distribution.uninstall_plugin(plugin_id, repo_root=ctx.previous, confirm=True)
    before = _inventory(plugin_store(ctx.target))

    result = ctx.run()

    assert not result["ok"], result
    assert ctx.current.resolve() == ctx.previous
    assert _inventory(plugin_store(ctx.target)) == before
    assert read_managed_plugin(ctx.previous, plugin_id) is None
    assert "configs" not in ctx.events and "switch" not in ctx.events


def test_managed_upgrade_preview_never_installs(managed_transition):
    ctx = managed_transition
    ctx.install("pm")
    ctx.requests.clear()
    before = _inventory(plugin_store(ctx.previous))

    result = ctx.run(confirm=False)

    assert result["ok"] and result["status"] == "dry_run", result
    assert ctx.current.resolve() == ctx.previous
    assert read_managed_plugin(ctx.target, "pm") is None
    assert _inventory(plugin_store(ctx.previous)) == before
    assert ctx.requests == [] and ctx.events == []


@pytest.mark.parametrize("damage", [None, "catalog", "wheel", "missing"])
def test_managed_upgrade_imports_verified_local_assets(managed_transition, tmp_path, monkeypatch, damage):
    ctx = managed_transition
    # Emulate a resumed upgrade. The online path already installed the target market plugin.
    ctx.install("market-opend", ctx.target)
    ctx.install("pm")
    catalog_url, catalog = next(
        (url, data) for url, data in ctx.downloads.items() if url.endswith("/v1.0.1/om-plugins.json")
    )
    asset_dir = tmp_path / "offline assets"
    asset_dir.mkdir()
    wheel = next(entry["asset"] for entry in json.loads(catalog)["plugins"] if entry["id"] == "pm")
    wheel_bytes = ctx.downloads[catalog_url.rsplit("/", 1)[0] + "/" + wheel]
    (asset_dir / "om-plugins.json").write_bytes(b"!" + catalog[1:] if damage == "catalog" else catalog)
    if damage != "missing":
        (asset_dir / wheel).write_bytes(b"!" + wheel_bytes[1:] if damage == "wheel" else wheel_bytes)
    downloads = []

    def forbidden_download(url, *args):
        downloads.append(url)
        raise AssertionError("local assets must not fall back to the download endpoint")

    monkeypatch.setattr(runtime_bundle, "download_verified", forbidden_download)
    ctx.requests.clear()
    before = _inventory(plugin_store(ctx.previous))
    preview = ctx.run(confirm=False, plugin_asset_dir=asset_dir)
    assert preview["status"] == "dry_run"
    assert any(str(asset_dir) in operation for operation in preview["planned_operations"])
    assert read_managed_plugin(ctx.target, "pm") is None
    assert ctx.current.resolve() == ctx.previous
    assert not ctx.events

    result = ctx.run(plugin_asset_dir=asset_dir)

    assert downloads == []
    assert all(url.startswith("https://api.github.com/") for url in ctx.requests)
    assert _inventory(plugin_store(ctx.previous)) == before
    if damage is None:
        assert result["ok"], result
        assert ctx.current.resolve() == ctx.target
        assert read_managed_plugin(ctx.target, "pm")["wheel_sha256"] == hashlib.sha256(wheel_bytes).hexdigest()
        assert ctx.events.index("managed_validate") < ctx.events.index("switch")
    else:
        assert not result["ok"], result
        assert "local official plugin asset" in result["error"]
        assert ctx.current.resolve() == ctx.previous
        assert read_managed_plugin(ctx.target, "pm") is None
        assert "switch" not in ctx.events and "restart" not in ctx.events


def test_controller_pm_package_does_not_block_target_managed_upgrade(managed_transition, monkeypatch):
    ctx = managed_transition
    ctx.install("pm")
    before = _inventory(plugin_store(ctx.previous))
    monkeypatch.setattr(distribution, "_environment_version", lambda plugin_id: "0.1.0" if plugin_id == "pm" else None)
    assert distribution._environment_version("pm") == "0.1.0"

    result = ctx.run()

    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert read_managed_plugin(ctx.target, "pm")["version"] == "1.0.1"
    assert _inventory(plugin_store(ctx.previous)) == before
    assert not ctx.offline.pm_installs
    assert len(ctx.staged_commands) == 2
    assert ctx.staged_commands[0][0] == str(upgrade._release_python(ctx.target))
    assert ctx.events.index("managed_staged_validate") < ctx.events.index("managed_validate") < ctx.events.index("switch")


def test_previous_plugin_code_is_never_imported_by_updater(managed_transition):
    ctx = managed_transition
    for plugin_id in external_plugin_ids():
        ctx.install(plugin_id)
        directory = plugin_store(ctx.previous) / plugin_id
        entry = PLUGINS[plugin_id]["module"] + "/__init__.py"
        module = directory / "site" / entry
        module.write_text("raise RuntimeError('previous release plugin must never be imported')\n")
        receipt_path = directory / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["files"][entry] = runtime_bundle.sha256(module)
        receipt_path.write_text(json.dumps(receipt))
        assert read_managed_plugin(ctx.previous, plugin_id) is not None
    before = _inventory(plugin_store(ctx.previous))

    result = ctx.run()

    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert _inventory(plugin_store(ctx.previous)) == before
    assert len(ctx.validation_commands) == 1


def test_partial_target_install_can_retry_without_touching_previous_store(managed_transition):
    ctx = managed_transition
    for plugin_id in external_plugin_ids():
        ctx.install(plugin_id)
    before = _inventory(plugin_store(ctx.previous))
    assets = ctx.releases["v1.0.1"]["assets"]
    ctx.releases["v1.0.1"]["assets"] = [a for a in assets if not a["name"].startswith("om_wechat_channel_")]

    first = ctx.run()

    assert not first["ok"]
    assert ctx.current.resolve() == ctx.previous
    assert "configs" not in ctx.events
    target_pm = read_managed_plugin(ctx.target, "pm")
    assert target_pm is not None
    assert read_managed_plugin(ctx.target, "wechat") is None
    assert _inventory(plugin_store(ctx.previous)) == before
    ctx.releases["v1.0.1"]["assets"] = assets
    ctx.events.clear()
    ctx.requests.clear()

    second = ctx.run()

    assert second["ok"], second
    assert ctx.current.resolve() == ctx.target
    assert read_managed_plugin(ctx.target, "pm") == target_pm
    assert read_managed_plugin(ctx.target, "wechat")["version"] == "1.0.1"
    assert _inventory(plugin_store(ctx.previous)) == before
    assert not any("/om_pm_plugin-" in url for url in ctx.requests)


@pytest.fixture
def managed_rollback(managed_transition, monkeypatch, managed_python):
    ctx = managed_transition
    commands = []
    if not ctx.bundled:
        _python_proxy(upgrade._release_python(ctx.previous), managed_python)

    def runner(command, **kwargs):
        if "-c" in command and "read_managed_plugin" in command[command.index("-c") + 1]:
            assert command[0] == str(upgrade._release_python(ctx.previous))
            assert command[4] == str(ctx.previous)
            commands.append(command)
            ctx.events.append("managed_validate")
            return _offline_import(command, **kwargs)
        return ctx.offline(command, **kwargs)

    def rollback(*, confirm=True, restart_services=False):
        # Rollback must inspect what its own target has, never install or migrate.
        monkeypatch.setattr(distribution, "install_plugin", lambda *a, **kw: pytest.fail("rollback installed a plugin"))
        return upgrade.service_rollback(
            repo_root=ctx.current, runtime_root=ctx.runtime, releases_root=ctx.target.parent,
            to_version="1.0.0", confirm=confirm, restart_services=restart_services, run_cmd=runner,
        )

    return SimpleNamespace(ctx=ctx, run=rollback, commands=commands)


@pytest.mark.parametrize("plugin_id", list(external_plugin_ids()))
@pytest.mark.parametrize("failure", ["receipt", "import"])
@pytest.mark.parametrize("restart_services", [False, True])
def test_managed_rollback_failure_stops_before_configs_and_switch(managed_rollback, plugin_id, failure, restart_services):
    rollback, ctx = managed_rollback, managed_rollback.ctx
    ctx.install(plugin_id)
    assert ctx.run()["ok"]
    directory = plugin_store(ctx.previous) / plugin_id
    receipt_path = directory / "receipt.json"
    if failure == "receipt":
        receipt_path.write_text("{invalid")
    else:
        entry = PLUGINS[plugin_id]["module"] + "/__init__.py"
        module = directory / "site" / entry
        module.write_text("raise ImportError('broken rollback plugin')\n")
        receipt = json.loads(receipt_path.read_text())
        receipt["files"][entry] = runtime_bundle.sha256(module)
        receipt_path.write_text(json.dumps(receipt))
        assert read_managed_plugin(ctx.previous, plugin_id) is not None
    old_store, current_store = _inventory(plugin_store(ctx.previous)), _inventory(plugin_store(ctx.target))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()
    ctx.events.clear()
    ctx.requests.clear()

    result = rollback.run(restart_services=restart_services)

    assert not result["ok"], result
    assert result["status"] == ("managed_plugin_invalid" if failure == "receipt" else "rollback_failed")
    assert not result["changed"] and not result["symlink_switched"]
    assert ctx.current.resolve() == ctx.target
    assert _inventory(plugin_store(ctx.previous)) == old_store
    assert _inventory(plugin_store(ctx.target)) == current_store
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart", "health"))
    assert bool(rollback.commands) is (failure == "import")
    assert ctx.requests == []
    status = upgrade.load_upgrade_status(runtime_root=ctx.runtime)
    assert status["ok"] is False and status["symlink_switched"] is False


@pytest.mark.parametrize("plugin_id", list(external_plugin_ids()))
def test_managed_rollback_preview_rejects_bad_target_receipt_without_loading(managed_rollback, plugin_id):
    rollback, ctx = managed_rollback, managed_rollback.ctx
    ctx.install(plugin_id)
    assert ctx.run()["ok"]
    (plugin_store(ctx.previous) / plugin_id / "receipt.json").write_text("{invalid")
    ctx.events.clear()
    ctx.requests.clear()
    status_before = upgrade.upgrade_status_path(ctx.runtime).read_bytes()

    result = rollback.run(confirm=False)

    assert not result["ok"] and result["status"] == "managed_plugin_invalid", result
    assert ctx.current.resolve() == ctx.target
    assert ctx.events == [] and rollback.commands == [] and ctx.requests == []
    assert upgrade.upgrade_status_path(ctx.runtime).read_bytes() == status_before


@pytest.mark.parametrize("plugin_id", ["pm"])
def test_managed_rollback_to_release_before_shared_import_validator(managed_rollback, plugin_id):
    rollback, ctx = managed_rollback, managed_rollback.ctx
    ctx.install(plugin_id)
    assert ctx.run()["ok"]
    owner = ctx.previous / "src/application/plugin_runtime.py"
    # This target predates provider packages and the shared validator.
    shutil.rmtree(plugin_store(ctx.previous) / "market-opend")
    owner.write_text(subprocess.check_output(["git", "show", "86f0582:src/application/plugin_runtime.py"], cwd=ROOT, text=True) + "\ndel validate_plugin_import\n")
    # Keep the historical loader coherent with its historical runtime API.
    pm_owner = ctx.previous / "src/application/portfolio_management.py"
    pm_owner.write_text(subprocess.check_output(
        ["git", "show", "86f0582:src/application/portfolio_management.py"], cwd=ROOT, text=True))
    if ctx.bundled:
        path = ctx.previous / runtime_bundle.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["files"]["src/application/plugin_runtime.py"] = runtime_bundle.sha256(owner)
        manifest["files"]["src/application/portfolio_management.py"] = runtime_bundle.sha256(pm_owner)
        path.write_text(json.dumps(manifest))
    ctx.events.clear()
    ctx.requests.clear()

    result = rollback.run()

    assert result["ok"], result
    assert ctx.current.resolve() == ctx.previous
    assert ctx.requests == []
    assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")


@pytest.mark.parametrize("selected", [(), ("pm",), ("feishu",), ("wechat",),
                                     ("feishu", "wechat"), external_plugin_ids()])
@pytest.mark.parametrize("restart_services", [False, True])
def test_managed_rollback_validates_only_target_selection_without_migrating(managed_rollback, selected, restart_services):
    rollback, ctx = managed_rollback, managed_rollback.ctx
    selected = tuple(key for key in external_plugin_ids() if key in {*selected, "market-opend"})
    for plugin_id in selected:
        ctx.install(plugin_id)
    assert ctx.run()["ok"]
    # Make current's selection different; rollback must keep the old target's choice.
    for plugin_id in external_plugin_ids():
        if plugin_id == "market-opend":
            continue
        if plugin_id in selected:
            distribution.uninstall_plugin(plugin_id, repo_root=ctx.target, confirm=True)
        else:
            ctx.install(plugin_id, ctx.target)
    old_store, current_store = _inventory(plugin_store(ctx.previous)), _inventory(plugin_store(ctx.target))
    config_before, profile_before = ctx.config.read_bytes(), ctx.profile.read_bytes()
    ctx.events.clear()
    ctx.requests.clear()

    result = rollback.run(restart_services=restart_services)

    assert result["ok"] and result["status"] == "rolled_back", result
    assert ctx.current.resolve() == ctx.previous
    assert _inventory(plugin_store(ctx.previous)) == old_store
    assert _inventory(plugin_store(ctx.target)) == current_store
    assert ctx.config.read_bytes() == config_before and ctx.profile.read_bytes() == profile_before
    assert ctx.requests == []
    assert len(rollback.commands) == bool(selected)
    if selected:
        assert json.loads(rollback.commands[0][-1]) == list(selected)
        assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")
    if not restart_services:
        assert "restart" not in ctx.events and "health" not in ctx.events


@pytest.mark.parametrize("brokers", [("futu",), ("longbridge",), ("futu", "longbridge")])
def test_new_controller_cli_migrates_unmodified_four_package_release(
    managed_transition, monkeypatch, capsys, brokers,
):
    from src.interfaces.cli import main as cli
    ctx = managed_transition
    ctx.install("pm")
    shutil.rmtree(plugin_store(ctx.previous) / "market-opend")
    # Restore the actual 86f0582 baseline files; unlink modules added after 86f0582
    # so source and bundle inventories accurately represent the unmodified four-package release.
    restored_modules: set[str] = set()
    post_baseline_modules: set[str] = set()
    for path in list((ctx.previous / "src").rglob("*.py")):
        relative = path.relative_to(ctx.previous).as_posix()
        old = subprocess.run(["git", "show", "86f0582:" + relative], cwd=ROOT, capture_output=True)
        if old.returncode == 0:
            path.write_bytes(old.stdout)
            restored_modules.add(relative)
        else:
            exists_in_base = subprocess.run(
                ["git", "cat-file", "-e", "86f0582:" + relative],
                cwd=ROOT,
                capture_output=True,
            )
            assert exists_in_base.returncode != 0, relative
            path.unlink()
            post_baseline_modules.add(relative)
    assert "src/application/agent_tool_contracts.py" in restored_modules
    assert "src/infrastructure/fetch_control.py" in post_baseline_modules
    for key in upgrade.PROVIDER_PLUGINS:
        shutil.rmtree(ctx.previous / "plugins" / key, ignore_errors=True)
    ctx.config.write_text(json.dumps({"accounts": list(brokers), "account_settings": {
        key: ({"type": key, "longbridge": {"account_id": "fixture-lb", "credentials_env_prefix": "TEST_LB"}}
              if key == "longbridge" else {"type": key}) for key in brokers
    }}))
    if ctx.bundled:
        path = ctx.previous / runtime_bundle.MANIFEST
        manifest = json.loads(path.read_text())
        for added_module in post_baseline_modules:
            manifest["files"].pop(added_module, None)
        manifest["files"] = {name: runtime_bundle.sha256(ctx.previous / name) for name in manifest["files"]}
        path.write_text(json.dumps(manifest))
    assert not upgrade._provider_catalog_supported(ctx.previous)
    ctx.requests.clear()
    before = _inventory(ctx.previous), _inventory(plugin_store(ctx.previous)), ctx.config.read_bytes(), ctx.profile.read_bytes()
    def controlled_upgrade(**kwargs):
        return upgrade.service_upgrade(**kwargs, run_cmd=ctx.runner)
    monkeypatch.setattr(cli, "service_upgrade", controlled_upgrade)
    args = ["update", "apply", "--repo-root", str(ctx.current), "--runtime-root", str(ctx.runtime),
            "--releases-root", str(ctx.target.parent), "--cache-root", str(ctx.current.parent / "cache"),
            "--target-version", "1.0.1"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["data"]["status"] == "dry_run"
    assert ctx.current.resolve() == ctx.previous
    assert ctx.requests == []
    assert cli.main([*args, "--confirm"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    expected = {"pm", "market-opend", *("broker-" + key for key in brokers)}
    assert set(upgrade._managed_plugin_selection(ctx.target)) == expected
    assert (_inventory(ctx.previous), _inventory(plugin_store(ctx.previous)), ctx.config.read_bytes(), ctx.profile.read_bytes()) == before
    assert ctx.events.index("managed_validate") < ctx.events.index("configs") < ctx.events.index("switch")


def test_provider_aware_account_config_and_sdk_do_not_resurrect_absent_brokers(managed_transition):
    ctx = managed_transition
    ctx.config.write_text(json.dumps({"accounts": ["f", "l"], "account_settings": {
        "f": {"type": "futu"}, "l": {"type": "longbridge"},
    }}))
    # The real temporary target interpreter contains SDK APIs; only market is selected.
    result = ctx.run()
    assert result["ok"], result
    assert upgrade._managed_plugin_selection(ctx.target) == ["market-opend"]
    assert not any("om_broker_" in url for url in ctx.requests)
    assert not any("./plugins/broker-" in " ".join(cmd) for cmd in ctx.offline.commands)


def test_managed_longbridge_missing_target_sdk_blocks_before_config_and_switch(managed_transition, tmp_path):
    ctx = managed_transition
    ctx.install("broker-longbridge")
    ctx.install("broker-longbridge", ctx.target)
    environment = tmp_path / "without-longbridge"
    venv.EnvBuilder(with_pip=False).create(environment)
    site = next((environment / "lib").glob("python*/site-packages"))
    provider_test_dependencies(site)
    shutil.rmtree(site / "longbridge")
    shutil.rmtree(site / "longbridge-5.3.0.dist-info")
    ctx.target_interpreter["python"] = environment / "bin/python"
    if ctx.bundled:
        _python_proxy(upgrade._release_python(ctx.target), ctx.target_interpreter["python"])
        path = ctx.target / runtime_bundle.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["files"][runtime_bundle.PYTHON] = runtime_bundle.sha256(upgrade._release_python(ctx.target))
        path.write_text(json.dumps(manifest))
    before = _inventory(plugin_store(ctx.previous)), ctx.config.read_bytes(), ctx.profile.read_bytes()
    result = ctx.run()
    assert not result["ok"] and not result["symlink_switched"], result
    assert ctx.current.resolve() == ctx.previous
    assert "requirements/longbridge.txt" in json.dumps(result)
    assert (_inventory(plugin_store(ctx.previous)), ctx.config.read_bytes(), ctx.profile.read_bytes()) == before
    assert all(event not in ctx.events for event in ("configs", "switch", "services", "restart"))


def test_static_catalog_boundary_rejects_partial_registry_without_executing_it(tmp_path):
    owner = tmp_path / "src/application/plugin_runtime.py"
    owner.parent.mkdir(parents=True)
    owner.write_text("PLUGINS = " + repr(PLUGINS) + "\nraise AssertionError('must never import old code')\n")
    assert upgrade._provider_catalog_supported(tmp_path)
    owner.write_text("PLUGINS = " + repr({key: item for key, item in PLUGINS.items() if key != "broker-futu"}))
    with pytest.raises(RuntimeError, match="provider package support"):
        upgrade._provider_catalog_supported(tmp_path)
    owner.write_text("PLUGINS = {}")
    with pytest.raises(RuntimeError, match="provider package support"):
        upgrade._provider_catalog_supported(tmp_path)


def test_provider_selection_binds_cache_hash_to_selected_source_bytes(tmp_path):
    selected = ("market-opend", "broker-futu")
    for key in upgrade.PROVIDER_PLUGINS:
        package = tmp_path / "plugins" / key
        (package / "src").mkdir(parents=True)
        (package / "pyproject.toml").write_text('[project]\nversion="0.1.0"\n')
        (package / "src/entry.py").write_text("VALUE=1\n")
    def digest(keys):
        return upgrade._dependency_hash(tmp_path, include_server=False, provider_plugins=keys)
    original = digest(selected)
    assert digest(("market-opend",)) != original
    (tmp_path / "plugins/broker-longbridge/src/entry.py").write_text("VALUE=2\n")
    assert digest(selected) == original
    (tmp_path / "plugins/broker-futu/src/entry.py").write_text("VALUE=2\n")
    assert digest(selected) == original
    metadata = tmp_path / "plugins/broker-futu/pyproject.toml"
    metadata.write_text(metadata.read_text() + 'dependencies=["futu-api>=9"]\n')
    assert digest(selected) != original


@pytest.mark.parametrize("mode", ["pip", "uv", "uv-fallback"])
@pytest.mark.parametrize("broker", [None, "broker-futu", "broker-longbridge"])
def test_source_upgrade_preserves_previous_interpreter_pip_provider_selection(
    managed_transition, monkeypatch, tmp_path, mode, broker,
):
    ctx = managed_transition
    if ctx.bundled:
        pytest.skip("source pip selection is intentionally rejected by immutable bundles")
    environments = []
    for name in ("previous-python", "target-python"):
        env = tmp_path / name
        venv.EnvBuilder(with_pip=False).create(env)
        site = next((env / "lib").glob("python*/site-packages"))
        provider_test_dependencies(site)
        environments.append((env / "bin/python", site))
    old_python, old_site = environments[0]
    new_python, new_site = environments[1]
    _python_proxy(upgrade._release_python(ctx.previous), old_python)
    ctx.target_interpreter["python"] = new_python
    shutil.rmtree(plugin_store(ctx.previous) / "market-opend")
    selected = ["market-opend", *([broker] if broker else [])]
    def install_source(key, site):
        item = PLUGINS[key]
        shutil.copytree(ROOT / "plugins" / item["source"] / "src" / item["module"], site / item["module"], dirs_exist_ok=True)
        info = site / (item["distribution"].replace("-", "_") + "-0.1.0.dist-info")
        info.mkdir(exist_ok=True)
        (info / "METADATA").write_text(f"Name: {item['distribution']}\nVersion: 0.1.0\n")
    for key in selected:
        install_source(key, old_site)
    monkeypatch.setenv("OM_UPGRADE_INSTALLER", "auto" if mode == "uv-fallback" else mode)
    ctx.offline.uv_fails = mode == "uv-fallback"
    def runner(command, **kwargs):
        if "-c" in command and "plugin_installed" in command[command.index("-c") + 1] and "position-advice" in command[command.index("-c") + 1]:
            return _offline_import(command, **kwargs)
        if "-c" in command and "for key,name in" in command[command.index("-c") + 1]:
            return _offline_import(command, **kwargs)
        result = ctx.runner(command, **kwargs)
        if result.returncode == 0 and "install" in command:
            for key in selected:
                source = "./plugins/" + PLUGINS[key]["source"]
                if source in command or ctx.offline.source_wheels.get(command[-1]) == source:
                    install_source(key, new_site)
        return result
    result = upgrade.service_upgrade(repo_root=ctx.current, runtime_root=ctx.runtime, releases_root=ctx.target.parent,
                                     cache_root=ctx.current.parent / "cache", target_version="1.0.1",
                                     confirm=True, run_cmd=runner)
    assert result["ok"], result
    assert ctx.current.resolve() == ctx.target
    assert upgrade._managed_plugin_selection(ctx.target) == []
    assert result["runtime_prepare"]["dependency_context"]["provider_plugins"] == sorted(selected)
    assert result["runtime_prepare"]["fallback"] is (mode == "uv-fallback")
    for key in upgrade.PROVIDER_PLUGINS:
        assert (new_site / PLUGINS[key]["module"]).exists() is (key in selected)
    assert ctx.requests == []


@pytest.mark.parametrize("case", ["healthy-market", "healthy-futu", "healthy-brokers", "missing-sdk", "incompatible-sdk",
                                 "broken-market-export", "broken-futu-export", "broken-longbridge-export", "missing-market", "legacy-four"])
def test_pip_provider_rollback_qualifies_actual_target_before_switch(transition, monkeypatch, tmp_path, case):
    previous, active, current, events = transition
    for root in (previous, active):
        _release_code(root)
    current.unlink()
    current.symlink_to(active, target_is_directory=True)
    environment = tmp_path / "rollback-target-python"
    venv.EnvBuilder(with_pip=True).create(environment)
    python = environment / "bin/python"
    site = next((environment / "lib").glob("python*/site-packages"))
    provider_test_dependencies(site)
    _python_proxy(upgrade._release_python(previous), python)
    selected = ["market-opend"]
    if case == "healthy-futu":
        selected.append("broker-futu")
    elif case != "healthy-market":
        selected.extend(("broker-futu", "broker-longbridge"))
    if case in ("missing-market", "legacy-four"):
        selected.remove("market-opend")
    assets = tmp_path / "pip-wheels"
    assets.mkdir()
    for key in selected:
        item = PLUGINS[key]
        source = ROOT / "plugins" / item["source"] / "src"
        files = wheel_files(item["distribution"], item["module"], "0.1.0")
        files.update({path.relative_to(source).as_posix(): path.read_bytes()
                      for path in (source / item["module"]).rglob("*.py")})
        wheel = assets / (item["distribution"].replace("-", "_") + "-0.1.0-py3-none-any.whl")
        write_wheel(wheel, files)
        subprocess.run([str(python), "-I", "-m", "pip", "--isolated", "install", "--no-index", "--no-deps",
                        "--no-compile", str(wheel)], check=True, capture_output=True, text=True)
    if case in ("missing-sdk", "legacy-four"):
        shutil.rmtree(site / "longbridge")
        shutil.rmtree(site / "longbridge-5.3.0.dist-info")
    elif case == "incompatible-sdk":
        (site / "longbridge-5.3.0.dist-info/METADATA").write_text("Name: longbridge\nVersion: 0.0.0\n")
    elif case.startswith("broken-"):
        key = {"broken-market-export": "market-opend", "broken-futu-export": "broker-futu",
               "broken-longbridge-export": "broker-longbridge"}[case]
        (site / PLUGINS[key]["module"] / "__init__.py").write_text("# installed package lacks its capability exports\n")
    if case == "legacy-four":
        (previous / "src/application/plugin_runtime.py").write_text(subprocess.check_output(
            ["git", "show", "86f0582:src/application/plugin_runtime.py"], cwd=ROOT, text=True))
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    config = runtime / "config.us.json"
    config.write_text(json.dumps({"accounts": ["different-current-account"], "account_settings": {
        "different-current-account": {"type": "longbridge"}}}))
    # A rollback validates target ownership, never borrows the current release's selections/config.
    monkeypatch.setattr(distribution, "install_plugin", lambda *a, **kw: pytest.fail("rollback installed a package"))
    monkeypatch.setattr(runtime_bundle, "build_opener", lambda *handlers: SimpleNamespace(open=lambda *a, **kw: pytest.fail("rollback downloaded an asset")))
    monkeypatch.setattr(upgrade, "_provider_upgrade_selection", lambda **kw: pytest.fail("rollback migrated selections"))
    before = _inventory(previous), _inventory(active), config.read_bytes(), _inventory(environment)
    commands = []
    def run(command, **kwargs):
        assert command[0] == str(upgrade._release_python(previous)), "controller/current interpreter used"
        assert command[1:3] == ["-I", "-c"], "rollback must only qualify, never install"
        commands.append(command)
        events.append("provider_validate")
        return _offline_import(command, **kwargs)
    result = upgrade.service_rollback(repo_root=current, runtime_root=runtime, releases_root=previous.parent,
                                      to_version="1.0.0", confirm=True, restart_services=False, run_cmd=run)
    healthy = case.startswith("healthy-") or case == "legacy-four"
    assert result["ok"] is healthy, result
    assert current.resolve() == (previous if healthy else active)
    assert (_inventory(previous), _inventory(active), config.read_bytes(), _inventory(environment)) == before
    if case == "legacy-four":
        assert commands == []
    else:
        assert commands, "pip-owned target providers were never validated"
    if healthy:
        assert result["status"] == "rolled_back"
        if case != "legacy-four":
            assert events.index("provider_validate") < events.index("configs")
    else:
        assert not result["changed"] and not result["symlink_switched"]
        assert "configs" not in events
        if "sdk" in case:
            assert "requirements/longbridge.txt" in json.dumps(result)
