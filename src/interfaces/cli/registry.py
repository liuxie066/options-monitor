"""Lightweight CLI command index and on-demand schema/spec loader."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from domain.domain.version_format import VERSION_RE as _LOCAL_VERSION_RE
from src.application.agent_tool_contracts import AgentToolError
from src.application.runtime_paths import repo_base
from src.interfaces.cli.cli_runtime import emit_error_json, emit_json, extract_command_tokens
from src.interfaces.cli.command_spec import (
    APPROVAL_MODEL,
    APPROVAL_NOTE,
    GLOBAL_FLAGS,
    SCHEMA_VERSION,
    CommandGroupSpec,
    compile_group_schema_entry,
)


@dataclass(frozen=True)
class CommandIndexEntry:
    name: str
    kind: str  # "single_command" | "resource_group" | "hybrid"
    description: str
    actions: tuple[str, ...]
    has_direct_invocation: bool
    has_mutating_actions: bool
    spec_loader: str | None = None  # "module:callable" when migrated


# Lightweight index only: never duplicates parameter declarations or loads business executors.
COMMAND_INDEX: dict[str, CommandIndexEntry] = {
    "healthcheck": CommandIndexEntry(
        name="healthcheck",
        kind="single_command",
        description="Run local configuration, OpenD, and runtime readiness checks.",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.observability:get_healthcheck_spec",
    ),
    "doctor": CommandIndexEntry(
        name="doctor",
        kind="single_command",
        description="Diagnose runtime readiness and common operator issues.",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.observability:get_doctor_spec",
    ),
    "status": CommandIndexEntry(
        name="status",
        kind="single_command",
        description="Summarize runtime status or Wheel activation status.",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.observability:get_status_spec",
    ),
    "runs": CommandIndexEntry(
        name="runs",
        kind="single_command",
        description="List runtime run snapshots (direct or config-scoped mode).",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.observability:get_runs_spec",
    ),
    "logs": CommandIndexEntry(
        name="logs",
        kind="single_command",
        description="Inspect runtime logs and run audit records (direct or config-scoped mode).",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.observability:get_logs_spec",
    ),
    "incidents": CommandIndexEntry(
        name="incidents",
        kind="resource_group",
        description="Read deduplicated, redacted runtime fault incidents with incremental cursor pagination.",
        actions=("list",),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.incidents:get_spec",
    ),
    "scan": CommandIndexEntry(
        name="scan",
        kind="single_command",
        description="Run opportunity scan and write local scan reports without sending notifications.",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.operator:get_scan_spec",
    ),
    "sell-put-cash": CommandIndexEntry(
        name="sell-put-cash",
        kind="single_command",
        description="Query CSP collateral usage and available cash headroom.",
        actions=(),
        has_direct_invocation=True,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_sell_put_cash_spec",
    ),
    "version": CommandIndexEntry(
        name="version",
        kind="hybrid",
        description="Check remote released versions directly or manage local VERSION updates.",
        actions=("update",),
        has_direct_invocation=True,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.version:get_spec",
    ),
    "scheduler": CommandIndexEntry(
        name="scheduler",
        kind="hybrid",
        description="Evaluate schedule decisions directly or query read-only scheduler status and deployment tasks.",
        actions=("status", "tasks"),
        has_direct_invocation=True,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_scheduler_spec",
    ),
    "symbols": CommandIndexEntry(
        name="symbols",
        kind="resource_group",
        description="Inspect, resolve, and manage monitored symbols in config.yaml.",
        actions=("list", "resolve", "show", "add", "edit", "rm"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.symbols:get_spec",
    ),
    "candidates": CommandIndexEntry(
        name="candidates",
        kind="resource_group",
        description="Query option candidates and explain candidate ranking or filtering.",
        actions=("query", "rank-explain", "filter-explain"),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_candidates_spec",
    ),
    "receipts": CommandIndexEntry(
        name="receipts",
        kind="resource_group",
        description="Read persisted trade, monitor, and scheduled notification receipts.",
        actions=("read",),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_receipts_spec",
    ),
    "withdrawals": CommandIndexEntry(
        name="withdrawals",
        kind="resource_group",
        description="Preview and apply withdrawal reserve corrections.",
        actions=("correct",),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_withdrawals_spec",
    ),
    "portfolio": CommandIndexEntry(
        name="portfolio",
        kind="resource_group",
        description="Read-only portfolio context, assignment scenarios, and Greeks stress grids.",
        actions=("context", "assignment-scenario", "risk-grid"),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.strategy_query:get_portfolio_spec",
    ),
    "daily-brief": CommandIndexEntry(
        name="daily-brief",
        kind="resource_group",
        description="Read persisted Daily Decision Briefs.",
        actions=("latest", "day"),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.operator:get_daily_brief_spec",
    ),
    "decision-history": CommandIndexEntry(
        name="decision-history",
        kind="resource_group",
        description="Query persisted decision history or import legacy history.",
        actions=("read", "import"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.operator:get_decision_history_spec",
    ),
    "notify": CommandIndexEntry(
        name="notify",
        kind="resource_group",
        description="Preview Daily Decision Brief notifications and read notification perception events.",
        actions=("preview", "perception"),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.operator:get_notify_spec",
    ),
    "close-advice": CommandIndexEntry(
        name="close-advice",
        kind="resource_group",
        description="Read persisted Close Advice or configure scheduled Close Advice.",
        actions=("read", "configure"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.operator:get_close_advice_spec",
    ),
    "channel": CommandIndexEntry(
        name="channel",
        kind="resource_group",
        description="Configure notification and inbound channel settings.",
        actions=("configure",),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.accounts_config:get_channel_spec",
    ),
    "holdings": CommandIndexEntry(
        name="holdings",
        kind="resource_group",
        description="Configure optional Portfolio Exposure Holdings source.",
        actions=("configure",),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.accounts_config:get_holdings_spec",
    ),
    "position-advice": CommandIndexEntry(
        name="position-advice",
        kind="resource_group",
        description="Read persisted position advice or evaluate ad-hoc positions and roll candidates.",
        actions=("read", "evaluate", "roll-down", "roll-up"),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.operator:get_position_advice_spec",
    ),
    "option-positions": CommandIndexEntry(
        name="option-positions",
        kind="resource_group",
        description="Read option positions, trade events, assigned stock, and trade attribution, or resolve attribution conflicts in batch.",
        actions=("list", "events", "history", "inspect", "assigned-stock", "attribution", "attribution-batch"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.option_positions:get_spec",
    ),
    "option-performance": CommandIndexEntry(
        name="option-performance",
        kind="resource_group",
        description="Read option performance reports.",
        actions=("report",),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.option_performance:get_spec",
    ),
    "wheel": CommandIndexEntry(
        name="wheel",
        kind="resource_group",
        description="Manage Wheel lifecycle, branch, intent, linkage, and activation windows.",
        actions=(
            "end",
            "branch start",
            "branch end",
            "intent create",
            "intent cancel",
            "linkage confirm",
            "linkage reject",
            "activation status",
            "activation enable",
            "activation disable",
        ),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.wheel:get_spec",
    ),
    "accounts": CommandIndexEntry(
        name="accounts",
        kind="resource_group",
        description="Inspect and manage config.yaml account authority.",
        actions=("list", "add", "edit", "remove"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.accounts_config:get_accounts_spec",
    ),
    "config": CommandIndexEntry(
        name="config",
        kind="resource_group",
        description="Validate, build, explain, initialize, and edit configuration files.",
        actions=("validate", "build", "build-bot", "init", "explain", "get", "symbol set", "holdings set", "migrate-switches"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.accounts_config:get_config_spec",
    ),
    "quality": CommandIndexEntry(
        name="quality",
        kind="resource_group",
        description="Inspect OM runtime and data-quality status.",
        actions=("status",),
        has_direct_invocation=False,
        has_mutating_actions=False,
        spec_loader="src.interfaces.cli.specs.quality:get_spec",
    ),
    "bot": CommandIndexEntry(
        name="bot",
        kind="resource_group",
        description="Inspect Bot operation timelines and manage Bot model configuration.",
        actions=("timeline", "configure", "model add", "model use"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.accounts_config:get_bot_spec",
    ),
    "run": CommandIndexEntry(
        name="run",
        kind="resource_group",
        description="Execute tick and cron-safe tick workflows with invocation-bound stage evidence.",
        actions=("tick", "tick-cron"),
        has_direct_invocation=False,
        has_mutating_actions=True,
        spec_loader="src.interfaces.cli.specs.run:get_spec",
    ),
}

RESOURCE_ALIASES: dict[str, str] = {
    "agent": "bot",
    "assistant": "bot",
}

_SPEC_CACHE: dict[str, CommandGroupSpec] = {}
_COMPILED_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}


def _read_local_version(repo_root: Path | None = None) -> str:
    base = (repo_root or repo_base()).resolve()
    version_path = base / "VERSION"
    try:
        value = version_path.read_text(encoding="utf-8").strip()
        if _LOCAL_VERSION_RE.match(value):
            return value
    except OSError:
        pass
    return "0.0.0"


def load_command_spec(resource: str) -> CommandGroupSpec | None:
    """Load and cache the CommandGroupSpec for a migrated resource on demand."""
    canonical = RESOURCE_ALIASES.get(resource, resource)
    if canonical in _SPEC_CACHE:
        return _SPEC_CACHE[canonical]
    index_entry = COMMAND_INDEX.get(canonical)
    if index_entry is None or not index_entry.spec_loader:
        return None
    module_name, attr_name = index_entry.spec_loader.split(":", 1)
    spec = getattr(import_module(module_name), attr_name)()
    _SPEC_CACHE[canonical] = spec
    return spec


def _resolve_resource_schema_entry(resource: str) -> dict[str, Any] | None:
    if resource in _COMPILED_SCHEMA_CACHE:
        return _COMPILED_SCHEMA_CACHE[resource]
    index_entry = COMMAND_INDEX.get(resource)
    if index_entry is None or not index_entry.spec_loader:
        return None
    spec = load_command_spec(resource)
    assert spec is not None
    compiled = compile_group_schema_entry(spec)
    _COMPILED_SCHEMA_CACHE[resource] = compiled
    return compiled


def build_root_schema(*, repo_root: Path | None = None) -> dict[str, Any]:
    """Build top-level `--schema` strictly from the lightweight command index."""
    resources: dict[str, Any] = {}
    for name, entry in COMMAND_INDEX.items():
        resources[name] = {
            "kind": entry.kind,
            "description": entry.description,
            "actions": list(entry.actions),
            "has_direct_invocation": entry.has_direct_invocation,
            "has_mutating_actions": entry.has_mutating_actions,
            "schema_command": f"om {name} --schema",
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "cli": "om",
        "version": _read_local_version(repo_root),
        "approval_model": APPROVAL_MODEL,
        "approval_note": APPROVAL_NOTE,
        "global_flags": deepcopy(GLOBAL_FLAGS),
        "resources": resources,
        "legacy_compat_entries": [],
        "excluded_internal_tools": ["project_context", "project_files"],
    }


def resolve_schema(tokens: list[str], *, repo_root: Path | None = None) -> dict[str, Any]:
    """Resolve top-level, resource-level, or action-level schema offline."""
    if not tokens:
        return build_root_schema(repo_root=repo_root)

    resource_raw = tokens[0]
    resource = RESOURCE_ALIASES.get(resource_raw, resource_raw)
    entry = _resolve_resource_schema_entry(resource)
    if entry is None:
        raise AgentToolError(
            code="UNKNOWN_COMMAND",
            message=f"unknown resource for --schema: {resource_raw}",
            details={"resource": resource_raw, "available_resources": sorted(COMMAND_INDEX.keys())},
            hint="Run `om --schema` to list available resources.",
        )

    rest = tokens[1:]
    kind = entry["kind"]
    base_meta = {
        "schema_version": SCHEMA_VERSION,
        "cli": "om",
        "version": _read_local_version(repo_root),
        "approval_model": APPROVAL_MODEL,
        "approval_note": APPROVAL_NOTE,
        "resource": resource,
        "kind": kind,
    }

    if kind == "single_command":
        if rest:
            raise AgentToolError(
                code="UNKNOWN_COMMAND",
                message=f"resource '{resource}' does not accept subactions: {' '.join(rest)}",
                details={"resource": resource, "action": " ".join(rest)},
            )
        return {**base_meta, **deepcopy(entry["detail"])}

    if kind == "hybrid" and not rest:
        actions_summary = {
            act_name: {
                "command": act_detail["command"],
                "description": act_detail["description"],
                "mutating": bool(act_detail["side_effects"]["mutating"]),
                "mode": act_detail["side_effects"]["mode"],
                "schema_command": f"om {resource} {act_name} --schema",
            }
            for act_name, act_detail in entry["actions"].items()
        }
        return {
            **base_meta,
            "description": entry["description"],
            "direct_invocation": deepcopy(entry["direct_invocation"]),
            "actions": actions_summary,
        }

    if not rest:
        actions_summary = {
            act_name: {
                "command": act_detail["command"],
                "description": act_detail["description"],
                "mutating": bool(act_detail["side_effects"]["mutating"]),
                "mode": act_detail["side_effects"]["mode"],
                "schema_command": f"om {resource} {act_name} --schema",
            }
            for act_name, act_detail in entry["actions"].items()
        }
        return {
            **base_meta,
            "description": entry["description"],
            "actions": actions_summary,
        }

    action_key = " ".join(rest)
    actions = entry["actions"]
    if action_key in actions:
        return {**base_meta, "action": action_key, **deepcopy(actions[action_key])}

    # Support nested group listing (e.g. `om wheel activation --schema`, `om config symbol --schema`).
    prefix = action_key + " "
    nested = {k[len(prefix):]: v for k, v in actions.items() if k.startswith(prefix)}
    if nested:
        return {
            **base_meta,
            "action_group": action_key,
            "actions": {
                sub_name: {
                    "command": sub_detail["command"],
                    "description": sub_detail["description"],
                    "mutating": bool(sub_detail["side_effects"]["mutating"]),
                    "mode": sub_detail["side_effects"]["mode"],
                    "schema_command": f"om {resource} {action_key} {sub_name} --schema",
                }
                for sub_name, sub_detail in nested.items()
            },
        }

    raise AgentToolError(
        code="UNKNOWN_COMMAND",
        message=f"unknown action for '{resource}': {action_key}",
        details={"resource": resource, "action": action_key, "available_actions": sorted(actions.keys())},
        hint=f"Run `om {resource} --schema` to list available actions.",
    )


def handle_schema_request(argv: list[str], *, repo_root: Path | None = None) -> int:
    """Resolve and emit schema JSON strictly offline without touching .env or user_record."""
    tokens = extract_command_tokens(argv)
    try:
        payload = resolve_schema(tokens, repo_root=repo_root)
    except AgentToolError as err:
        return emit_error_json(err, tool_name="om.schema", exit_code=2)
    return emit_json(payload)


__all__ = [
    "APPROVAL_MODEL",
    "APPROVAL_NOTE",
    "COMMAND_INDEX",
    "CommandIndexEntry",
    "GLOBAL_FLAGS",
    "RESOURCE_ALIASES",
    "SCHEMA_VERSION",
    "build_root_schema",
    "handle_schema_request",
    "load_command_spec",
    "resolve_schema",
]
