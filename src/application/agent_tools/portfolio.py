from __future__ import annotations

import urllib.request
from datetime import datetime, timezone
from typing import Any

from domain.domain.portfolio_assignment_scenario import ASSIGNMENT_SCENARIOS
from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools.base import AgentTool, build_agent_tool
from src.application.agent_tools.portfolio_query_evidence import portfolio_query_evidence
from src.application.portfolio_cash_bridge import build_portfolio_cash_bridge
from src.application.portfolio_assignment_scenario import (
    AssignmentScenarioInputError,
    query_portfolio_assignment_scenario,
)
from src.application.portfolio_greeks_stress import (
    PortfolioGreeksStressInputError,
    SOURCE_MODES as GREEKS_STRESS_SOURCE_MODES,
    query_portfolio_greeks_stress,
)
from src.application.portfolio_pnl_bridge import build_portfolio_pnl_bridge
from src.application.portfolio_management import (
    PORTFOLIO_MANAGEMENT_DISABLED,
    portfolio_management_failure_code,
    resolve_portfolio_management_client,
)
from src.infrastructure.portfolio_management_client import (
    PortfolioManagementClient,
    PortfolioManagementError,
    PortfolioManagementHTTPError,
)


_ACCOUNT_REQUIRED_VIEWS = frozenset({"holdings", "cash", "nav", "full_report"})
_FORBIDDEN_ENDPOINT_FIELDS = frozenset({"base_url", "endpoint", "service_url", "url"})
_PM_FRESHNESS_STATUSES = frozenset({"fresh", "stale", "unknown", "unavailable"})
_PM_TRUST_STATUSES = frozenset({"trusted", "partial", "untrusted", "unavailable"})


def _portfolio_client() -> PortfolioManagementClient:
    try:
        _config_path, config = load_runtime_config(config_key="us")
        client = resolve_portfolio_management_client(
            config,
            urlopen_fn=urllib.request.urlopen,
        )
        if client == PORTFOLIO_MANAGEMENT_DISABLED:
            raise AgentToolError(
                code=PORTFOLIO_MANAGEMENT_DISABLED,
                message="portfolio-management integration is disabled",
            )
        return client
    except ValueError as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=str(exc)) from exc


def _map_client_error(exc: PortfolioManagementError) -> AgentToolError:
    details = {"status": exc.status} if isinstance(exc, PortfolioManagementHTTPError) else {}
    return AgentToolError(
        code=portfolio_management_failure_code(exc),
        message=str(exc),
        details=details,
    )


def _bool_query(payload: dict[str, Any], name: str, query: dict[str, str]) -> None:
    if name in payload:
        query[name] = "true" if bool(payload[name]) else "false"


# Per-view request scope.  Each entry declares, in order: the account selector
# the view accepts ("none", "single", "list", or "list_or_single"), the payload
# fields forwarded verbatim as query strings, and the boolean flags forwarded.
_VIEW_SCOPE_SPECS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "accounts": ("none", (), ("include_default",)),
    "overview": ("list", ("price_timeout",), ("include_details",)),
    "holdings": ("single", (), ("include_cash", "group_by_market", "include_price")),
    "cash": ("single", (), ()),
    "nav": ("single", ("days",), ()),
    "distribution": ("list_or_single", (), ("by_asset", "include_value", "group_cash")),
    "full_report": ("single", ("price_timeout",), ()),
}


def _request_scope(view: str, payload: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    query: dict[str, str] = {}
    scope: dict[str, Any] = {"view": view}
    spec = _VIEW_SCOPE_SPECS.get(view)
    if spec is None:
        return query, scope

    account_selector, forwarded_fields, bool_fields = spec
    _apply_account_selector(account_selector, payload, query, scope)
    for name in forwarded_fields:
        if name in payload:
            query[name] = str(payload[name])
    for name in bool_fields:
        _bool_query(payload, name, query)
    return query, scope


def _apply_account_selector(
    selector: str,
    payload: dict[str, Any],
    query: dict[str, str],
    scope: dict[str, Any],
) -> None:
    if selector == "none":
        return
    if selector == "single":
        _set_single_account(payload, query, scope)
        return
    accounts = [str(item).strip() for item in payload.get("accounts") or [] if str(item).strip()]
    if accounts:
        query["accounts"] = ",".join(accounts)
        scope["accounts"] = accounts
        return
    if selector != "list_or_single":
        return
    account = str(payload.get("account") or "").strip()
    if account:
        query["account"] = account
        scope["account"] = account


def _set_single_account(payload: dict[str, Any], query: dict[str, str], scope: dict[str, Any]) -> None:
    query["account"] = str(payload["account"]).strip()
    scope["account"] = query["account"]


def _validate_input(payload: dict[str, Any]) -> None:
    supplied_endpoint_fields = sorted(_FORBIDDEN_ENDPOINT_FIELDS.intersection(payload))
    if supplied_endpoint_fields:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"portfolio_query endpoint fields are not accepted: {', '.join(supplied_endpoint_fields)}",
        )
    view = str(payload.get("view") or "health").strip()
    account = str(payload.get("account") or "").strip()
    accounts = [str(item).strip() for item in payload.get("accounts") or [] if str(item).strip()]
    if account and accounts:
        raise AgentToolError(code="INPUT_ERROR", message="portfolio_query account and accounts are mutually exclusive")
    if account and view not in _ACCOUNT_REQUIRED_VIEWS | {"distribution"}:
        supported = "use accounts for overview" if view == "overview" else "this view accepts neither account nor accounts"
        raise AgentToolError(code="INPUT_ERROR", message=f"portfolio_query account is not supported for view={view}; {supported}")
    if accounts and view not in {"overview", "distribution"}:
        raise AgentToolError(code="INPUT_ERROR", message=f"portfolio_query accounts is not supported for view={view}")
    if view in _ACCOUNT_REQUIRED_VIEWS and not account:
        raise AgentToolError(code="INPUT_ERROR", message=f"portfolio_query account is required for view={view}")


def _portfolio_query(payload: dict[str, Any]):
    view = str(payload.get("view") or "health").strip()
    query, scope = _request_scope(view, payload)
    price_timeout = int(payload.get("price_timeout") or 30)
    try:
        response = _portfolio_client().read_view(
            view,
            query=query,
            timeout=float(min(max(price_timeout + 5, 10), 120)),
        )
    except PortfolioManagementError as exc:
        raise _map_client_error(exc) from exc
    data = dict(response)
    data["source"] = {
        "service": "portfolio-management",
        "transport": "loopback_http",
    }
    data["scope"] = scope
    if view == "health":
        data["freshness"] = {
            "status": "fresh",
            "trust_status": "trusted",
            "observed_at_utc": datetime.now(timezone.utc).isoformat(),
            "dataset_ids": ["pm.runtime"],
            "reason_codes": [],
        }
        return data, [], {}

    freshness, warning = _validate_pm_freshness(response.get("freshness"))
    data["freshness"] = freshness
    data["coverage"], data["assessment"] = portfolio_query_evidence(view, data, scope, payload)
    return data, ([warning] if warning else []), {}


def _validate_pm_freshness(value: Any) -> tuple[dict[str, Any], str | None]:
    if not isinstance(value, dict):
        return _unavailable_pm_freshness(), "PM freshness evidence is missing; data is unavailable"
    status = str(value.get("status") or "")
    trust_status = str(value.get("trust_status") or "")
    dataset_ids = value.get("dataset_ids")
    reason_codes = value.get("reason_codes")
    if (
        status not in _PM_FRESHNESS_STATUSES
        or trust_status not in _PM_TRUST_STATUSES
        or not isinstance(dataset_ids, list)
        or not dataset_ids
        or not isinstance(reason_codes, list)
    ):
        return _unavailable_pm_freshness(), "PM freshness evidence is invalid; data is unavailable"
    normalized = dict(value)
    if status == "fresh" and trust_status != "trusted":
        normalized["status"] = "unknown"
        return normalized, "PM freshness evidence is not trusted; current data is unavailable"
    return normalized, None


def _unavailable_pm_freshness() -> dict[str, Any]:
    return {
        "status": "unavailable",
        "trust_status": "unavailable",
        "observed_at_utc": None,
        "dataset_ids": [],
        "reason_codes": ["PM_FRESHNESS_EVIDENCE_MISSING"],
    }


_PORTFOLIO_COLLECTION_VIEWS: dict[str, tuple[str, tuple[str, ...]]] = {
    "accounts": ("accounts", ("success", "accounts", "count", "retrieved_at_utc")),
    "overview": (
        "items",
        (
            "success",
            "status",
            "accounts",
            "account_count",
            "successful_count",
            "failed_count",
            "summary",
            "items",
            "retrieved_at_utc",
        ),
    ),
    "cash": ("items", ("success", "by_currency", "items", "count", "retrieved_at_utc")),
    "nav": ("history", ("success", "latest", "history", "retrieved_at_utc")),
}


def _portfolio_query_output_contract(payload: dict[str, Any]) -> dict[str, Any]:
    view = str(payload.get("view") or "health").strip()
    base: dict[str, Any] = {
        "schema_version": "portfolio_query.output.v1",
        "bounded_projection": "contract_fields",
        "freshness": "source_declared",
        "pagination": {"mode": "none"},
        "source_label": "portfolio-management loopback API",
        "freshness_fields": [
            "freshness.status",
            "freshness.trust_status",
            "freshness.observed_at_utc",
            "freshness.dataset_ids",
            "freshness.reason_codes",
        ],
    }
    collection = _PORTFOLIO_COLLECTION_VIEWS.get(view)
    if view == "holdings" and not bool(payload.get("group_by_market", False)):
        collection = (
            "holdings",
            ("success", "count", "holdings", "retrieved_at_utc"),
        )
    elif view == "holdings":
        return {
            **base,
            "evidence_type": "collection",
            "coverage": "source_declared",
            "fact_fields": ["success", "count", "by_market", "retrieved_at_utc", "source", "scope", "freshness", "coverage", "assessment"],
            "model_value_fields": ["success", "count", "by_market", "retrieved_at_utc", "source", "scope", "freshness", "coverage", "assessment"],
        }
    elif view == "distribution":
        primary_rows = "by_asset" if bool(payload.get("by_asset", False)) else "by_type"
        collection = (
            primary_rows,
            (
                "success",
                "total_value",
                "total_quantity",
                "accounts",
                primary_rows,
                "retrieved_at_utc",
            ),
        )
    if collection is not None:
        primary_rows, model_fields = collection
        model_fields = (*model_fields, "source", "scope", "freshness", "coverage", "assessment")
        return {
            **base,
            "evidence_type": "collection",
            "coverage": "source_declared",
            "primary_rows": primary_rows,
            "fact_fields": list(model_fields),
            "model_value_fields": list(model_fields),
        }
    point_fields: tuple[str, ...] = ()
    if view == "full_report":
        point_fields = (
            "success",
            "generated_at",
            "overview",
            "nav",
            "returns",
            "top_holdings",
            "distribution",
            "retrieved_at_utc",
            "source", "scope", "freshness", "coverage", "assessment",
        )
    return {
        **base,
        "evidence_type": "point",
        "coverage": "point",
        **(
            {
                "fact_fields": list(point_fields),
                "model_value_fields": list(point_fields),
            }
            if point_fields
            else {}
        ),
    }


def _read_capital_facts(*, account: str, period: str, as_of_month: str) -> dict[str, Any]:
    try:
        return _portfolio_client().read_capital_facts(
            account=account,
            period=period,
            as_of_month=as_of_month,
        )
    except PortfolioManagementError as exc:
        raise _map_client_error(exc) from exc



def _read_bridge_fact(
    reader,
    *,
    account: str,
    period: str,
    as_of_month: str,
    unavailable_reason: str,
) -> dict[str, Any]:
    try:
        return reader(account=account, period=period, as_of_month=as_of_month)
    except AgentToolError as exc:
        return {
            "success": False,
            "status": "unavailable",
            "reason": unavailable_reason,
            "error": {"code": exc.code, "message": exc.message, "details": exc.details or {}},
            "period": {"kind": period, "requested_as_of_month": as_of_month},
        }


def _portfolio_pnl_bridge(payload: dict[str, Any]):
    period, as_of_month, accounts = _bridge_scope(payload)
    facts = {
        account: _read_bridge_fact(
            _read_capital_facts,
            account=account,
            period=period,
            as_of_month=as_of_month,
            unavailable_reason="portfolio_capital_facts_unavailable",
        )
        for account in accounts
    }
    return (
        build_portfolio_pnl_bridge(
            period=period,
            as_of_month=as_of_month,
            accounts=accounts,
            capital_facts_by_account=facts,
            observed_at=datetime.now(timezone.utc).isoformat(),
        ),
        [],
        {},
    )


def _portfolio_cash_bridge(payload: dict[str, Any]):
    period, as_of_month, accounts = _bridge_scope(payload)
    return (
        build_portfolio_cash_bridge(
            period=period,
            as_of_month=as_of_month,
            accounts=accounts,
            observed_at=datetime.now(timezone.utc).isoformat(),
        ),
        [],
        {},
    )


def _bridge_scope(payload: dict[str, Any]) -> tuple[str, str, list[str]]:
    return (
        str(payload.get("period") or "").strip().lower(),
        str(payload.get("as_of_month") or "").strip(),
        list(dict.fromkeys(str(item).strip() for item in payload.get("accounts") or [] if str(item).strip())),
    )

def _validate_bridge_input(payload: dict[str, Any]) -> None:
    supplied_endpoint_fields = sorted(_FORBIDDEN_ENDPOINT_FIELDS.intersection(payload))
    if supplied_endpoint_fields:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"portfolio bridge endpoint fields are not accepted: {', '.join(supplied_endpoint_fields)}",
        )
    accounts = [str(item).strip() for item in payload.get("accounts") or []]
    if not accounts or any(not item for item in accounts):
        raise AgentToolError(code="INPUT_ERROR", message="portfolio bridge accounts must be non-empty")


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


PORTFOLIO_QUERY_TOOL = build_agent_tool(
    name="portfolio_query",
    catalog_summary="通过权威接口读取组合账户与资产数据。",
    description=(
        "Read portfolio-management account, holdings, cash, NAV, distribution, or report data through its "
        "same-host loopback HTTP API. 账户事实必须先查询，不能用记忆、旧回答或自行推理补齐。"
        "按用户明确指定的 account/accounts 查询；缺失或有歧义先澄清，不默认个人账户。"
        "Use assessment together with scope, source, freshness and coverage: ok=true only means the call "
        "succeeded. assessment.status=unable means evidence cannot support a current account conclusion; "
        "say 无法判断 and identify the gap. reported_facts_only permits only source-reported facts at "
        "observed_at_utc, not current broker balances or trading capacity. retrieved_at_utc is retrieval "
        "time, not the financial observation time. scope_binding=request is not an independent account echo. "
        "Preserve returned currencies, units and asset types. Never infer broker, currency, absent balances, "
        "duplicates, or the cause of a difference from instrument market, amount, name or arithmetic. "
        "When the cause is unobserved, say 原因未知; do not propose speculative causes. "
        "cash includes MMF and source holding quantities, not buying power or verified redemption value. "
        "For allocation use distribution/overview instead of reconstructing totals from memory or partial rows. "
        "For trading-capacity questions, state: 无法判断账户能否加仓；本次仅查询 PM 记录。 "
        "PM cash and option_candidates cannot establish whether an account can sell more contracts. "
        "Use portfolio_assignment_scenario only for existing-lot assignment stress; it is not new-trade approval."
    ),
    requires=("portfolio-management loopback HTTP API",),
    capabilities=("portfolio_read", "cross_product_read", "read_only"),
    input_schema={
        "view": "optional health|accounts|overview|holdings|cash|nav|distribution|full_report",
        "account": "required for holdings, cash, nav, full_report; optional for distribution; forbidden for overview, health, accounts; mutually exclusive with accounts",
        "accounts": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "description": "Optional accounts only for overview or distribution; mutually exclusive with account",
        },
        "include_default": "optional bool for accounts",
        "price_timeout": {"type": "integer", "minimum": 1, "maximum": 300},
        "include_details": "optional bool for overview",
        "include_cash": "optional bool for holdings",
        "group_by_market": "optional bool for holdings",
        "include_price": "optional bool for holdings",
        "days": {"type": "integer", "minimum": 1, "maximum": 10000},
        "by_asset": "optional bool for distribution",
        "include_value": "optional bool for distribution",
        "group_cash": "optional bool for distribution",
    },
    handler=_portfolio_query,
    pure_read=True,
    safe_default_input={"view": "health"},
    input_validator=_validate_input,
    examples=(
        {"input": {"view": "health"}},
        {"input": {"view": "overview", "accounts": ["lx", "sy"]}},
        {"input": {"view": "holdings", "account": "lx", "include_price": True}},
    ),
    output_contract={
        "schema_version": "portfolio_query.output.v1",
        "evidence_type": "mixed",
        "bounded_projection": "contract_fields",
        "coverage": "source_declared",
        "freshness": "source_declared",
        "pagination": {"mode": "none"},
        "fact_fields": ["source", "scope", "freshness", "coverage", "assessment"],
        "freshness_fields": [
            "freshness.status",
            "freshness.trust_status",
            "freshness.observed_at_utc",
            "freshness.dataset_ids",
            "freshness.reason_codes",
        ],
    },
    output_contract_resolver=_portfolio_query_output_contract,
    bot_input_fields=(
        "view",
        "account",
        "accounts",
        "include_default",
        "price_timeout",
        "include_details",
        "include_cash",
        "group_by_market",
        "include_price",
        "days",
        "by_asset",
        "include_value",
        "group_cash",
    ),
)

def _bridge_tool(
    *,
    name: str,
    description: str,
    handler,
    schema_version: str,
    evidence_field: str,
    catalog_summary: str,
    requires: tuple[str, ...],
    source_label: str,
) -> AgentTool:
    return build_agent_tool(
        name=name,
        catalog_summary=catalog_summary,
        description=description,
        requires=requires,
        capabilities=("portfolio_read", name, "cross_product_read", "read_only"),
        input_schema={
            "period": {"type": "string", "enum": ["mtd", "ytd"], "required": True},
            "as_of_month": {
                "type": "string",
                "pattern": r"^\d{4}-(0[1-9]|1[0-2])$",
                "required": True,
            },
            "accounts": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "maxItems": 20,
                "required": True,
            },
        },
        handler=handler,
        pure_read=True,
        safe_default_input={},
        input_validator=_validate_bridge_input,
        examples=({"input": {"period": "mtd", "as_of_month": "2026-07", "accounts": ["lx", "sy"]}},),
        output_contract={
            "evidence_type": "collection",
            "bounded_projection": "contract_fields",
            "coverage": "primary_rows",
            "freshness": "source_declared",
            "pagination": {"mode": "none"},
            "schema_version": schema_version,
            "source_label": source_label,
            "primary_rows": "accounts",
            "fact_fields": [
                "status",
                "period.kind",
                "accounts[].account",
                "accounts[].status",
                "accounts[].steps",
                evidence_field,
                "accounts[].reconciliation",
                "combined",
                "fallback_text",
            ],
            "missing_data_fields": ["accounts[].status", evidence_field, "combined.status"],
        },
        bot_input_fields=("period", "as_of_month", "accounts"),
    )


PORTFOLIO_PNL_BRIDGE_TOOL = _bridge_tool(
    name="portfolio_pnl_bridge",
    description=(
        "Build an MTD or YTD total-assets PnL bridge from portfolio-management capital facts. "
        "Option PnL remains explicitly unavailable until a separate authoritative source exists."
    ),
    handler=_portfolio_pnl_bridge,
    schema_version="portfolio.pnl_bridge.v1",
    evidence_field="accounts[].option_pnl_evidence",
    catalog_summary="读取组合期间损益桥接；期权盈亏分解当前不可用。",
    requires=("portfolio-management loopback HTTP API",),
    source_label="portfolio-management capital facts; option PnL unavailable",
)

PORTFOLIO_CASH_BRIDGE_TOOL = _bridge_tool(
    name="portfolio_cash_bridge",
    description=(
        "Report that the MTD or YTD cash-balance bridge is unavailable until authoritative portfolio cash "
        "facts and combined option/assignment lifecycle cash are onboarded."
    ),
    handler=_portfolio_cash_bridge,
    schema_version="portfolio.cash_bridge.v1",
    evidence_field="accounts[].option_cash_evidence",
    catalog_summary="读取组合现金桥能力状态；当前明确不可用。",
    requires=(),
    source_label="capability status only; cash facts unavailable",
)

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
    PORTFOLIO_QUERY_TOOL,
    PORTFOLIO_PNL_BRIDGE_TOOL,
    PORTFOLIO_CASH_BRIDGE_TOOL,
    PORTFOLIO_ASSIGNMENT_SCENARIO_TOOL,
    PORTFOLIO_GREEKS_STRESS_TOOL,
)

__all__ = [
    "PORTFOLIO_ASSIGNMENT_SCENARIO_TOOL",
    "PORTFOLIO_CASH_BRIDGE_TOOL",
    "PORTFOLIO_GREEKS_STRESS_TOOL",
    "PORTFOLIO_PNL_BRIDGE_TOOL",
    "PORTFOLIO_QUERY_TOOL",
    "TOOLS",
]
