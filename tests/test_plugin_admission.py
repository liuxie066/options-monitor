"""Fresh-process admission through the host's real built-in capability entries."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.application.plugin_runtime import PLUGINS, builtin_plugin_ids, external_plugin_ids


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("plugin_id", builtin_plugin_ids())
def test_builtin_plugin_stays_lazy_until_loaded(plugin_id):
    module = PLUGINS[plugin_id]["module"]
    code = f'''
import sys
from src.application import plugin_runtime
assert plugin_runtime.plugin_installed({plugin_id!r}) is True
assert {module!r} not in sys.modules
loaded = plugin_runtime.require_plugin({plugin_id!r})
assert loaded.__name__ == {module!r}
assert {module!r} in sys.modules
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                            capture_output=True, timeout=60,
                            env={**os.environ, "OM_SECRET_BACKEND": "env"})
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("plugin_id,entry,error", [
    ("feishu", 'from src.application.channels.plugins import load_channel_plugin\nload = lambda: load_channel_plugin("feishu")', "AgentToolError"),
    ("wechat", 'from src.application.channels.plugins import load_channel_plugin\nload = lambda: load_channel_plugin("wechat_clawbot")', "AgentToolError"),
    ("pm", 'from src.application.portfolio_management import load_portfolio_management_client_class as load', "PortfolioManagementUnavailableError"),
])
def test_public_loaders_reject_unavailable_builtin_before_import(plugin_id, entry, error):
    module = PLUGINS[plugin_id]["module"]
    code = f'''
import sys
from src.application import plugin_runtime
plugin_runtime.plugin_installed = lambda key: False if key == {plugin_id!r} else True
{entry}
try:
    load()
except Exception as exc:
    assert type(exc).__name__ == {error!r}, repr(exc)
else:
    raise AssertionError("public loader accepted unavailable built-in")
assert {module!r} not in sys.modules
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                            capture_output=True, timeout=60,
                            env={**os.environ, "OM_SECRET_BACKEND": "env"})
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("channel,plugin_id", [("feishu", "feishu"), ("wechat_clawbot", "wechat")])
def test_qualified_channel_dependency_failure_is_not_package_absence(channel, plugin_id):
    module = PLUGINS[plugin_id]["module"]
    code = f'''
import importlib
from src.application.channels.plugins import channel_plugin_installed, load_channel_plugin
assert channel_plugin_installed({channel!r}) is True
real_import = importlib.import_module
def broken_import(name, *args, **kwargs):
    if name == {module!r}:
        raise ImportError("fixture dependency broken")
    return real_import(name, *args, **kwargs)
importlib.import_module = broken_import
try:
    load_channel_plugin({channel!r})
except ImportError as exc:
    assert str(exc) == "fixture dependency broken"
else:
    raise AssertionError("broken dependency accepted")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                            capture_output=True, timeout=60,
                            env={**os.environ, "OM_SECRET_BACKEND": "env"})
    assert result.returncode == 0, result.stdout + result.stderr


def test_builtin_position_advice_ignores_residual_external_package_and_stays_lazy(tmp_path):
    rogue = tmp_path / "om_position_advice_plugin"
    rogue.mkdir()
    (rogue / "__init__.py").write_text("raise AssertionError('stale residual external package hijacked built-in!')\n")
    code = f'''
import sys
from pathlib import Path
sys.path.insert(0, {str(tmp_path)!r})
import src
from src.application.plugin_runtime import plugin_installed, require_plugin
from src.application.position_advice_plugin import position_advice_plugin_status, require_position_advice_plugin
assert plugin_installed("position-advice") is True
assert position_advice_plugin_status({{"close_advice": {{"enabled": False}}}}) == "disabled"
assert position_advice_plugin_status({{"close_advice": {{"enabled": True}}}}) == "available"
assert "domain.domain.position_advice" not in sys.modules
assert "om_position_advice_plugin" not in sys.modules
mod = require_position_advice_plugin()
assert mod is require_plugin("position-advice")
assert Path(mod.__file__).resolve().is_relative_to((Path({str(ROOT)!r}) / "domain/domain/position_advice").resolve())
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                            capture_output=True, timeout=60,
                            env={**os.environ, "OM_SECRET_BACKEND": "env"})
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("plugin_id,entry", [
    ("pm", "from src.application.portfolio_management import load_portfolio_management_client_class as load"),
    ("feishu", 'from src.application.channels.plugins import load_channel_plugin\nload = lambda: load_channel_plugin("feishu")'),
    ("wechat", 'from src.application.channels.plugins import load_channel_plugin\nload = lambda: load_channel_plugin("wechat")'),
])
def test_cached_package_cannot_bypass_host_admission(plugin_id, entry):
    module = PLUGINS[plugin_id]["module"]
    code = f'''
import sys
from types import ModuleType
from src.application import plugin_runtime
plugin_runtime.plugin_installed = lambda key: False if key == {plugin_id!r} else True
cached = ModuleType({module!r})
cached.PortfolioManagementClient = lambda: "cached PM"
cached.evaluate_close_advice = lambda *args: "cached advice"
cached.format_close_advice_reason = lambda *args: "cached reason"
sys.modules[{module!r}] = cached
{entry}
try:
    load()
except Exception as exc:
    assert type(exc).__name__ in {{"PortfolioManagementUnavailableError", "PositionAdviceUnavailableError", "AgentToolError"}}
else:
    raise AssertionError("cached unavailable plugin accepted")
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                            capture_output=True, timeout=60,
                            env={**os.environ, "OM_SECRET_BACKEND": "env"})
    assert result.returncode == 0, result.stdout + result.stderr


def test_all_seven_builtin_modules_resolve_without_importing_under_dash_S():
    assert external_plugin_ids() == ()
    code = '''
import importlib.util, sys
from src.application.plugin_runtime import PLUGINS
for key, item in PLUGINS.items():
    assert item["delivery"] == "builtin", key
    assert importlib.util.find_spec(item["module"]) is not None, item
    assert item["module"] not in sys.modules, item
'''
    result = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT,
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_list_and_runtime_share_builtin_version_expectation(tmp_path, monkeypatch):
    from src.application import plugin_runtime

    for name in list(sys.modules):
        if name == "src.application.plugins.pm" or name.startswith("src.application.plugins.pm."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    (tmp_path / "VERSION").write_text("9.9.9\n")
    pm_dir = tmp_path / "src/application/plugins/pm"
    pm_dir.mkdir(parents=True)
    (pm_dir / "__init__.py").write_text("", encoding="utf-8")
    (pm_dir / "client.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(plugin_runtime, "code_root", lambda: tmp_path)
    row = next(row for row in plugin_runtime.list_plugins(repo_root=tmp_path)["plugins"] if row["id"] == "pm")
    assert row["compatible"] is True and row["status"] == "builtin" and row["version"] == "9.9.9"
    assert plugin_runtime.plugin_installed("pm") is True
