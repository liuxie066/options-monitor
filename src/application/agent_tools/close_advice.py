from __future__ import annotations

from typing import Any

from src.application.agent_tools.base import build_agent_tool
from src.application.agent_tools.position_advice_read_impl import position_advice_read_tool
from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import mask_path
from src.application.agent_tool_config import repo_base
from src.application.agent_tool_config import resolve_output_root
from src.application.short_put_roll import COVERED_CALL_ROLL_INPUT_SCHEMA, SHORT_PUT_ROLL_INPUT_SCHEMA


_CLOSE_ADVICE_READ_OUTPUT_CONTRACT: dict[str, Any] = {
    "schema_version": "close_advice_read.output.v1",
    "evidence_type": "collection",
    "bounded_projection": "contract_fields",
    "coverage": "primary_rows",
    "freshness": "source_declared",
    "pagination": {"mode": "none"},
    "source_label": "OM 本地 Close Advice 报告",
    "primary_rows": "rows",
    "row_count_field": "returned_count",
    "fact_fields": [
        "query",
        "source.run_id",
        "source.paths[]",
        "rows[].account",
        "rows[].position_lot_id",
        "rows[].symbol",
        "rows[].side",
        "rows[].option_type",
        "rows[].expiration",
        "rows[].expiration_ymd",
        "rows[].strike",
        "rows[].policy_version",
        "rows[].recommendation_state",
        "rows[].decision_basis",
        "rows[].decision_evidence_status",
        "rows[].evaluation_status",
        "rows[].quote_status",
        "rows[].reason",
        "coverage.source_count",
        "coverage.matched_count",
        "coverage.returned_count",
        "coverage.truncated",
    ],
    "freshness_fields": ["freshness.kind", "freshness.run_ids[]"],
    "missing_data_fields": ["rows[].evaluation_status", "rows[].quote_status"],
    "model_preview_fields": ["scope", "coverage", "freshness", "summary", "rows"],
}


def _close_advice_read_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    from src.application.agent_tools.close_advice_read_impl import close_advice_read_tool

    return close_advice_read_tool(
        payload,
        load_runtime_config=load_runtime_config,
        resolve_output_root=resolve_output_root,
        repo_base=repo_base,
        mask_path=mask_path,
    )


CLOSE_ADVICE_READ_TOOL = build_agent_tool(
    name="close_advice_read",
    catalog_summary="读取已生成的平仓建议与依据。",
    description=(
        "Read and filter the latest existing close-advice report without refreshing market data or writing reports. "
        "Treat the returned run/source timestamp as the data freshness boundary."
    ),
    requires=("local_close_advice_report",),
    capabilities=("close_advice", "position_exit_analysis", "read_only"),
    input_schema={
        "config_key": {"type": "string", "enum": ["us", "hk"], "description": "Market config"},
        "config_path": "optional explicit config path",
        "market_scope": {
            "type": "string",
            "enum": ["us", "hk", "all"],
            "description": "Optional close-advice market filter; all searches cross-market reports",
        },
        "query": "optional object with account, symbol, option_type, side, strike, expiration, limit",
        "run_id": "optional output_runs run id",
        "runs_root": "optional output_runs root",
        "report_path": "optional explicit close_advice.csv path or containing directory",
        "csv_path": "optional explicit close_advice.csv path",
        "output_dir": "optional agent tool output root; uses <output_dir>/reports/close_advice.csv",
    },
    handler=_close_advice_read_tool,
    pure_read=True,
    safe_default_input={},
    examples=({"input": {"config_key": "us", "query": {"option_type": "put", "side": "short"}}},),
    output_contract=_CLOSE_ADVICE_READ_OUTPUT_CONTRACT,
    bot_input_fields=("config_key", "market_scope", "query", "run_id"),
)



def _position_advice_evaluate_tool(payload: dict[str, Any]):
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.position_advice import evaluate_position_advice
    from src.application.runtime_paths import resolve_runtime_root, runtime_root_scope
    from src.application.quality.gate import QualityGateBlocked

    path, cfg = load_runtime_config(config_key=payload.get("config_key"), config_path=payload.get("config_path"))
    base = repo_base()
    resolved = resolve_runtime_root(repo_root=base)
    runtime_root = path.expanduser().resolve().parent if getattr(resolved, "source", None) == "repo_default" else resolved.runtime_root
    try:
        with runtime_root_scope(runtime_root):
            result = evaluate_position_advice(payload, config=cfg, config_path=path, base_dir=base, runtime_root=runtime_root)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    except QualityGateBlocked as exc:
        raise AgentToolError(code="QUALITY_GATE_BLOCKED", message=str(exc)) from exc
    return result, [], {"source": "position_advice", "notifications_sent": False}


POSITION_ADVICE_EVALUATE_TOOL = build_agent_tool(
    name="position_advice_evaluate",
    catalog_summary="主动评估账本或临时输入的多笔期权持仓。",
    description=("Assess selected existing holdings or a temporary manual positions list using the built-in Position Advice policy when close_advice.enabled is true. "
                 "Fetches on-demand market evidence and writes isolated request reports; never changes the ledger or sends notifications. "
                 "Closed sessions return compatible sealed historical references or explicit unavailable results. Hold only means this policy has no close signal."),
    requires=("runtime_config", "position_advice", "market_data_provider"),
    capabilities=("position_advice", "position_exit_analysis"),
    read_only=True,
    risk_level="local_write",
    side_effects=("fetches_market_data", "writes_isolated_request_reports"),
    input_schema={
        "config_key": {"type": "string", "enum": ["us", "hk"]},
        "config_path": {"type": "string"},
        "account": {"type": "string", "required": True, "minLength": 1},
        "symbols": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 100},
        "lot_ids": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 100},
        "contracts": {"type": "array", "maxItems": 100, "items": {"type": "object", "required": ["symbol", "option_type", "expiration", "strike"], "additionalProperties": False, "properties": {
            "symbol": {"type": "string"}, "option_type": {"type": "string", "enum": ["put", "call"]}, "expiration": {"type": "string"}, "strike": {"type": "number", "exclusiveMinimum": 0},
        }}},
        "positions": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "required": ["input_id", "input_as_of_utc", "symbol", "option_type", "expiration", "strike"], "additionalProperties": False, "properties": {
            "input_id": {"type": "string", "minLength": 1, "maxLength": 128}, "input_as_of_utc": {"type": "string"},
            "account": {"type": "string"}, "broker": {"type": "string"}, "symbol": {"type": "string"},
            "option_type": {"type": "string", "enum": ["put", "call"]}, "side": {"type": "string", "enum": ["short"]},
            "expiration": {"type": "string"}, "strike": {"type": "number", "exclusiveMinimum": 0},
            "contracts_open": {"type": "integer", "minimum": 1}, "multiplier": {"type": "integer", "minimum": 1},
            "currency": {"type": "string", "enum": ["USD", "HKD"]}, "premium": {"type": "number", "exclusiveMinimum": 0}, "opened_at": {"type": "string"},
        }}},
    },
    handler=_position_advice_evaluate_tool,
    allow_additional_input=False,
    output_contract={"schema_version": "position_advice.output.v1", "evidence_type": "collection", "primary_rows": "rows", "row_count_field": "returned_count", "freshness": "source_declared", "fact_fields": ["rows[].input_source", "rows[].input_id", "rows[].position_lot_id", "rows[].symbol", "rows[].assessment_mode", "rows[].assessment_as_of_utc", "rows[].recommendation_state", "rows[].reference_recommendation_state", "rows[].reason"], "missing_data_fields": ["rows[].evaluation_status", "rows[].quote_status"], "freshness_fields": ["rows[].assessment_mode", "rows[].assessment_as_of_utc"], "model_preview_fields": ["status", "interpretation", "rows"]},
    bot_input_fields=("config_key", "account", "symbols", "lot_ids", "contracts", "positions"),
    examples=({"input": {"config_key": "us", "account": "sample", "symbols": ["NVDA", "AAPL"]}},),
)

def _short_put_roll_tool(payload: dict[str, Any]):
    return _roll_tool(payload, covered_call=False)


def _covered_call_roll_tool(payload: dict[str, Any]):
    return _roll_tool(payload, covered_call=True)


def _roll_tool(payload: dict[str, Any], *, covered_call: bool):
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.quality.gate import QualityGateBlocked
    from src.application.runtime_paths import resolve_runtime_root, runtime_root_scope
    from src.application.short_put_roll import covered_call_roll_candidates, short_put_roll_candidates

    path, cfg = load_runtime_config(config_key=payload.get("config_key"), config_path=payload.get("config_path"))
    base = repo_base()
    resolved = resolve_runtime_root(repo_root=base)
    runtime_root = path.expanduser().resolve().parent if resolved.source == "repo_default" else resolved.runtime_root
    try:
        with runtime_root_scope(runtime_root):
            query = covered_call_roll_candidates if covered_call else short_put_roll_candidates
            result = query(payload, config=cfg, config_path=path, base_dir=base, runtime_root=runtime_root)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    except QualityGateBlocked as exc:
        raise AgentToolError(code="QUALITY_GATE_BLOCKED", message=str(exc)) from exc
    return result, [], {"source": "covered_call_roll" if covered_call else "short_put_roll", "notifications_sent": False}


SHORT_PUT_ROLL_CANDIDATES_TOOL = build_agent_tool(
    name="short_put_roll_candidates",
    catalog_summary="比较价内或接近平值的 short put 向下移仓方案、扣费净收入和收益率。",
    description=(
        "Query replacement candidates for one account's existing short-put lot. Old OTM distance must be <=5%; "
        "new put must be strictly OTM, lower strike, same underlying and quantity, and positive cash after both fees. "
        "max_new_expiration is required; never invent a default expiry. Rank by incremental cash annualized over the new DTE. "
        "Single-leg old ask/new bid estimates, not executable combo quotes or trading profit. "
        "Returns honest complete/partial/unavailable coverage and not_applicable for excluded old positions. "
        "On-demand data and isolated request reports only; never orders, ledger changes or notifications."
    ),
    requires=("runtime_config", "canonical_ledger", "position_advice", "market_data_provider"),
    capabilities=("position_advice", "short_put_roll", "read_only"),
    read_only=True, risk_level="local_write",
    side_effects=("fetches_market_data", "writes_isolated_request_reports"),
    input_schema=SHORT_PUT_ROLL_INPUT_SCHEMA, allow_additional_input=False,
    handler=_short_put_roll_tool,
    output_contract={
        "schema_version": "short_put_roll.output.v1", "evidence_type": "collection",
        "primary_rows": "candidates", "row_count_field": "displayed", "freshness": "source_declared",
        "fact_fields": ["account", "outcome", "position", "scope", "coverage", "pricing_basis", "candidates[].contract", "candidates[].strike",
            "candidates[].net_credit", "candidates[].incremental_annualized_return", "candidates[].new_otm_pct",
            "candidates[].extension_days"],
        "freshness_fields": ["evaluated_at_utc", "source.spot_observed_at_utc"],
        "missing_data_fields": ["reason_codes", "coverage.status"],
        "model_preview_fields": ["status", "outcome", "position", "scope", "coverage", "candidates", "reason_codes", "pricing_basis", "interpretation"],
    },
    bot_input_fields=("config_key", "account", "lot_id", "max_new_expiration", "min_new_strike", "limit"),
)

COVERED_CALL_ROLL_CANDIDATES_TOOL = build_agent_tool(
    name="covered_call_roll_candidates",
    catalog_summary="比较有股票覆盖的 short call 上滚候选、净支出及交股价提升。",
    description=(
        "Query higher-strike calls with expiration on or after the old expiry for one fully covered short-call lot. "
        "Verify account stock coverage before fetching quotes; naked or undercovered calls are not applicable. "
        "Return credit_roll only; net cash after both fees must be strictly positive. "
        "Show net cash and conditional assignment improvement separately from realized profit or expected return. "
        "Use spot times covered shares for capital. "
        "Assignment is the wheel's stock sale step. max_new_expiration is required. "
        "Preserve complete/partial/unavailable coverage; never orders, ledger changes or notifications."
    ),
    requires=("runtime_config", "canonical_ledger", "position_advice", "market_data_provider"),
    capabilities=("position_advice", "covered_call_roll", "read_only"),
    read_only=True, risk_level="local_write",
    side_effects=("fetches_market_data", "writes_isolated_request_reports"),
    input_schema=COVERED_CALL_ROLL_INPUT_SCHEMA, allow_additional_input=False,
    handler=_covered_call_roll_tool,
    output_contract={
        "schema_version": "covered_call_roll.output.v1", "evidence_type": "collection",
        "primary_rows": "candidates", "row_count_field": "displayed", "freshness": "source_declared",
        "fact_fields": ["account", "outcome", "position", "stock_coverage", "scope", "coverage", "pricing_basis",
            "candidates[].contract", "candidates[].strike", "candidates[].recommendation", "candidates[].cash_flow_type",
            "candidates[].net_credit", "candidates[].net_debit", "candidates[].strike_increase",
            "candidates[].assignment_proceeds_uplift", "candidates[].assignment_net_improvement",
            "candidates[].assignment_improvement_annualized_return", "candidates[].extension_days"],
        "freshness_fields": ["evaluated_at_utc", "source.spot_observed_at_utc"],
        "missing_data_fields": ["reason_codes", "coverage", "exclusion_summary"],
    },
    bot_input_fields=("config_key", "account", "lot_id", "max_new_expiration", "max_new_strike", "limit"),
)


POSITION_ADVICE_READ_TOOL = build_agent_tool(
    name="position_advice_read", pure_read=True,
    requires=("local_daily_brief_store",), capabilities=("daily_brief", "position_advice", "read_only"),
    description="Read canonical latest Daily Brief position close / CC roll-up / CSP roll-down advice. "
        "Uses persisted results and source freshness; never fetches quotes or recomputes economics. "
        "CC and CSP rolls require strictly positive net cash and may retain the old expiration.",
    catalog_summary="读取最新持仓平仓、CC 向上移仓、CSP 向下移仓建议；过期结果不可操作",
    input_schema={
        "account": {"type": "string", "minLength": 1},
        "market": {"type": "string", "enum": ["US", "HK", "us", "hk"]},
        "action": {"type": "string", "enum": ["close", "roll_up", "roll_down"]},
    },
    handler=position_advice_read_tool, allow_additional_input=False,
    output_contract={"schema_version": "position_advice_read.output.v1", "evidence_type": "collection",
        "primary_rows": "rows", "row_count_field": "returned_count", "freshness": "source_declared",
        "fact_fields": ["rows[].account", "rows[].market", "rows[].position_lot_id", "rows[].action",
            "rows[].actionable", "rows[].status", "rows[].outcome", "rows[].close_advice", "rows[].roll_advice"],
        "freshness_fields": ["scopes[].freshness", "rows[].effective_actionability", "rows[].actionable_until_utc"],
        "missing_data_fields": ["scopes[].status", "rows[].status", "rows[].reason_codes"],
        "model_preview_fields": ["status", "scope", "coverage", "scopes", "rows"]},
    bot_input_fields=("account", "market", "action"),
    examples=({"input": {"account": "sample", "market": "US", "action": "roll_up"}},),
)


TOOLS = (CLOSE_ADVICE_READ_TOOL, POSITION_ADVICE_READ_TOOL, POSITION_ADVICE_EVALUATE_TOOL, SHORT_PUT_ROLL_CANDIDATES_TOOL, COVERED_CALL_ROLL_CANDIDATES_TOOL)
__all__ = ["CLOSE_ADVICE_READ_TOOL", "POSITION_ADVICE_EVALUATE_TOOL", "SHORT_PUT_ROLL_CANDIDATES_TOOL",
    "COVERED_CALL_ROLL_CANDIDATES_TOOL", "TOOLS"]
