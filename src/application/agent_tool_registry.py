from __future__ import annotations

from importlib import import_module
from threading import RLock
from types import ModuleType
from typing import Any

from src.application.agent_tools.base import AgentTool
from src.application.agent_tools.permissions import write_tools_enabled_from_env as _write_tools_enabled_from_env

AgentToolEntry = AgentTool
AGENT_TOOL_MODULES: tuple[ModuleType, ...]
AGENT_TOOL_DEFINITIONS: tuple[AgentTool, ...]
AGENT_TOOL_REGISTRY: dict[str, AgentTool]

_TOOL_NAMES_BY_MODULE = {
    "diagnostics": ("healthcheck", "runtime_status", "scheduled_tasks_read", "operation_timeline"),
    "daily_brief": ("daily_decision_brief_read",),
    "decision_history": ("decision_history_read",),
    "runtime": ("version_check", "version_update", "runtime_runs", "runtime_logs"),
    "config": ("config_validate", "scheduler_status", "symbol_resolve", "symbol_config_read", "manage_symbols"),
    "materialization": ("scan_opportunities", "query_cash_headroom", "get_portfolio_context"),
    "candidate": ("option_candidates", "candidate_rank_explain", "candidate_filter_explain"),
    "positions": ("trade_attribution_read", "option_performance_report", "option_positions_read", "wheel_end", "wheel_call_intent", "wheel_call_linkage", "wheel_intent", "wheel_linkage", "wheel_branch_decision", "wheel_activation"),
    "portfolio": ("portfolio_query", "portfolio_pnl_bridge", "portfolio_cash_bridge", "portfolio_assignment_scenario", "portfolio_greeks_stress"),
    "quality": ("quality_status",),
    "project": ("project_context", "project_files"),
    "close_advice": ("close_advice_read", "position_advice_read", "position_advice_evaluate", "short_put_roll_candidates", "covered_call_roll_candidates"),
    "notifications": ("preview_notification",),
    "notification_perception": ("notification_perception_read",),
    "receipts": ("receipt_read",),
    "withdrawals": ("withdrawal_correct",),
}
_TOOL_MODULE_BY_NAME = {name: module for module, names in _TOOL_NAMES_BY_MODULE.items() for name in names}
_REGISTRY_LOCK = RLock()


def _load_module(module: str) -> ModuleType:
    return import_module(f"src.application.agent_tools.{module}")


def _registry_attribute(name: str):
    with _REGISTRY_LOCK:
        if name in globals():
            return globals()[name]
        if name == "AGENT_TOOL_MODULES":
            value = tuple(_load_module(module) for module in _TOOL_NAMES_BY_MODULE)
        elif name == "AGENT_TOOL_DEFINITIONS":
            value = _collect_tool_definitions()
        elif name == "AGENT_TOOL_REGISTRY":
            value = _registry_by_name()
        elif name in _TOOL_NAMES_BY_MODULE:
            value = _load_module(name)
        else:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        globals()[name] = value
        return value


__getattr__ = _registry_attribute


def _module_tools(module: ModuleType) -> tuple[AgentTool, ...]:
    tools = getattr(module, "TOOLS", ())
    return tuple(tools)


def _collect_tool_definitions() -> tuple[AgentTool, ...]:
    return tuple(
        definition
        for module in _registry_attribute("AGENT_TOOL_MODULES")
        for definition in _module_tools(module)
    )


def _registry_by_name() -> dict[str, AgentTool]:
    registry: dict[str, AgentTool] = {}
    for definition in _registry_attribute("AGENT_TOOL_DEFINITIONS"):
        if not definition.enabled:
            continue
        if definition.name in registry:
            raise RuntimeError(f"duplicate agent tool definition: {definition.name}")
        registry[definition.name] = definition
    return registry


RECOMMENDED_FLOW: tuple[str, ...] = (
    "healthcheck",
    "scan_opportunities",
    "close_advice_read",
)


def tool_names() -> tuple[str, ...]:
    return tuple(
        definition.name
        for definition in _registry_attribute("AGENT_TOOL_DEFINITIONS")
        if definition.enabled
    )


def get_tool_definition(name: str) -> AgentTool | None:
    name = str(name or "").strip()
    registry = globals().get("AGENT_TOOL_REGISTRY")
    if registry is not None:
        return registry.get(name)
    module = _TOOL_MODULE_BY_NAME.get(name)
    if module is None:
        return None
    return next((tool for tool in _module_tools(_load_module(module)) if tool.enabled and tool.name == name), None)


def pure_read_tool_names() -> frozenset[str]:
    return frozenset(
        definition.name
        for definition in _registry_attribute("AGENT_TOOL_DEFINITIONS")
        if definition.enabled and definition.is_pure_read()
    )


def pure_read_toolsets() -> dict[str, tuple[str, ...]]:
    return {
        module.__name__.rsplit(".", 1)[-1]: tuple(
            definition.name
            for definition in _module_tools(module)
            if definition.enabled and definition.is_pure_read()
        )
        for module in _registry_attribute("AGENT_TOOL_MODULES")
        if any(definition.enabled and definition.is_pure_read() for definition in _module_tools(module))
    }


def build_agent_spec(*, write_tools_enabled: bool | None = None) -> dict[str, Any]:
    if write_tools_enabled is None:
        write_tools_enabled = _write_tools_enabled_from_env()
    return {
        "schema_version": "1.0",
        "name": "options-monitor-local-tools",
        "description": "Local Tool Gateway tools for options-monitor. Read-first by default; write tools require explicit enablement and confirmation.",
        "launcher": {
            "command": ["./om-agent", "run", "--tool", "<tool-name>", "--input-json", "<json>"],
            "add_account_command": ["./om-agent", "add-account", "--market", "us|hk", "--account-label", "<label>", "--account-type", "futu", "--dry-run"],
            "edit_account_command": ["./om-agent", "edit-account", "--market", "us|hk", "--account-label", "<label>", "--dry-run"],
            "remove_account_command": ["./om-agent", "remove-account", "--market", "us|hk", "--account-label", "<label>", "--dry-run"],
        },
        "config": {
            "output_dir_env": "OM_OUTPUT_DIR",
            "write_tools_env": "OM_AGENT_ENABLE_WRITE_TOOLS",
            "service_profile_name": "service.profile.json",
        },
        "defaults": {
            "write_tools_enabled": bool(write_tools_enabled),
            "remote_hosted": False,
            "auto_trade": False,
        },
        "tools": [
            definition.to_manifest()
            for definition in _registry_attribute("AGENT_TOOL_DEFINITIONS")
            if definition.enabled
        ],
        "recommended_flow": list(RECOMMENDED_FLOW),
    }


__all__ = [
    "AGENT_TOOL_DEFINITIONS",
    "AGENT_TOOL_MODULES",
    "AGENT_TOOL_REGISTRY",
    "AgentToolEntry",
    "RECOMMENDED_FLOW",
    "build_agent_spec",
    "get_tool_definition",
    "pure_read_tool_names",
    "pure_read_toolsets",
    "tool_names",
]
