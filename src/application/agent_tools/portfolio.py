from __future__ import annotations

from typing import Any

from domain.domain.portfolio_assignment_scenario import ASSIGNMENT_SCENARIOS
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools.base import AgentTool, build_agent_tool
from src.application.portfolio_assignment_scenario import (
    AssignmentScenarioInputError,
    query_portfolio_assignment_scenario,
)
from src.application.portfolio_greeks_stress import (
    PortfolioGreeksStressInputError,
    SOURCE_MODES as GREEKS_STRESS_SOURCE_MODES,
    query_portfolio_greeks_stress,
)


def _validate_assignment_scenario_input(payload: dict[str, Any]) -> None:
    unsupported = sorted(set(payload).difference({"accounts", "scenario"}))
    if unsupported:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=(
                "portfolio_assignment_scenario accepts only accounts and scenario; "
                f"unsupported fields: {', '.join(unsupported)}"
            ),
        )


def _portfolio_assignment_scenario(payload: dict[str, Any]):
    try:
        result = query_portfolio_assignment_scenario(
            payload.get("accounts") or [], scenario=payload.get("scenario", "all_short"),
        )
    except AssignmentScenarioInputError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    return result, list(result.get("warnings") or []), {}


PORTFOLIO_ASSIGNMENT_SCENARIO_TOOL = build_agent_tool(
    name="portfolio_assignment_scenario",
    catalog_summary="读取组合归属情景与现金影响。",
    description=(
        "Project the current CNY asset distribution and funding coverage if the selected open shorts "
        "were physically assigned: short_put, short_call or all_short (default). MMF is cash; long options are "
        "excluded; the operation is read-only and does not write assignment events."
        " Read status, account_breakdown, snapshot, cash_coverage and warnings before giving a conclusion. "
        "partial/unavailable evidence cannot establish full-account funding coverage. Preserve missing "
        "values; do not replace them with PM cash, another account, old answers or inferred FX. "
        "This evaluates existing lots, not whether an additional candidate can be sold."
    ),
    requires=(
        "portfolio-management valuation evidence loopback API",
        "runtime_config",
        "sqlite_position_lots",
    ),
    capabilities=(
        "portfolio_read",
        "assignment_stress_scenario",
        "cross_product_read",
        "read_only",
    ),
    input_schema={
        "accounts": {
            "type": "array",
            "items": {
                "type": "string",
                "minLength": 1,
                "maxLength": 32,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
            },
            "minItems": 1,
            "maxItems": 20,
            "required": True,
            "description": "Required OM account labels; normalized to lowercase and de-duplicated.",
        },
        "scenario": {
            "type": "string",
            "enum": list(ASSIGNMENT_SCENARIOS),
            "default": "all_short",
            "description": "Assign only short puts, only short calls, or all open shorts (default).",
        },
    },
    handler=_portfolio_assignment_scenario,
    pure_read=True,
    safe_default_input={},
    input_validator=_validate_assignment_scenario_input,
    examples=({"input": {"accounts": ["lx", "sy"]}},),
    output_contract={
        "schema_version": "portfolio.assignment_scenario.v1",
        "evidence_type": "collection",
        "bounded_projection": "contract_fields",
        "coverage": "primary_rows",
        "freshness": "source_declared",
        "pagination": {"mode": "none"},
        "source_label": "Futu account + OM SQLite position_lots; PM non-Futu Holdings optional",
        "primary_rows": "assignments",
        "fact_fields": [
            "status",
            "scope",
            "snapshot",
            "summary",
            "cash_coverage",
            "fee_summary",
            "assignments",
            "position_changes",
            "expiration_ladder",
            "distribution",
            "position_sizing",
            "account_breakdown",
            "fx_facts",
            "warnings",
        ],
        "missing_data_fields": [
            "cash_coverage.ending_cash_net_estimated_cny",
            "distribution.net_assets_cny",
            "position_sizing.net_assets_cny",
        ],
        "notes": [
            "Business status complete|partial|unavailable is independent of the tool envelope ok flag.",
            "Long options are excluded and are neither valued nor retained in this report.",
        ],
    },
    bot_input_fields=("accounts", "scenario"),
)

def _validate_greeks_stress_input(payload: dict[str, Any]) -> None:
    account = str(payload.get("account") or "").strip()
    if not account:
        raise AgentToolError(code="INPUT_ERROR", message="account is required")
    mode = str(payload.get("source_mode") or "live_read").strip().lower()
    if mode not in GREEKS_STRESS_SOURCE_MODES:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"source_mode must be one of {list(GREEKS_STRESS_SOURCE_MODES)}",
        )
    if mode == "frozen_run" and not str(payload.get("run_id") or "").strip():
        raise AgentToolError(code="INPUT_ERROR", message="run_id is required when source_mode is frozen_run")


def _portfolio_greeks_stress(payload: dict[str, Any]) -> dict[str, Any]:
    _validate_greeks_stress_input(payload)
    try:
        return query_portfolio_greeks_stress(
            account=str(payload["account"]),
            config_key=str(payload.get("config_key") or "us"),
            source_mode=str(payload.get("source_mode") or "live_read"),
            run_id=str(payload.get("run_id") or "") or None,
            allow_closed_market_reference=bool(payload.get("allow_closed_market_reference", False)),
        )
    except PortfolioGreeksStressInputError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    except ValueError as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=str(exc)) from exc


PORTFOLIO_GREEKS_STRESS_TOOL: AgentTool = build_agent_tool(
    name="portfolio_greeks_stress",
    catalog_summary="读取账户级组合 Greeks（1σ 归一化）与 2D 压力网格。",
    description="Read-only account-level portfolio Greeks (1σ RV-normalized) and 2D spot/vol stress grid.",
    requires=("runtime_config", "sqlite_position_lots", "frozen_run_artifacts"),
    capabilities=("portfolio_read", "greeks_stress_grid", "read_only"),
    input_schema={
        "account": {
            "type": "string",
            "minLength": 1,
            "maxLength": 32,
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
            "required": True,
            "description": "OM account label, normalized to lowercase.",
        },
        "config_key": {
            "type": "string",
            "enum": ["us", "hk"],
            "default": "us",
            "description": "Market config key (us or hk).",
        },
        "source_mode": {
            "type": "string",
            "enum": list(GREEKS_STRESS_SOURCE_MODES),
            "default": "live_read",
            "description": "Explicit evidence source mode: live_read or frozen_run.",
        },
        "run_id": {
            "type": "string",
            "description": "Required sealed run_id when source_mode is frozen_run.",
        },
        "allow_closed_market_reference": {
            "type": "boolean",
            "default": False,
            "description": "Allow closed-market reference label in live_read mode.",
        },
    },
    handler=_portfolio_greeks_stress,
    pure_read=True,
    safe_default_input={},
    input_validator=_validate_greeks_stress_input,
    examples=({"input": {"account": "lx", "config_key": "us", "source_mode": "live_read"}},),
    output_contract={
        "schema_version": "portfolio.greeks_stress.v1",
        "evidence_type": "aggregate",
        "bounded_projection": "contract_fields",
        "coverage": "declared_subset",
        "freshness": "source_declared",
        "pagination": {"mode": "none"},
        "source_label": "OM SQLite position_lots (short+long) + stock holdings + quotes/RV + FX",
        "fact_fields": [
            "coverage_status",
            "known_subset_only",
            "model_assumptions",
            "american_model_caveat",
            "fx_status",
            "totals_by_currency",
            "totals_cny",
            "by_symbol_1sigma",
            "stress_grid_by_currency",
            "stress_grid_cny",
            "warnings",
            "unavailable_positions",
        ],
        "missing_data_fields": ["totals_cny", "stress_grid_cny"],
        "notes": [
            "Stress grid uses European BSM zero-shock baseline with American intrinsic floor.",
            "Missing quotes, long legs, stocks, or RV set known_subset_only=true and populate unavailable_positions.",
        ],
    },
    bot_input_fields=("account", "config_key", "source_mode", "run_id"),
)

TOOLS: tuple[AgentTool, ...] = (
    PORTFOLIO_ASSIGNMENT_SCENARIO_TOOL,
    PORTFOLIO_GREEKS_STRESS_TOOL,
)

__all__ = [
    "PORTFOLIO_ASSIGNMENT_SCENARIO_TOOL",
    "PORTFOLIO_GREEKS_STRESS_TOOL",
    "TOOLS",
]
