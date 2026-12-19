"""Old discovery settings cannot reopen execution or extend read authority."""
import json
from importlib.util import find_spec

import pytest

from src.application.agent_tool_registry import AGENT_TOOL_REGISTRY
from src.application.bot import runtime, tools
from src.application.bot.contracts import ExecutionContract
from src.application.bot.host import run_contract
from src.application.bot.host_store import BotHostStore
from src.application.bot.scene import build_scene_manifest
from tests.test_bot_cross_market_read import _scope


def contract():
    return ExecutionContract("discovery-test", "discovery-test", "om_chat", "eval",
                             {"user_message": "解释策略"}, {"read_only": True}, {})


def forbidden(*args, **kwargs):
    pytest.fail("unexpected model, discovery, business execution or reply")


@pytest.mark.parametrize("mode", [None, "index", "full", "", "bad"])
def test_old_settings_cannot_reactivate_tools_or_commit_a_reply(tmp_path, monkeypatch, mode):
    store = BotHostStore(tmp_path / "host.sqlite3")
    monkeypatch.setattr(tools, "call_read_tool", forbidden)
    monkeypatch.setattr(runtime, "request_model", forbidden)
    result = run_contract(
        contract(), process_environ={} if mode is None else {"OM_BOT_TOOL_DISCOVERY": mode},
        host_store=store, session_key="test", model_request=forbidden, reply_builder=forbidden,
        fixture_observations_loader=forbidden,
    )
    assert not result.ok and result.error["code"] == "LEGACY_MODEL_PATH_DISABLED"
    assert not result.events and store.chat_messages("test") == []


def test_retired_loop_and_discovery_are_absent():
    assert not hasattr(runtime, "run_agent")
    assert not hasattr(runtime, "compact_messages")
    for module in ("tool_discovery", "control_handoff", "eval_fixtures"):
        assert find_spec("src.application.bot." + module) is None
    assert {"find_tools", "get_tool_schema"}.isdisjoint(AGENT_TOOL_REGISTRY)
    manifest = build_scene_manifest(contract(), "test")
    assert len(manifest.allowed_tools) == 29
    assert "position_advice_read" not in manifest.allowed_tools


@pytest.mark.parametrize("name", ["manage_symbols", "preview_notification", "unknown", "runtime_runs",
                                  "find_tools", "get_tool_schema", "request_control_preview", "bot_memory"])
def test_schema_cannot_expand_host_allowlist_or_execute_writes(monkeypatch, name):
    monkeypatch.setattr(tools, "execute_tool", forbidden)
    result = tools.call_read_tool(name, {}, allowed_tools=("project_files",))
    assert not result["ok"] and result["error"]["code"] == "POLICY_ERROR"


@pytest.mark.parametrize("name", ["project_files", "receipt_read", "daily_decision_brief_read"])
def test_read_schema_is_detached(name):
    first, = tools.tool_descriptions((name,))
    second, = tools.tool_descriptions((name,))
    assert first == second and first["input_schema"]["properties"]
    first["input_schema"].clear()
    assert second["input_schema"]["properties"]


def test_cached_read_scope_cannot_survive_grant_change(monkeypatch, tmp_path):
    _, fixed = _scope(tmp_path, monkeypatch, ["us"])
    monkeypatch.setattr(tools, "execute_tool", forbidden)
    payload, error = tools.build_tool_payload("runtime_status", {}, fixed_input=fixed)
    assert payload is not None and not error
    (tmp_path / "config.bot.json").write_text(json.dumps({"bot": {"enabled": True, "read_markets": ["us", "hk"]}}))
    payload, error = tools.build_tool_payload("runtime_status", {}, fixed_input=fixed)
    assert payload is None and "authorization changed" in error
