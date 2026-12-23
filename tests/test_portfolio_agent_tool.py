from __future__ import annotations


import pytest

from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tool_registry import get_tool_definition, pure_read_toolsets
from src.application.agent_tools import portfolio


def _tool(name: str):
    """Look up a registered tool definition, failing the test when it is absent."""
    definition = get_tool_definition(name)
    assert definition is not None
    return definition


def test_assignment_scenario_tool_has_optional_scenario_contract(monkeypatch) -> None:
    expected = {
        "schema_version": "portfolio.assignment_scenario.v1",
        "status": "complete",
        "scope": {"accounts": ["lx"], "include_long_options": False},
        "assignments": [],
        "warnings": [],
    }
    monkeypatch.setattr(
        portfolio,
        "query_portfolio_assignment_scenario",
        lambda accounts, *, scenario: {**expected, "scope": {**expected["scope"], "accounts": list(accounts)}},
    )
    definition = _tool("portfolio_assignment_scenario")

    assert definition.is_pure_read() is True
    assert definition.safe_default_input == {}
    assert definition.input_json_schema()["required"] == ["accounts"]
    assert definition.bot_input_fields == ("accounts", "scenario")
    assert definition.output_contract["source_label"] == (
        "Futu account + OM SQLite position_lots; PM non-Futu Holdings optional"
    )

    data, warnings, meta = definition.call({"accounts": ["lx"]})

    assert data == expected
    assert warnings == []
    assert meta == {}

    with pytest.raises(AgentToolError, match="accepts only accounts"):
        definition.call({"accounts": ["lx"], "price": 123})


@pytest.mark.parametrize("scenario", ["short_put", "short_call", "all_short"])
def test_assignment_tool_forwards_assumption(monkeypatch, scenario, example_config_path):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    calls = []
    monkeypatch.setattr(portfolio, "query_portfolio_assignment_scenario", lambda accounts, **kwargs: (
        calls.append((accounts, kwargs)) or {"warnings": []}
    ))
    _tool("portfolio_assignment_scenario").call({"accounts": ["lx"], "scenario": scenario})
    assert calls == [(["lx"], {"scenario": scenario})]


def test_assignment_tool_rejects_unknown_assumption(monkeypatch):
    monkeypatch.setattr(portfolio, "query_portfolio_assignment_scenario", lambda *args, **kwargs: pytest.fail("unexpected read"))
    with pytest.raises(AgentToolError):
        _tool("portfolio_assignment_scenario").call({"accounts": ["lx"], "scenario": "put"})


@pytest.mark.parametrize("tool", ["query_cash_headroom", "get_portfolio_context"])
@pytest.mark.parametrize("selector", [{}, {"account": ""}, {"account": " "}, {"account": "sample other"}])
def test_broker_account_tools_reject_missing_or_blank_scope_before_handler(monkeypatch, tool, selector):
    from src.application.agent_tools import materialization
    from src.application.tool_execution import execute_tool
    monkeypatch.setattr(materialization, "load_runtime_config", lambda **_k: pytest.fail("no runtime read"))
    result = execute_tool(tool, {"config_key": "us", **selector})
    assert result["ok"] is False
    assert result["error"]["code"] == "INPUT_ERROR"


def test_portfolio_toolset_keeps_only_native_analyses():
    assert pure_read_toolsets()["portfolio"] == ("portfolio_assignment_scenario", "portfolio_greeks_stress")
    for name in pure_read_toolsets()["portfolio"]:
        tool = _tool(name)
        assert tool.is_pure_read()
        assert tool.side_effects == ()


@pytest.mark.parametrize("name", ["portfolio_query", "portfolio_pnl_bridge", "portfolio_cash_bridge"])
def test_retired_portfolio_tools_are_absent_and_rejected_at_gateways(name, capsys):
    from src.application.tool_execution import execute_tool
    from src.application.bot.control.policy import enforce_tool_allowed
    from src.interfaces.agent.cli import main as agent_main
    from src.interfaces.cli.main import main as cli_main
    from src.application.tool_execution import build_tool_manifest as build_spec
    with pytest.raises(AgentToolError, match="unknown inbound tool"):
        enforce_tool_allowed(name)
    assert get_tool_definition(name) is None
    assert name not in {tool["name"] for tool in build_spec()["tools"]}
    result = execute_tool(name, {})
    assert result["ok"] is False
    assert result["error"]["code"] == "INPUT_ERROR"
    assert "unknown tool" in result["error"]["message"]
    assert agent_main(["run", "--tool", name, "--input-json", "{}"]) != 0
    assert name in capsys.readouterr().out
    assert cli_main(["tools", "run", "--tool", name, "--input-json", "{}"]) != 0
    assert name in capsys.readouterr().out
