from __future__ import annotations
from src.application.trades.attribution import confirm_wheel_call_linkage, confirm_wheel_linkage

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import src.application.wheel as wheel_application
from src.application.wheel.candidate_snapshot import load_wheel_candidate_cash_fact
from src.application.agent_tools.operations_impl import (
    normalize_option_positions_read_input,
    option_positions_list_account,
    option_positions_read_tool,
)
from src.application.agent_tools.materialization_impl import option_performance_report_tool
from src.application.agent_tools.performance_presentation import present_option_performance
from src.application.performance.query_contracts import (
    COHORT_V5_CONTRACT_VERSIONS,
    COHORT_V5_FILTER_FIELDS,
    COHORT_V5_TIME_FIELDS,
    EVALUATION_FILTERS, EVALUATION_STRATEGIES, EVALUATION_VIEWS, EXACT_WINDOW_FIELDS,
    PERFORMANCE_PERIODS, PerformanceQueryError,
    is_v5_opening_cohort_payload,
)
from domain.domain.performance.opening_cohort import (
    COHORT_GROUP_BY_DIMENSIONS,
    COHORT_LEG_TYPES,
    COHORT_STRATEGIES,
)
from src.application.agent_tools.base import AgentTool, build_agent_tool
from src.application.positions.inspection import build_lot_event_history
from src.application.positions.inspection import inspect_projection_state
from src.application.ledger.api import (
    ledger_store_payload,
    ledger_store_write_guard,
    list_position_rows,
    open_position_ledger_from_runtime_config,
)
from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import AgentToolError, mask_path
from src.application.quality.gate import QualityGateBlocked, assert_quality_allows, quality_onboarded
from src.application.account_config import resolve_configured_accounts
from src.application.runtime_config_freshness import infer_runtime_config_market
from domain.domain.option_position_identity import normalize_account
from src.application.agent_tools.runtime_helpers import normalize_broker
from src.application.positions.assigned_stock_quotes import refresh_assigned_stock_quote_snapshots as refresh_assigned_stock_quotes
from src.application.agent_tool_config import repo_base
from src.application.ledger.api import open_position_query_ledger_from_data_config as resolve_option_positions_repo
from src.application.ledger.api import open_performance_query_ledger_from_data_config
from src.application.agent_tools.runtime_helpers import resolve_public_data_config_path
from src.application.wheel.candidate_snapshot import current_wheel_candidate_policy_hash
from src.application.exchange_rate_loader import load_current_exchange_rate_snapshot
from src.application.performance.service import build_option_period_performance
from src.application.wheel import (
    build_wheel_read_model,
    cancel_wheel_call_intent,
    create_wheel_call_intent,
    end_wheel_lifecycle,
    load_wheel_candidate_snapshot,
    reject_wheel_call_linkage,
    resolve_wheel_config,
)
from src.application.wheel.capacity import (
    load_shared_cash_capacity_fact,
    load_shared_coverage_fact,
)
from src.application.wheel.workflows import (
    cancel_wheel_intent,
    create_wheel_intent,
    reject_wheel_linkage,
)


_OPTION_PERFORMANCE_OUTPUT_CONTRACT: dict[str, Any] = {
    "evidence_type": "aggregate",
    "bounded_projection": "contract_fields",
    "coverage": "source_declared",
    "freshness": "source_declared",
    "pagination": {"mode": "keyset"},
    "source_label": "OM 本地 canonical trade_events ledger",
    "fact_fields": [
        "schema_version",
        "metric_semantics",
        "basis",
        "terminated_option_net_income",
        "period_option_net_cashflow",
        "period.kind",
        "period.start_date",
        "period.as_of_date",
        "period.start_at_ms",
        "period.end_exclusive_at_ms",
        "period.statistic_days",
        "scope.accounts",
        "scope.brokers",
        "option_net_cashflow",
        "sell_option_win_rate",
        "buy_option_win_rate",
        "sell_option_cash_distribution",
        "buy_option_cash_distribution",
        "option_return",
        "daily_occupied_capital",
        "breakdowns.opening_years",
        "breakdowns.opening_months",
        "breakdowns.accounts",
        "breakdowns.currencies",
        "breakdowns.leg_types",
        "breakdowns.attribution_strategies",
        "breakdowns.parent_universes",
        "breakdowns.symbols",
    ],
    "missing_data_fields": [
        "period_option_net_cashflow.missing",
        "period_option_net_cashflow.by_currency.*.*.missing",
        "period_option_net_cashflow.cny_total.missing",
        "terminated_option_net_income.by_currency.*.missing",
        "terminated_option_net_income.cny_total.missing",
        "quality.missing",
        "quality.diagnostics",
        "option_net_cashflow.by_currency.*.*.missing",
        "option_net_cashflow.cny_total.missing",
        "sell_option_win_rate.missing",
        "buy_option_win_rate.missing",
        "option_return.by_currency.*.missing",
        "daily_occupied_capital.by_currency.*.missing",
    ],
    "freshness_fields": [
        "period.freshness_status",
        "period.as_of_date",
        "quality.ledger_input_hash",
    ],
    "model_preview_fields": [
        "schema_version",
        "metric_semantics",
        "basis",
        "terminated_option_net_income",
        "period_option_net_cashflow",
        "period",
        "scope",
        "option_net_cashflow",
        "sell_option_win_rate",
        "buy_option_win_rate",
        "sell_option_cash_distribution",
        "buy_option_cash_distribution",
        "option_return",
        "daily_occupied_capital",
        "quality",
    ],
    "model_value_fields": [
        "schema_version",
        "metric_semantics",
        "basis",
        "terminated_option_net_income",
        "period_option_net_cashflow",
        "period",
        "scope",
        "option_net_cashflow",
        "sell_option_win_rate",
        "buy_option_win_rate",
        "sell_option_cash_distribution",
        "buy_option_cash_distribution",
        "option_return", "breakdowns", "quality", "rows", "view", "group_by", "pagination",
        "daily_occupied_capital",
        "next_cursor", "continuation_status", "body_range", "body_complete", "text",
        "available_breakdowns", "detail_query",
    ],
    "model_missing_data_fields": [
        "period_option_net_cashflow.missing",
        "period_option_net_cashflow.by_currency.*.*.missing",
        "period_option_net_cashflow.cny_total.missing",
        "terminated_option_net_income.by_currency.*.missing",
        "terminated_option_net_income.cny_total.missing",
        "quality.missing",
        "quality.diagnostics",
        "option_net_cashflow.cny_total.missing",
        "daily_occupied_capital.by_currency.*.missing",
    ],
}

_OPTION_POSITIONS_LIST_OUTPUT_CONTRACT: dict[str, Any] = {
    "evidence_type": "collection",
    "bounded_projection": "contract_fields",
    "coverage": "source_declared",
    "freshness": "source_declared",
    "pagination": {"mode": "none"},
    "schema_version": "option_positions_read.list_output.v1",
    "source_label": "OM 本地 SQLite position_lots",
    "primary_rows": "rows",
    "row_count_field": "row_count",
    "stable_order": "expiration_asc_missing_last",
    "fact_fields": [
        "evidence_scope.ledger_positions",
        "evidence_scope.broker_settlement",
        "evidence_scope.market_price",
        "evidence_scope.margin_state",
        "rows[].account",
        "rows[].symbol",
        "rows[].side",
        "rows[].option_type",
        "rows[].strike",
        "rows[].expiration_ymd",
        "rows[].expiration_state",
        "rows[].state_warning",
        "rows[].contracts_open",
        "rows[].status",
        "rows[].cash_secured_amount_role",
    ],
    "missing_data_fields": [
        "evidence_scope.broker_settlement",
        "evidence_scope.market_price",
        "evidence_scope.margin_state",
    ],
    "freshness_fields": ["freshness.kind"],
    "model_preview_fields": ["scope", "coverage", "evidence_scope", "rows", "bootstrap"],
}

_OPTION_POSITIONS_EVENTS_OUTPUT_CONTRACT = {
    "schema_version": "option_positions_read.events_output.v1",
    "source_label": "OM canonical SQLite trade_events",
    "evidence_type": "collection",
    "bounded_projection": "contract_fields",
    "coverage": "source_declared",
    "freshness": "source_declared",
    "primary_rows": "rows",
    "row_count_field": "returned_count",
    "stable_order": "trade_time_ms_desc,event_id_desc",
    "pagination": {
        "mode": "keyset",
        "cursor_ttl_seconds": 1800,
        "snapshot_boundary": "ingest_seq",
        "order": ["trade_time_ms DESC", "event_id DESC"],
    },
    "freshness_fields": ["as_of"],
    "fact_fields": [
        "rows",
        "requested_limit",
        "returned_count",
        "total_count",
        "stream_id",
        "as_of",
        "has_more",
        "snapshot_exhausted",
        "next_cursor",
    ],
    "model_preview_fields": [
        "requested_limit",
        "returned_count",
        "total_count",
        "stream_id",
        "as_of",
        "has_more",
        "snapshot_exhausted",
        "next_cursor",
        "rows",
    ],
}

_OPTION_POSITIONS_ASSIGNED_STOCK_OUTPUT_CONTRACT: dict[str, Any] = {
    "evidence_type": "collection",
    "bounded_projection": "contract_fields",
    "coverage": "source_declared",
    "freshness": "source_declared",
    "pagination": {"mode": "none"},
    "schema_version": "option_positions_read.output.v3",
    "source_label": "OM 本地 SQLite assigned_stock_events + trade_events",
    "primary_rows": "rows",
    "row_count_field": "row_count",
    "freshness_fields": [
        "rows[].quote_status",
        "quote_refresh.status",
        "quote_refresh.quote_source",
        "quote_refresh.route_source",
    ],
    "missing_data_fields": [
        "quote_refresh.missing_symbols",
        "rows[].quote_status",
        "rows[].fee_missing_components",
        "rows[].covered_call_allocation_status",
    ],
    "fact_fields": [
        "rows[].stock_lot_id",
        "rows[].account",
        "rows[].symbol",
        "rows[].currency",
        "rows[].status",
        "rows[].shares_remaining",
        "rows[].stock_cost_per_share",
        "rows[].remaining_stock_cost_basis",
        "rows[].remaining_market_value",
        "rows[].spot",
        "rows[].assigned_stock_unrealized_pnl",
        "rows[].assigned_stock_realized_pnl",
        "rows[].option_premium_attribution",
        "rows[].assignment_lifecycle_pnl",
        "rows[].assigned_date",
        "rows[].inventory_days",
        "rows[].actual_fees",
        "rows[].estimated_fees",
        "rows[].fees_used",
        "rows[].fee_basis",
        "rows[].fee_missing_components",
        "rows[].fee_evidence",
        "rows[].covered_call_pnl",
        "rows[].covered_call_allocation_status",
        "rows[].put_capital_days",
        "rows[].stock_capital_days",
        "rows[].capital_days",
        "rows[].lifecycle_pnl_net",
        "rows[].annualized_capital_efficiency",
        "rows[].lifecycle_quality",
        "rows[].quote_status",
        "rows[].spot_time",
        "rows[].quote_source",
        "rows[].wheel.stock_lot_id",
        "rows[].wheel.lifecycle_status",
        "rows[].wheel.phase",
        "rows[].wheel.integrity_status",
        "rows[].wheel.reason_codes",
        "rows[].wheel.shares_remaining",
        "rows[].wheel.batch_generation_hash",
        "rows[].wheel.projection_hash",
        "rows[].wheel.start_event_id",
        "rows[].wheel.terminal_event_id",
        "rows[].wheel.active_call_lot_ids",
        "rows[].wheel.active_intent_ids",
        "rows[].wheel.candidate",
        "wheel_branches[].account",
        "wheel_branches[].symbol",
        "wheel_branches[].wheel_branch_id",
        "wheel_branches[].parent_branch_id",
        "wheel_branches[].direction",
        "wheel_branches[].stock_lot_id",
        "wheel_branches[].source_assignment_event_id",
        "wheel_branches[].lifecycle_status",
        "wheel_branches[].phase",
        "wheel_branches[].monitoring_gate",
        "wheel_branches[].integrity_status",
        "wheel_branches[].reason_codes",
        "wheel_branches[].initial_contracts",
        "wheel_branches[].converted_contracts",
        "wheel_branches[].remaining_contracts",
        "wheel_branches[].multiplier",
        "wheel_branches[].principal_anchor",
        "wheel_branches[].currency",
        "wheel_branches[].activation_window",
        "wheel_branches[].start_event_id",
        "wheel_branches[].terminal_event_id",
        "wheel_branches[].active_option_lot_ids",
        "wheel_branches[].active_intent_ids",
        "wheel_branches[].active_intent_reserved_contracts",
        "wheel_branches[].batch_generation_hash",
        "wheel_branches[].projection_hash",
        "wheel_branches[].legacy_call_adapter",
        "wheel_branches[].candidate",
        "assigned_stock_review_rows[].status",
        "quote_refresh.route_source",
    ],
    "model_preview_fields": [
        "scope",
        "coverage",
        "freshness",
        "rows",
        "wheel_branches",
        "quote_refresh",
        "warnings",
    ],
}


_OPTION_POSITIONS_HISTORY_OUTPUT_CONTRACT = {
    "schema_version": "option_positions_read.history_output.v1", "evidence_type": "collection",
    "bounded_projection": "contract_fields", "coverage": "source_declared", "freshness": "source_declared",
    "pagination": {"mode": "none"}, "source_label": "OM canonical lot event history",
    "primary_rows": "events", "row_count_field": "event_count",
    "fact_fields": ["record_id", "events", "event_count"],
    "model_value_fields": ["action", "record_id", "events", "event_count", "read_status", "pagination"],
    "freshness_fields": ["freshness.as_of"], "missing_data_fields": [],
}

_OPTION_POSITIONS_INSPECT_OUTPUT_CONTRACT = {
    "schema_version": "option_positions_read.inspect_output.v1", "evidence_type": "aggregate",
    "bounded_projection": "contract_fields", "coverage": "source_declared", "freshness": "source_declared",
    "pagination": {"mode": "none"}, "source_label": "OM canonical ledger projection inspection",
    "fact_fields": ["selectors", "matched_record_ids", "current_lots", "projected_lots", "related_events", "projection_diagnostics"],
    "model_value_fields": ["action", "selectors", "matched_record_ids", "current_lots", "projected_lots", "related_events", "projection_diagnostics", "read_status", "pagination"],
    "freshness_fields": ["freshness.as_of"], "missing_data_fields": [],
}



def _option_performance_output_contract(payload: Mapping[str, Any]) -> dict[str, Any]:
    if is_v5_opening_cohort_payload(dict(payload)):
        facts = [
            "schema_version", "basis", "metric_semantics", "metadata", "scope",
            "lifecycle", "cohort_cashflow", "cohort_income", "trade_quality",
            "capital_efficiency", "groups", "rows", "quality",
        ]
        fields = [
            "schema_version", "basis", "metric_semantics", "metadata", "scope",
            "lifecycle", "cohort_cashflow", "cohort_income", "trade_quality",
            "capital_efficiency", "groups", "rows", "quality", "coverage",
            "freshness", "view", "source", "pagination", "next_cursor",
            "continuation_status", "detail_query", "text", "body_range", "body_complete",
        ]
        if not any(name in payload for name in ("view", "limit", "cursor")):
            fields = [name for name in fields if name not in {"text", "body_range", "body_complete"}]
        elif payload.get("view") == "summary":
            fields = [name for name in fields if name not in {"rows", "text", "body_range", "body_complete"}]
        return {
            "schema_version": "option_performance.report.v5",
            "evidence_type": "aggregate",
            "bounded_projection": "contract_fields",
            "coverage": "source_declared",
            "freshness": "source_declared",
            "pagination": {"mode": "keyset"},
            "source_label": "OM 本地 canonical trade_events ledger (opening_cohort v5)",
            "fact_fields": facts,
            "model_value_fields": fields,
            "model_preview_fields": [
                "schema_version", "basis", "metadata", "scope", "lifecycle",
                "cohort_cashflow", "cohort_income", "trade_quality",
                "capital_efficiency", "groups", "quality",
            ],
            "freshness_fields": [
                "freshness.status", "freshness.as_of",
                "metadata.observation_date", "metadata.data_as_of",
                "metadata.ledger_input_hash",
            ],
            "missing_data_fields": [
                "quality.missing",
                "quality.diagnostics",
                "cohort_cashflow.*.by_currency.*.missing",
                "cohort_cashflow.*.cny_total.missing",
                "cohort_income.*.by_currency.*.missing",
                "cohort_income.*.cny_total.missing",
                "trade_quality.*.missing",
                "capital_efficiency.by_currency.*.missing",
                "capital_efficiency.cny_total.missing",
            ],
        }
    if payload.get("basis") == "evaluation":
        facts = ["schema_version", "basis", "primary_view", "period", "scope", "quality", "homepage", "detail", "rows"]
        return {"evidence_type": "aggregate", "bounded_projection": "contract_fields",
                "coverage": "source_declared", "freshness": "source_declared", "pagination": {"mode": "keyset"},
                "source_label": "OM option performance", "fact_fields": facts,
                "model_value_fields": facts + ["coverage", "pagination", "next_cursor", "continuation_status",
                                               "row_page", "text", "body_range", "body_complete"],
                "model_preview_fields": ["primary_view", "period", "scope", "homepage", "detail", "rows", "row_page"],
                "freshness_fields": ["period.freshness_status", "period.effective_end_exclusive_at_ms",
                                     "period.valuation_end_at_ms", "period.snapshot_status"],
                "missing_data_fields": ["quality.strategy_coverage.missing_reasons", "homepage.*.behavior.net_pnl.missing_reasons",
                    "homepage.*.earnings.net_pnl.missing_reasons",
                    "homepage.*.risk.sharpe.missing_reasons", "homepage.*.capital_efficiency.full_period_return.missing_reasons",
                    "homepage.*.capital_efficiency.allocated_return.missing_reasons"]}
    contract = dict(_OPTION_PERFORMANCE_OUTPUT_CONTRACT)
    fields = list(contract["model_value_fields"])
    if not any(name in payload for name in ("view", "group_by", "symbol", "limit", "cursor")):
        fields = [name for name in fields if name not in {"rows", "quality", "text", "body_range", "body_complete"}]
    elif payload.get("view") == "summary":
        fields = [name for name in fields if name not in {"rows", "text", "body_range", "body_complete"}]
    contract["model_value_fields"] = fields
    return contract


def _mask_path_str(value: Any) -> str:
    return mask_path(value) or "..."


def _option_performance_report_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    if "evidence_file" in payload or "evaluation_evidence_file" in payload:
        raise AgentToolError("INPUT_ERROR", "The evidence source is process-bound.")
    try:
        return present_option_performance(
            payload, query=lambda request, now_ms=None: option_performance_report_tool(
                request, now_ms=now_ms,
                load_runtime_config=load_runtime_config,
                resolve_public_data_config_path=resolve_public_data_config_path,
                normalize_broker=normalize_broker,
                resolve_option_positions_repo=open_performance_query_ledger_from_data_config,
                build_option_period_performance=build_option_period_performance,
                repo_base=repo_base,
                mask_path=mask_path,
            ),
        )
    except PerformanceQueryError as exc:
        raise AgentToolError(exc.code, exc.message, hint=exc.hint, details=exc.details) from exc


def _option_positions_read_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    try:
        normalized = normalize_option_positions_read_input(payload)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc

    def assert_quality(*, account: str | None, market: str | None) -> None:
        try:
            assert_quality_allows(
                "option_position_report",
                account=account,
                market=market,
            )
        except QualityGateBlocked as exc:
            raise AgentToolError(
                code="QUALITY_GATE_BLOCKED",
                message=str(exc),
                details={
                    "consumer": exc.consumer,
                    "reason_code": exc.reason_code,
                    "blocked_by": list(exc.blocked_by),
                    "retryable": False,
                },
            ) from exc

    action = _option_positions_action(normalized)
    def load_quality_scoped_config(**kwargs: Any) -> tuple[Path, dict[str, Any]]:
        config_path, cfg = load_runtime_config(**kwargs)
        if action != "events" and quality_onboarded():
            requested_account = (
                option_positions_list_account(normalized) if action == "list" else normalized.get("account")
            )
            try:
                accounts = resolve_configured_accounts(cfg, [requested_account] if requested_account else None)
            except ValueError as exc:
                raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
            market = infer_runtime_config_market(
                config_key=normalized.get("config_key"), config_path=config_path, config=cfg,
            )
            for account in accounts or [None]:
                assert_quality(account=account, market=market)
        return config_path, cfg

    def admit_event_query(
        query: dict[str, Any], authority_scope: dict[str, Any]
    ) -> None:
        accounts = [query["account"]] if query.get("account") else authority_scope.get("accounts") or [None]
        for account in accounts:
            assert_quality(
                account=str(account or "").strip().lower() or None,
                market=str(authority_scope.get("market") or "").strip().lower() or None,
            )

    return option_positions_read_tool(
        normalized,
        load_runtime_config=load_quality_scoped_config,
        resolve_public_data_config_path=resolve_public_data_config_path,
        normalize_broker=normalize_broker,
        normalize_account=normalize_account,
        refresh_assigned_stock_quotes=refresh_assigned_stock_quotes,
        resolve_option_positions_repo=resolve_option_positions_repo,
        list_position_rows=list_position_rows,
        build_lot_event_history=build_lot_event_history,
        inspect_projection_state=inspect_projection_state,
        repo_base=repo_base,
        mask_path=lambda value: _mask_path_str(value),
        admit_event_query=admit_event_query if action == "events" else None,
    )


def _option_positions_action(payload: dict[str, Any]) -> str:
    value = payload.get("action")
    if isinstance(value, (list, tuple, set)):
        items = [item for item in value if item not in (None, "")]
        if len(items) == 1:
            value = items[0]
        elif not items:
            value = "list"
    return str(value or "list").strip().lower()


def _option_positions_output_contract(payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        normalized = normalize_option_positions_read_input(payload)
    except ValueError:
        return None
    action = _option_positions_action(normalized)
    if action == "list":
        return _OPTION_POSITIONS_LIST_OUTPUT_CONTRACT
    if action == "assigned-stock":
        if any(key in normalized for key in ("assignment_year", "assignment_month", "assignment_start_date", "assignment_end_date")):
            return {
                **_OPTION_POSITIONS_ASSIGNED_STOCK_OUTPUT_CONTRACT,
                "schema_version": "option_positions_read.assignment_period.v2",
                "fact_fields": ["query", "summary", "accounts", "rows", "coverage", "source", "pagination",
                                "freshness", "unresolved_stock_sales", "scope_reviews", "quote_refresh"],
                "missing_data_fields": ["coverage", "rows[].reasons", "scope_reviews"],
            }
        return _OPTION_POSITIONS_ASSIGNED_STOCK_OUTPUT_CONTRACT
    if action == "events":
        return _OPTION_POSITIONS_EVENTS_OUTPUT_CONTRACT
    if action == "history":
        return _OPTION_POSITIONS_HISTORY_OUTPUT_CONTRACT
    if action == "inspect":
        return _OPTION_POSITIONS_INSPECT_OUTPUT_CONTRACT
    return None


def _validate_option_positions_input(payload: dict[str, Any]) -> None:
    try:
        normalize_option_positions_read_input(payload)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc


def _wheel_now_ms(payload: Mapping[str, Any]) -> int:
    return int(payload.get("as_of_ms") or datetime.now(timezone.utc).timestamp() * 1000)


def _wheel_runtime(payload: dict[str, Any]) -> tuple[Path, dict[str, Any], Any, dict[str, Any]]:
    config_path, cfg = load_runtime_config(
        config_key=payload.get("config_key") or payload.get("market"),
        config_path=payload.get("config_path"),
        expected_market=payload.get("market"),
    )
    portfolio = cfg.get("portfolio")
    portfolio = portfolio if isinstance(portfolio, dict) else {}
    data_config = resolve_public_data_config_path(payload, portfolio)
    runtime_root = str(payload.get("runtime_root") or "").strip() or None
    if bool(payload.get("apply", False)):
        guard = ledger_store_write_guard(
            data_config,
            runtime_root=runtime_root,
            config_path=config_path,
        )
        if not guard.get("ok"):
            raise AgentToolError(
                code="LEDGER_STORE_GUARD_FAILED",
                message="Wheel write target is ambiguous",
                details={"errors": guard.get("errors") or []},
            )
    _resolved, repo = open_position_ledger_from_runtime_config(
        base=repo_base(),
        cfg=cfg,
        data_config=data_config,
        config_path=config_path,
        runtime_root=runtime_root,
    )
    store = ledger_store_payload(data_config, repo)
    return config_path, cfg, repo, {
        "config_path": _mask_path_str(config_path),
        "ledger_store": {
            **store,
            "data_config_path": _mask_path_str(store.get("data_config_path")),
            "sqlite_path": _mask_path_str(store.get("sqlite_path")),
            "runtime_root": _mask_path_str(store.get("runtime_root")),
        },
    }


def _wheel_batch(model: Mapping[str, Any], lot_id: Any) -> dict[str, Any]:
    lot_id = str(lot_id or "").strip()
    matches = [
        dict(item)
        for item in model.get("batches") or []
        if isinstance(item, Mapping) and str(item.get("stock_lot_id") or "").strip() == lot_id
    ]
    if len(matches) != 1:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"Wheel batch must resolve uniquely: {lot_id}",
        )
    return matches[0]


def _wheel_branch(
    model: Mapping[str, Any],
    *,
    wheel_branch_id: Any,
    lot_id: Any,
) -> dict[str, Any]:
    branch_id = str(wheel_branch_id or "").strip()
    lot_id = str(lot_id or "").strip()
    if bool(branch_id) == bool(lot_id):
        raise AgentToolError(
            code="INPUT_ERROR",
            message="Exactly one of wheel_branch_id or stock_lot_id is required",
        )
    matches = [
        dict(item)
        for item in model.get("wheel_branches") or []
        if isinstance(item, Mapping)
        and (
            (
                branch_id
                and str(item.get("wheel_branch_id") or "").strip() == branch_id
            )
            or (
                lot_id
                and item.get("direction") == "call"
                and str(item.get("stock_lot_id") or "").strip() == lot_id
            )
        )
    ]
    if len(matches) != 1:
        identity = branch_id or lot_id
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"Wheel branch must resolve uniquely: {identity}",
        )
    return matches[0]


def _wheel_coverage(
    repo: Any,
    cfg: dict[str, Any],
    payload: Mapping[str, Any],
    batch: Mapping[str, Any],
    instant: int,
) -> dict[str, Any]:
    portfolio = cfg.get("portfolio")
    portfolio = portfolio if isinstance(portfolio, dict) else {}
    return load_shared_coverage_fact(
        repo,
        config=cfg,
        runtime_root=Path(str(payload["runtime_root"])).resolve(),
        account=str(payload.get("account") or ""),
        symbol=str(batch.get("symbol") or ""),
        broker=str(batch.get("broker") or portfolio.get("broker") or "富途"),
        as_of_ms=instant,
        source_identity=str(payload.get("request_id") or ""),
    )


def _wheel_cash_capacity(
    repo: Any,
    cfg: dict[str, Any],
    payload: Mapping[str, Any],
    branch: Mapping[str, Any],
    instant: int,
) -> dict[str, Any]:
    portfolio = cfg.get("portfolio")
    portfolio = portfolio if isinstance(portfolio, dict) else {}
    return load_shared_cash_capacity_fact(
        repo,
        config=cfg,
        runtime_root=Path(str(payload["runtime_root"])).resolve(),
        account=str(payload.get("account") or ""),
        broker=str(branch.get("broker") or portfolio.get("broker") or "富途"),
        as_of_ms=instant,
        fx_snapshot=load_current_exchange_rate_snapshot(runtime_root=Path(str(payload["runtime_root"])).resolve()),
    )


def _wheel_common(payload: Mapping[str, Any], *, instant: int) -> dict[str, Any]:
    # This dict is splatted into the wheel workflows as keyword arguments, so
    # its keys must be the callees' *declared* parameter names -- `lot_id`.
    # The *input* key stays `stock_lot_id`: it is the published tool schema
    # (`tests/test_agent_plugin_contract.py` pins it), not a declaration.
    return {
        "account": str(payload.get("account") or ""),
        "lot_id": str(payload.get("stock_lot_id") or ""),
        "expected_batch_generation_hash": str(
            payload.get("expected_batch_generation_hash") or ""
        ),
        "request_id": str(payload.get("request_id") or ""),
        "actor": str(payload.get("actor") or ""),
        "apply_changes": bool(payload.get("apply", False)),
        "as_of_ms": instant,
    }


def _wheel_result(call: Any) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    try:
        return call()
    except AgentToolError:
        raise
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc


def _wheel_end_tool(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        _config_path, _cfg, repo, meta = _wheel_runtime(payload)
        result = end_wheel_lifecycle(
            repo,
            **_wheel_common(payload, instant=_wheel_now_ms(payload)),
            market=str(payload.get("config_key") or ""),
        )
        return result, [], meta

    return _wheel_result(_run)


def _wheel_call_intent_tool(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        config_path, cfg, repo, meta = _wheel_runtime(payload)
        payload["runtime_root"] = str(payload.get("runtime_root") or config_path.parent)
        instant = _wheel_now_ms(payload)
        common = _wheel_common(payload, instant=instant)
        if payload["action"] == "cancel":
            result = cancel_wheel_call_intent(
                repo,
                **common,
                intent_id=str(payload.get("intent_id") or ""),
                broker_order_inactive_confirmed=bool(
                    payload.get("broker_order_inactive_confirmed", False)
                ),
                reason=str(payload.get("reason") or ""),
                market=str(payload.get("config_key") or ""),
            )
            return result, [], meta
        snapshot_base = Path(str(payload.get("runtime_root") or config_path.parent)).resolve()
        snapshot = load_wheel_candidate_snapshot(
            base=snapshot_base,
            run_id=str(payload.get("run_id") or ""),
            account=str(payload.get("account") or ""),
        )
        model = build_wheel_read_model(
            repo,
            str(payload.get("account") or ""),
            instant,
            market=str(payload.get("config_key") or ""),
        )
        batch = _wheel_batch(model, payload.get("stock_lot_id"))
        resolved = resolve_wheel_config(
            cfg,
            str(payload.get("account") or ""),
            market=str(payload.get("config_key") or ""),
        )
        result = create_wheel_call_intent(
            repo,
            **common,
            candidate_snapshot=snapshot,
            current_strategy_policy_sha256=current_wheel_candidate_policy_hash(
                base=snapshot_base, run_id=str(payload.get("run_id") or ""),
                account=str(payload.get("account") or ""), config_path=config_path,
                config=cfg, snapshot=snapshot,
            ),
            final_candidate_id=str(payload.get("final_candidate_id") or ""),
            expected_snapshot_hash=str(payload.get("expected_snapshot_hash") or ""),
            expires_at_ms=int(payload.get("expires_at_ms") or 0),
            broker_order_id=str(payload.get("broker_order_id") or "").strip() or None,
            coverage_fact=_wheel_coverage(repo, cfg, payload, batch, instant),
            new_intent_enabled=resolved["enabled_for_new_lifecycle"],
            account_configured=resolved["account_configured"],
            market=str(resolved.get("market") or ""),
            activation_descriptor=resolved.get("activation_descriptor"),
            policy_sha256=str(resolved.get("policy_sha256") or ""),
        )
        return result, [], meta

    return _wheel_result(_run)


def _wheel_call_linkage_tool(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        config_path, cfg, repo, meta = _wheel_runtime(payload)
        payload["runtime_root"] = str(payload.get("runtime_root") or config_path.parent)
        instant = _wheel_now_ms(payload)
        common = _wheel_common(payload, instant=instant)
        args = {
            **common,
            "call_lot_id": str(payload.get("call_record_id") or ""),
            "linkage_candidate_id": str(payload.get("linkage_candidate_id") or ""),
            "expected_input_hash": str(payload.get("expected_input_hash") or ""),
        }
        model = build_wheel_read_model(
            repo,
            str(payload.get("account") or ""),
            instant,
            market=str(payload.get("config_key") or ""),
        )
        _wheel_batch(model, payload.get("stock_lot_id"))
        if payload["action"] == "reject":
            result = reject_wheel_call_linkage(
                repo,
                **args,
                reason=str(payload.get("reason") or ""),
                market=str(payload.get("config_key") or ""),
            )
            return result, [], meta
        result = confirm_wheel_call_linkage(
            repo,
            **{key: value for key, value in args.items() if key != "as_of_ms"},
            config=cfg, runtime_root=repo.ledger_store.runtime_root,
        )
        return result, [], meta

    return _wheel_result(_run)


def _neutral_wheel_context(
    repo: Any,
    payload: Mapping[str, Any],
    *,
    instant: int,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    account = str(payload.get("account") or "")
    direction = str(payload.get("direction") or "").strip().lower()
    branch = _wheel_branch(
        build_wheel_read_model(
            repo,
            account,
            instant,
            market=str(payload.get("config_key") or ""),
        ),
        wheel_branch_id=payload.get("wheel_branch_id"),
        lot_id=payload.get("stock_lot_id"),
    )
    if branch.get("direction") != direction:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="Wheel branch direction mismatch",
        )
    common = {
        "account": account,
        "wheel_branch_id": branch["wheel_branch_id"],
        "direction": direction,
        "expected_batch_generation_hash": str(
            payload.get("expected_batch_generation_hash") or ""
        ),
        "request_id": str(payload.get("request_id") or ""),
        "actor": str(payload.get("actor") or ""),
        "market": str(payload.get("config_key") or ""),
        "apply_changes": bool(payload.get("apply", False)),
        "as_of_ms": instant,
    }
    return branch, direction, common


def _wheel_intent_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        config_path, cfg, repo, meta = _wheel_runtime(payload)
        payload["runtime_root"] = str(payload.get("runtime_root") or config_path.parent)
        instant = _wheel_now_ms(payload)
        branch, direction, common = _neutral_wheel_context(
            repo,
            payload,
            instant=instant,
        )
        capacity_fact = (
            _wheel_coverage(repo, cfg, payload, branch, instant)
            if direction == "call"
            else (_wheel_cash_capacity(repo, cfg, payload, branch, instant) if payload["action"] == "cancel" else {})
        )
        if payload["action"] == "cancel":
            result = cancel_wheel_intent(
                repo,
                **common,
                intent_id=str(payload.get("intent_id") or ""),
                broker_order_inactive_confirmed=bool(
                    payload.get("broker_order_inactive_confirmed", False)
                ),
                reason=str(payload.get("reason") or ""),
                capacity_fact=capacity_fact,
            )
            return result, [], meta
        snapshot_base = Path(
            str(payload.get("runtime_root") or config_path.parent)
        ).resolve()
        snapshot = load_wheel_candidate_snapshot(
            base=snapshot_base,
            run_id=str(payload.get("run_id") or ""),
            account=str(payload.get("account") or ""),
        )
        if direction == "put":
            capacity_fact = load_wheel_candidate_cash_fact(base=snapshot_base, snapshot=snapshot)
        resolved = resolve_wheel_config(
            cfg,
            str(payload.get("account") or ""),
            market=str(payload.get("config_key") or ""),
        )
        result = create_wheel_intent(
            repo,
            **common,
            candidate_snapshot=snapshot,
            current_strategy_policy_sha256=current_wheel_candidate_policy_hash(
                base=snapshot_base, run_id=str(payload.get("run_id") or ""),
                account=str(payload.get("account") or ""), config_path=config_path,
                config=cfg, snapshot=snapshot,
            ),
            final_candidate_id=str(payload.get("final_candidate_id") or ""),
            expected_snapshot_hash=str(payload.get("expected_snapshot_hash") or ""),
            expires_at_ms=int(payload.get("expires_at_ms") or 0),
            broker_order_id=str(payload.get("broker_order_id") or "").strip() or None,
            capacity_fact=capacity_fact,
            runtime_config=cfg,
            new_intent_enabled=resolved["enabled_for_new_lifecycle"],
            account_configured=resolved["account_configured"],
            activation_descriptor=resolved.get("activation_descriptor"),
            policy_sha256=str(resolved.get("policy_sha256") or ""),
        )
        return result, [], meta

    return _wheel_result(_run)


def _wheel_linkage_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        config_path, cfg, repo, meta = _wheel_runtime(payload)
        payload["runtime_root"] = str(payload.get("runtime_root") or config_path.parent)
        instant = _wheel_now_ms(payload)
        branch, direction, common = _neutral_wheel_context(
            repo,
            payload,
            instant=instant,
        )
        args = {
            **common,
            "option_lot_id": str(payload.get("option_record_id") or ""),
            "linkage_candidate_id": str(payload.get("linkage_candidate_id") or ""),
            "expected_input_hash": str(payload.get("expected_input_hash") or ""),
        }
        if payload["action"] == "reject":
            result = reject_wheel_linkage(
                repo,
                **args,
                reason=str(payload.get("reason") or ""),
            )
            return result, [], meta
        result = confirm_wheel_linkage(
            repo,
            **{key: value for key, value in args.items() if key not in {"market", "as_of_ms"}},
            config=cfg, runtime_root=repo.ledger_store.runtime_root,
        )
        return result, [], meta

    return _wheel_result(_run)


def _wheel_branch_decision_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        config_path, cfg, repo, meta = _wheel_runtime(payload)
        payload["runtime_root"] = str(payload.get("runtime_root") or config_path.parent)
        instant = _wheel_now_ms(payload)
        account = str(payload.get("account") or "")
        branch = _wheel_branch(
            build_wheel_read_model(
                repo,
                account,
                instant,
                market=str(payload.get("config_key") or ""),
            ),
            wheel_branch_id=payload.get("wheel_branch_id"),
            lot_id=payload.get("stock_lot_id"),
        )
        action = str(payload.get("action") or "")
        args: dict[str, Any] = {
            "account": account,
            "wheel_branch_id": branch["wheel_branch_id"],
            "decision": action,
            "expected_batch_generation_hash": str(
                payload.get("expected_batch_generation_hash") or ""
            ),
            "request_id": str(payload.get("request_id") or ""),
            "actor": str(payload.get("actor") or ""),
            "market": str(payload.get("config_key") or ""),
            "apply_changes": bool(payload.get("apply", False)),
            "as_of_ms": instant,
        }
        if action == "start":
            resolved = resolve_wheel_config(
                cfg,
                account,
                market=str(payload.get("config_key") or "") or None,
            )
            args.update(
                market=resolved.get("market"),
                activation_descriptor=resolved.get("activation_descriptor"),
                account_configured=resolved["account_configured"],
                policy_sha256=resolved.get("policy_sha256"),
            )
        result = wheel_application.decide_wheel_branch(repo, **args)
        return result, [], meta

    return _wheel_result(_run)


def _wheel_activation_tool(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    def _run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        action = str(payload.get("action") or "")
        market = str(payload.get("market") or "")
        account = str(payload.get("account") or "")
        result = wheel_application.change_wheel_activation(
            repo_root=repo_base(),
            action=action,
            market=market,
            account=account,
            config_path=payload.get("config_path"),
            config_key=payload.get("config_key") or market,
            data_config=payload.get("data_config"),
            runtime_root=payload.get("runtime_root"),
            expected_current_generation=payload.get("expected_current_generation"),
            request_id=payload.get("request_id"),
            actor=payload.get("actor"),
            expected_source_sha256=payload.get("expected_source_sha256"),
            apply_changes=bool(payload.get("apply", False)),
        )
        return result, [], {"repo_base": _mask_path_str(repo_base())}

    return _wheel_result(_run)


_OPTION_PERFORMANCE_BOT_ALL_SCOPE_MARKERS = frozenset({"all", ":all", "__omit__"})


def _normalize_option_performance_bot_input(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    for name in ("account", "broker"):
        value = normalized.get(name)
        if name not in normalized or not isinstance(value, str):
            continue
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{name} must be non-empty when provided")
        if stripped.lower() in _OPTION_PERFORMANCE_BOT_ALL_SCOPE_MARKERS:
            normalized.pop(name)
    as_of_date = normalized.get("as_of_date")
    if "as_of_date" in normalized and isinstance(as_of_date, str) and not as_of_date.strip():
        raise ValueError("as_of_date must be non-empty when provided")
    if normalized.get("basis") == "evaluation":
        if not any(k in normalized for k in EXACT_WINDOW_FIELDS):
            normalized.setdefault("period", "ytd")
        return normalized
    if is_v5_opening_cohort_payload(normalized):
        if not any(name in normalized for name in ("view", "limit", "cursor")):
            normalized["view"] = "summary"
        return normalized
    if not any(name in normalized for name in ("view", "group_by", "symbol", "limit", "cursor")):
        normalized["view"] = "summary"
    return normalized


_PERFORMANCE_BASIS_INPUT = {
    "type": "string", "enum": ["terminated", "cashflow", "opening_cohort", "evaluation"],
}


_PERFORMANCE_READ_INPUT = {
    "basis": _PERFORMANCE_BASIS_INPUT,
    "contract_version": {"type": "string", "enum": list(COHORT_V5_CONTRACT_VERSIONS)},
    "opening_start": {"type": ["string", "null"], "format": "date"},
    "opening_end": {"type": ["string", "null"], "format": "date"},
    "observation_date": {"type": ["string", "null"], "format": "date"},
    "leg_type": {"type": ["string", "null"], "enum": [*COHORT_LEG_TYPES, None]},
    "strategy": {"type": ["string", "null"], "enum": [*COHORT_STRATEGIES, None]},
    "eval_view": {"type": "string", "enum": list(EVALUATION_VIEWS)},
    "eval_strategy": {"type": "string", "enum": list(EVALUATION_STRATEGIES)},
    "eval_symbol": {"type": "string", "minLength": 1, "maxLength": 128},
    "window_kind": {"type": "string", "enum": ["statement", "observation"]},
    "start_at_ms": {"type": "integer", "minimum": 1},
    "end_at_ms": {"type": "integer", "minimum": 1},
    "view": {"type": "string", "enum": ["summary", "breakdowns", "groups", "rows"]},
    "group_by": {
        "type": ["string", "array"],
        "items": {"type": "string", "enum": list(COHORT_GROUP_BY_DIMENSIONS)},
        "description": (
            "Legacy v4 scalar breakdown (opening_years|opening_months|accounts|currencies|"
            "leg_types|attribution_strategies|parent_universes|symbols) or v5 opening_cohort "
            "array of grouping dimensions."
        ),
    },
    "symbol": {"type": "string", "minLength": 1, "maxLength": 128},
    "limit": {"type": "integer", "minimum": 1, "maximum": 40},
    "cursor": {"type": "string", "minLength": 1, "maxLength": 8192},
}


OPTION_PERFORMANCE_REPORT_TOOL = build_agent_tool(
    name="option_performance_report",
    catalog_summary="期权表现用 evaluation，默认今年按交易行为，另查策略和担保。原收益、对账、开仓批次保留。",
    description=(
        "Explicitly choose basis (never add or substitute across bases): "
        "terminated (default mtd, 本月已终结期权净收益 incl carry-in, excl stock); "
        "cashflow (period reconciliation only); "
        "opening_cohort v5 (pass contract_version='v5' or explicit opening_start/opening_end + optional observation_date/symbol/leg_type/strategy/group_by array; legacy calls keep v4); "
        "evaluation (YTD overall strategy & assigned-stock PnL, lead with behavior, separate strategy/collateral/capital via eval_view, exact window needs both ms bounds). "
        "Always disclose basis, accounts, window/observation cutoff, currency amounts, completion_rate & evidence gaps, and stock-PnL boundary. "
        "Use persisted event-time FX only; never estimate missing fees or infer historical config."
    ),
    requires=("runtime_config", "sqlite_data_config"),
    capabilities=("option_performance", "income_report", "option_positions", "read_only"),
    input_schema={
        "config_key": {"type": "string", "enum": ["us", "hk"], "description": "Market config"},
        "config_path": "optional explicit config path",
        "data_config": "optional explicit data config path",
        "account": "optional account; omitted aggregates all",
        "broker": "optional broker; omitted aggregates all",
        "period": {
            "type": "string",
            "enum": list(PERFORMANCE_PERIODS),
            "description": "mtd/ytd accept optional as_of_date; month/year require matching field.",
        },
        "as_of_date": {
            "type": ["string", "null"],
            "format": "date",
            "description": "Explicit cutoff for mtd/ytd and evaluation relative periods.",
        },
        "month": {
            "type": ["string", "null"],
            "pattern": "^\\d{4}-(0[1-9]|1[0-2])$",
            "description": "Required YYYY-MM only when period is month.",
        },
        "year": {
            "type": ["integer", "string", "null"],
            "description": "Required YYYY only when period is year.",
        },
        "include_rows": {"type": "boolean"},
        **_PERFORMANCE_READ_INPUT,
    },
    handler=_option_performance_report_tool,
    pure_read=True,
    safe_default_input={
        "config_key": "us",
        "period": "mtd",
        "include_rows": False,
    },
    examples=(
        {"input": {"period": "ytd", "as_of_date": "2026-07-17"}},
        {"input": {"period": "mtd", "include_rows": True}},
        {"input": {"period": "mtd", "basis": "cashflow"}},
        {"input": {"basis": "evaluation"}},
    ),
    output_contract=_OPTION_PERFORMANCE_OUTPUT_CONTRACT,
    output_contract_resolver=_option_performance_output_contract,
    bot_input_fields=(
        "config_key",
        "account",
        "broker",
        "period",
        "as_of_date",
        "month",
        "year",
        "basis",
        "contract_version",
        *COHORT_V5_TIME_FIELDS,
        *COHORT_V5_FILTER_FIELDS,
        "view",
        "group_by",
        "symbol",
        "limit",
        "cursor",
        *EVALUATION_FILTERS,
        *EXACT_WINDOW_FIELDS,
    ),
    bot_input_schema={
        "type": "object",
        "properties": {
            **_PERFORMANCE_READ_INPUT,
            "config_key": {"type": "string", "enum": ["us", "hk"]},
            "account": {"type": "string"},
            "broker": {"type": "string"},
            "period": {
                "type": "string",
                "enum": list(PERFORMANCE_PERIODS),
                "description": "month requires month, year requires year. Extra windows: evaluation only.",
            },
            "as_of_date": {
                "type": "string",
                "format": "date",
                "description": "Explicit only. Legacy only when period is mtd or ytd.",
            },
            "month": {
                "type": "string",
                "pattern": "^\\d{4}-(0[1-9]|1[0-2])$",
            },
            "year": {
                "type": ["integer", "string"],
            },
        },
        "additionalProperties": False,
    },
    bot_input_normalizer=_normalize_option_performance_bot_input,
)

OPTION_POSITIONS_READ_TOOL = build_agent_tool(
    name="option_positions_read",
    catalog_summary="读取授权账户的期权持仓、交易事件与最近平仓记录。",
    description=(
        "Read local lots/events/history, assigned stock, projection diagnostics. "
        "Local exposure: list,status=open; retain account/currency. Lots do not prove broker "
        "holdings, cash, or short capacity. Missing cash_secured_amount,market_price,margin_state are unknown, not zero. "
        "Canonical history: action=events,limit=1..20; descending trade time, signed-snapshot next_cursor, "
        "keep selectors unchanged. Above20: disclose limit and offer pages; never clamp. Report has_more or "
        "snapshot_exhausted. Missing/expired cursor: restart, possible overlaps. "
        "latest N closed trades: events,position_effect=close,limit=N; omit account for authorized-account total. "
        "expired_position_marked_open means local inconsistency, not broker settlement/assignment/liquidation/pending order. "
        "cash_secured_amount is assignment collateral, not profit/cash/loss. Only assigned-stock adds read-only price evidence. "
        "Put assignment P&L: action=assigned-stock with assignment_year/month or paired start/end dates. "
        "stock-only realized/unrealized P&L; stock fees, no options. "
        "Shanghai assignment cohort, current remainder/eligible price; omitted period defaults current YYYY-MM "
        "assignment_month (MTD). Include sold lots: status=all. Never fill as_of_ms for current valuation. "
        "Retain per-metric coverage/basis; ledger estimates are not verified broker holdings."
    ),
    requires=("runtime_config", "sqlite_data_config"),
    capabilities=("option_positions", "read_only", "ledger_diagnostics"),
    input_schema={
        "config_key": {"type": "string", "enum": ["us", "hk"], "description": "Market config"},
        "config_path": "optional explicit config path",
        "data_config": "optional explicit data config path",
        "action": {
            "type": ["string", "array"],
            "items": {"type": "string"},
            "description": "list|events|history|inspect|assigned-stock; legacy callers may pass a single-item list",
        },
        "broker": "optional broker name, preferred public field",
        "account": "optional account label",
        "status": {
            "type": ["string", "array"],
            "items": {"type": "string"},
            "description": "list-only open|close|all; legacy callers may pass a single-item list",
        },
        "query": "list-only structured PositionQuery: account/status/symbol/option_type/side/strike/expiration/limit; nonblank account overrides top-level account for quality checks and ledger reads",
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 500,
            "description": "Maximum rows: list allows 1-500; events allows 1-20",
        },
        "cursor": {
            "type": "string",
            "minLength": 1,
            "description": "Events-only opaque continuation cursor",
        },
        "include_total": {
            "type": "boolean",
            "description": "Events-only exact count over the frozen snapshot",
        },
        "position_effect": {
            "type": "string",
            "enum": ["close"],
            "description": "Events-only canonical close-effect filter",
        },
        "exp_within_days": {"type": "integer", "minimum": 0, "description": "List-only expiration horizon"},
        "expiration_month": "list-only optional YYYY-MM",
        "expiration_exact": "list-only optional YYYY-MM-DD",
        "expiration_before": "list-only optional YYYY-MM-DD inclusive",
        "expiration_after": "list-only optional YYYY-MM-DD inclusive",
        "record_id": "history/inspect selector",
        "symbol": "list/events/inspect selector",
        "option_type": "list/events/inspect put|call selector",
        "side": "list-only short|long selector",
        "strike": "list/events/inspect numeric selector",
        "exp": "events/inspect YYYY-MM-DD selector",
        "assignment_year": {"type": "integer", "minimum": 1, "maximum": 9999, "description": "Assigned Put stock cohort year; current year is Shanghai YTD, valued currently"},
        "assignment_month": {"type": "string", "pattern": r"^\d{4}-(0[1-9]|1[0-2])$", "description": "Assigned Put stock cohort YYYY-MM; current month is Shanghai MTD, valued currently"},
        "assignment_start_date": {"type": "string", "format": "date", "description": "Inclusive Shanghai assignment start date; requires assignment_end_date"},
        "assignment_end_date": {"type": "string", "format": "date", "description": "Inclusive Shanghai assignment end date; requires assignment_start_date"},
        "stock_lot_id": "assigned-stock selector",
        "quote_snapshots": "assigned-stock optional quote snapshot list/dict; supplying it disables implicit realtime refresh",
        "refresh_quotes": "assigned-stock optional bool; current queries refresh realtime OpenD spot by default, false disables it, true with historical as_of_ms is skipped",
        "opend_host": "assigned-stock refresh_quotes optional read-only diagnostic OpenD host override",
        "opend_port": "assigned-stock refresh_quotes optional read-only diagnostic OpenD port override",
        "as_of_ms": "assigned-stock optional as-of timestamp for quote snapshot selection",
    },
    handler=_option_positions_read_tool,
    pure_read=True,
    safe_default_input={"action": "list"},
    examples=(
        {"input": {"config_key": "us", "action": "list", "query": {"account": "lx", "status": "open"}}},
        {"input": {"config_key": "us", "action": "history", "record_id": "rec_xxx"}},
        {"input": {"config_key": "us", "action": "events", "position_effect": "close", "limit": 10}},
    ),
    output_contract={
        "schema_version": "option_positions_read.output",
        "payload_dependent": True,
        "evidence_type": "collection",
        "bounded_projection": "contract_fields",
        "coverage": "primary_rows",
        "freshness": "source_declared",
        "pagination": {"mode": "none"},
    },
    output_contract_resolver=_option_positions_output_contract,
    bot_input_fields=(
        "config_key", "action", "broker", "account", "status", "query", "limit",
        "exp_within_days", "expiration_month", "expiration_exact", "expiration_before",
        "expiration_after", "record_id", "symbol", "option_type", "side", "strike",
        "exp", "stock_lot_id", "refresh_quotes", "as_of_ms", "cursor", "include_total", "position_effect",
        "assignment_year", "assignment_month", "assignment_start_date", "assignment_end_date",
    ),
    bot_input_schema={
        "type": "object",
        "properties": {
            "config_key": {"type": "string", "enum": ["us", "hk"], "description": "Market config"},
            "action": {
                "type": "string",
                "enum": ["list", "events", "history", "inspect", "assigned-stock"],
                "description": "Evidence surface to read",
            },
            "broker": {"type": "string", "description": "Optional broker name"},
            "account": {"type": "string", "description": "Optional account label"},
            "status": {
                "type": "string",
                "enum": ["open", "close", "all"],
                "description": "Position status filter for action=list",
            },
            "query": {"type": "object", "description": "Structured list filter"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "description": "list: 1-500; events: 1-20",
            },
            "cursor": {
                "type": "string",
                "minLength": 1,
                "description": "Opaque events continuation cursor",
            },
            "include_total": {"type": "boolean"},
            "position_effect": {"type": "string", "enum": ["close"]},
            "exp_within_days": {"type": "integer", "minimum": 0},
            "expiration_month": {"type": "string", "pattern": r"^\d{4}-(0[1-9]|1[0-2])$"},
            "expiration_exact": {"type": "string", "format": "date"},
            "expiration_before": {"type": "string", "format": "date"},
            "expiration_after": {"type": "string", "format": "date"},
            "record_id": {"type": "string"},
            "symbol": {"type": "string"},
            "option_type": {"type": "string", "enum": ["put", "call"]},
            "side": {"type": "string", "enum": ["short", "long"]},
            "strike": {"type": "number"},
            "exp": {"type": "string", "format": "date"},
            "assignment_year": {"type": "integer", "minimum": 1, "maximum": 9999},
            "assignment_month": {"type": "string", "pattern": r"^\d{4}-(0[1-9]|1[0-2])$"},
            "assignment_start_date": {"type": "string", "format": "date"},
            "assignment_end_date": {"type": "string", "format": "date"},
            "stock_lot_id": {"type": "string"},
            "refresh_quotes": {"type": "boolean"},
            "as_of_ms": {"type": "integer"},
        },
        "allOf": [
            {
                "if": {
                    "properties": {"action": {"const": "events"}},
                    "required": ["action"],
                },
                "then": {"properties": {"limit": {"maximum": 20}}},
            },
            {
                "if": {
                    "anyOf": [
                        {"required": ["cursor"]},
                        {"required": ["include_total"]},
                        {"required": ["position_effect"]},
                    ]
                },
                "then": {
                    "properties": {
                        "action": {"const": "events"},
                        "limit": {"maximum": 20},
                    }
                },
            },
        ],
        "additionalProperties": False,
    },
    input_validator=_validate_option_positions_input,
    bot_input_normalizer=normalize_option_positions_read_input,
)


_WHEEL_COMMON_INPUT: dict[str, Any] = {
    "config_key": {
        "type": "string",
        "enum": ["us", "hk"],
        "required": True,
        "description": "Market runtime config",
    },
    "config_path": "optional explicit runtime config path",
    "data_config": "optional explicit portfolio data config path",
    "runtime_root": "optional explicit runtime root",
    "account": {"type": "string", "minLength": 1, "required": True},
    "stock_lot_id": {"type": "string", "minLength": 1, "required": True},
    "expected_batch_generation_hash": {
        "type": "string",
        "minLength": 1,
        "required": True,
    },
    "request_id": {"type": "string", "minLength": 1, "required": True},
    "actor": {"type": "string", "minLength": 1, "required": True},
    "as_of_ms": {"type": "integer", "minimum": 1},
    "apply": {"type": "boolean", "description": "default false previews only"},
    "confirm": {"type": "boolean", "description": "required true with apply=true"},
}

_WHEEL_WRITE_OUTPUT: dict[str, Any] = {
    "source_label": "OM 本地 SQLite Wheel ledger",
    "fact_fields": [
        "stock_lot_id",
        "event_id",
        "intent_id",
        "call_record_id",
        "request_id",
        "market",
        "status",
        "lifecycle_status_before",
        "lifecycle_status_after",
        "dry_run",
        "write_applied",
        "audit_id",
    ],
    "missing_data_fields": [],
    "freshness_fields": ["batch_generation_hash"],
}

_WHEEL_NEUTRAL_INPUT: dict[str, Any] = {
    "config_key": {
        "type": "string",
        "enum": ["us", "hk"],
        "required": True,
        "description": "Market runtime config",
    },
    "config_path": "optional explicit runtime config path",
    "data_config": "optional explicit portfolio data config path",
    "runtime_root": "optional explicit runtime root",
    "account": {"type": "string", "minLength": 1, "required": True},
    "direction": {
        "type": "string",
        "enum": ["call", "put"],
        "required": True,
    },
    "wheel_branch_id": "canonical Wheel branch id; mutually exclusive with stock_lot_id",
    "stock_lot_id": "legacy Call-only alias; mutually exclusive with wheel_branch_id",
    "expected_batch_generation_hash": {
        "type": "string",
        "minLength": 1,
        "required": True,
    },
    "request_id": {"type": "string", "minLength": 1, "required": True},
    "actor": {"type": "string", "minLength": 1, "required": True},
    "as_of_ms": {"type": "integer", "minimum": 1},
    "apply": {"type": "boolean", "description": "default false previews only"},
    "confirm": {"type": "boolean", "description": "required true with apply=true"},
}

_WHEEL_NEUTRAL_WRITE_OUTPUT: dict[str, Any] = {
    "source_label": "OM 本地 SQLite Wheel ledger",
    "fact_fields": [
        "wheel_branch_id",
        "direction",
        "option_record_id",
        "event_id",
        "intent_id",
        "request_id",
        "market",
        "status",
        "dry_run",
        "write_applied",
        "audit_id",
    ],
    "missing_data_fields": [],
    "freshness_fields": ["expected_batch_generation_hash"],
}

_WHEEL_BRANCH_INPUT: dict[str, Any] = {
    "config_key": {
        "type": "string",
        "enum": ["us", "hk"],
        "required": True,
        "description": "Market runtime config",
    },
    "config_path": "optional explicit runtime config path",
    "data_config": "optional explicit portfolio data config path",
    "runtime_root": "optional explicit runtime root",
    "account": {"type": "string", "minLength": 1, "required": True},
    "action": {
        "type": "string",
        "enum": ["start", "end"],
        "required": True,
    },
    "wheel_branch_id": "canonical Wheel branch id; mutually exclusive with stock_lot_id",
    "stock_lot_id": "legacy Call branch alias; mutually exclusive with wheel_branch_id",
    "expected_batch_generation_hash": {
        "type": "string",
        "minLength": 1,
        "required": True,
    },
    "request_id": {"type": "string", "minLength": 1, "required": True},
    "actor": {"type": "string", "minLength": 1, "required": True},
    "as_of_ms": {"type": "integer", "minimum": 1},
    "apply": {"type": "boolean", "description": "default false previews only"},
    "confirm": {"type": "boolean", "description": "required true with apply=true"},
}

_WHEEL_ACTIVATION_INPUT: dict[str, Any] = {
    "config_key": {"type": "string", "enum": ["us", "hk"]},
    "config_path": "optional explicit runtime config path",
    "data_config": "optional explicit portfolio data config path",
    "runtime_root": "optional explicit runtime root",
    "market": {
        "type": "string",
        "enum": ["us", "hk"],
        "required": True,
    },
    "account": {"type": "string", "minLength": 1, "required": True},
    "action": {
        "type": "string",
        "enum": ["status", "enable", "disable"],
        "required": True,
    },
    "expected_current_generation": {"type": "integer", "minimum": 0},
    "request_id": "required for enable or disable",
    "actor": "required for enable or disable",
    "expected_source_sha256": "required for apply enable or disable; copy from preview",
    "apply": {"type": "boolean", "description": "default false previews only"},
    "confirm": {"type": "boolean", "description": "required true with apply=true"},
}


def _wheel_write_requested(payload: dict[str, Any]) -> bool:
    return bool(payload.get("apply", False))


def _wheel_activation_write_requested(payload: dict[str, Any]) -> bool:
    return payload.get("action") != "status" and bool(payload.get("apply", False))


def _require_wheel_fields(payload: Mapping[str, Any], *fields: str) -> None:
    missing = [field for field in fields if payload.get(field) in (None, "")]
    if missing:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"missing required Wheel fields: {', '.join(missing)}",
        )
    if bool(payload.get("apply", False)) and payload.get("confirm") is not True:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="confirm=true is required when apply=true",
        )


def _validate_wheel_intent(payload: dict[str, Any]) -> None:
    if payload.get("action") == "create":
        _require_wheel_fields(
            payload,
            "run_id",
            "final_candidate_id",
            "expected_snapshot_hash",
            "expires_at_ms",
        )
        return
    _require_wheel_fields(
        payload,
        "intent_id",
        "reason",
        "broker_order_inactive_confirmed",
    )
    if payload.get("broker_order_inactive_confirmed") is not True:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="broker_order_inactive_confirmed=true is required for cancel",
        )


def _validate_wheel_linkage(payload: dict[str, Any]) -> None:
    required = ["call_record_id", "linkage_candidate_id", "expected_input_hash"]
    if payload.get("action") == "reject":
        required.append("reason")
    _require_wheel_fields(payload, *required)


def _validate_neutral_wheel_identity(payload: Mapping[str, Any]) -> None:
    branch_id = str(payload.get("wheel_branch_id") or "").strip()
    lot_id = str(payload.get("stock_lot_id") or "").strip()
    if bool(branch_id) == bool(lot_id):
        raise AgentToolError(
            code="INPUT_ERROR",
            message="Exactly one of wheel_branch_id or stock_lot_id is required",
        )
    if lot_id and payload.get("direction") != "call":
        raise AgentToolError(
            code="INPUT_ERROR",
            message="stock_lot_id is a legacy Call-only alias",
        )


def _validate_neutral_wheel_intent(payload: dict[str, Any]) -> None:
    _validate_neutral_wheel_identity(payload)
    _validate_wheel_intent(payload)


def _validate_neutral_wheel_linkage(payload: dict[str, Any]) -> None:
    _validate_neutral_wheel_identity(payload)
    required = ["option_record_id", "linkage_candidate_id", "expected_input_hash"]
    if payload.get("action") == "reject":
        required.append("reason")
    _require_wheel_fields(payload, *required)


def _validate_wheel_branch_decision(payload: dict[str, Any]) -> None:
    _require_wheel_fields(
        payload,
        "expected_batch_generation_hash",
        "request_id",
        "actor",
    )
    branch_id = str(payload.get("wheel_branch_id") or "").strip()
    lot_id = str(payload.get("stock_lot_id") or "").strip()
    if bool(branch_id) == bool(lot_id):
        raise AgentToolError(
            code="INPUT_ERROR",
            message="Exactly one of wheel_branch_id or stock_lot_id is required",
        )


def _validate_wheel_activation(payload: dict[str, Any]) -> None:
    config_key = str(payload.get("config_key") or "").strip().lower()
    market = str(payload.get("market") or "").strip().lower()
    if config_key and config_key != market:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="Wheel activation config_key must match market",
        )
    if payload.get("action") == "status":
        if bool(payload.get("apply", False)):
            raise AgentToolError(
                code="INPUT_ERROR",
                message="Wheel activation status does not accept apply=true",
            )
        return
    _require_wheel_fields(
        payload,
        "expected_current_generation",
        "request_id",
        "actor",
        *(
            ("expected_source_sha256",)
            if bool(payload.get("apply", False))
            else ()
        ),
    )


WHEEL_END_TOOL = build_agent_tool(
    name="wheel_end",
    description="Preview or manually end one Wheel lifecycle. Does not sell stock or close a Call.",
    requires=("runtime_config", "sqlite_data_config"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_wheel_event",),
    input_schema=dict(_WHEEL_COMMON_INPUT),
    handler=_wheel_end_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_require_wheel_fields,
    output_contract={"schema_version": "wheel_end.output.v1", **_WHEEL_WRITE_OUTPUT},
    allow_additional_input=False,
)

WHEEL_CALL_INTENT_TOOL = build_agent_tool(
    name="wheel_call_intent",
    description="Preview or create/cancel a local Wheel Call intent. Does not place or cancel broker orders.",
    requires=("runtime_config", "sqlite_data_config", "broker_holdings_read"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_wheel_event",),
    input_schema={
        **_WHEEL_COMMON_INPUT,
        "action": {
            "type": "string",
            "enum": ["create", "cancel"],
            "required": True,
        },
        "run_id": "create-only candidate run id",
        "final_candidate_id": "create-only final Wheel candidate id",
        "expected_snapshot_hash": "create-only candidate snapshot hash",
        "expires_at_ms": {"type": "integer", "minimum": 1},
        "broker_order_id": "create-only optional broker order id",
        "intent_id": "cancel-only intent id",
        "broker_order_inactive_confirmed": {"type": "boolean"},
        "reason": "cancel-only reason",
    },
    handler=_wheel_call_intent_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_validate_wheel_intent,
    output_contract={"schema_version": "wheel_call_intent.output.v1", **_WHEEL_WRITE_OUTPUT},
    allow_additional_input=False,
)

WHEEL_CALL_LINKAGE_TOOL = build_agent_tool(
    name="wheel_call_linkage",
    description="Preview or confirm/reject one exact Short Call to Wheel batch attribution.",
    requires=("runtime_config", "sqlite_data_config", "broker_holdings_read"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_trade_or_wheel_event",),
    input_schema={
        **_WHEEL_COMMON_INPUT,
        "action": {
            "type": "string",
            "enum": ["confirm", "reject"],
            "required": True,
        },
        "call_record_id": {"type": "string", "minLength": 1},
        "linkage_candidate_id": {"type": "string", "minLength": 1},
        "expected_input_hash": {"type": "string", "minLength": 1, "description": "confirm: trade_attribution_read prepare_confirmation=true input_hash; reject: linkage input_snapshot_hash"},
        "reason": "reject-only reason",
    },
    handler=_wheel_call_linkage_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_validate_wheel_linkage,
    output_contract={"schema_version": "wheel_call_linkage.output.v1", **_WHEEL_WRITE_OUTPUT},
    allow_additional_input=False,
)

WHEEL_INTENT_TOOL = build_agent_tool(
    name="wheel_intent",
    description=(
        "Preview or create/cancel one exact local Wheel Call or Put intent. "
        "Does not place or cancel broker orders."
    ),
    requires=("runtime_config", "sqlite_data_config", "broker_holdings_read"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_wheel_event",),
    input_schema={
        **_WHEEL_NEUTRAL_INPUT,
        "action": {
            "type": "string",
            "enum": ["create", "cancel"],
            "required": True,
        },
        "run_id": "create-only candidate run id",
        "final_candidate_id": "create-only final Wheel candidate id",
        "expected_snapshot_hash": "create-only candidate snapshot hash",
        "expires_at_ms": {"type": "integer", "minimum": 1},
        "broker_order_id": "create-only optional broker order id",
        "intent_id": "cancel-only intent id",
        "broker_order_inactive_confirmed": {"type": "boolean"},
        "reason": "cancel-only reason",
    },
    handler=_wheel_intent_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_validate_neutral_wheel_intent,
    output_contract={"schema_version": "wheel_intent.output.v1", **_WHEEL_NEUTRAL_WRITE_OUTPUT},
    allow_additional_input=False,
)

WHEEL_LINKAGE_TOOL = build_agent_tool(
    name="wheel_linkage",
    description=(
        "Preview or confirm/reject one exact Short Call or Put Wheel attribution. "
        "Does not place or close broker orders."
    ),
    requires=("runtime_config", "sqlite_data_config", "broker_holdings_read"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_trade_or_wheel_event",),
    input_schema={
        **_WHEEL_NEUTRAL_INPUT,
        "action": {
            "type": "string",
            "enum": ["confirm", "reject"],
            "required": True,
        },
        "option_record_id": {"type": "string", "minLength": 1},
        "linkage_candidate_id": {"type": "string", "minLength": 1},
        "expected_input_hash": {"type": "string", "minLength": 1, "description": "confirm: trade_attribution_read prepare_confirmation=true input_hash; reject: linkage input_snapshot_hash"},
        "reason": "reject-only reason",
    },
    handler=_wheel_linkage_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_validate_neutral_wheel_linkage,
    output_contract={"schema_version": "wheel_linkage.output.v1", **_WHEEL_NEUTRAL_WRITE_OUTPUT},
    allow_additional_input=False,
)

WHEEL_BRANCH_DECISION_TOOL = build_agent_tool(
    name="wheel_branch_decision",
    description="Preview or start/end one exact local Wheel branch. Does not place or close broker orders.",
    requires=("runtime_config", "sqlite_data_config"),
    capabilities=("wheel", "local_write"),
    side_effects=("appends_wheel_event",),
    input_schema=_WHEEL_BRANCH_INPUT,
    handler=_wheel_branch_decision_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_write_requested,
    input_validator=_validate_wheel_branch_decision,
    output_contract={
        "schema_version": "wheel_branch_decision.output.v1",
        "source_label": "OM 本地 SQLite Wheel ledger",
        "fact_fields": [
            "wheel_branch_id",
            "event_id",
            "request_id",
            "market",
            "expected_batch_generation_hash",
            "lifecycle_status_after",
            "status",
            "dry_run",
            "write_applied",
            "audit_id",
        ],
        "missing_data_fields": [],
        "freshness_fields": ["expected_batch_generation_hash"],
    },
    allow_additional_input=False,
)

WHEEL_ACTIVATION_TOOL = build_agent_tool(
    name="wheel_activation",
    description="Read, preview, enable, or disable one local market/account Wheel activation window.",
    requires=("runtime_config", "sqlite_data_config"),
    capabilities=("wheel", "local_write"),
    side_effects=(
        "writes_wheel_activation_window",
        "writes_config_yaml",
        "publishes_generated_runtime_configs",
    ),
    input_schema=_WHEEL_ACTIVATION_INPUT,
    handler=_wheel_activation_tool,
    read_only=False,
    risk_level="local_write",
    requires_confirm=True,
    requires_env=("OM_AGENT_ENABLE_WRITE_TOOLS=true for apply=true",),
    safe_default_input={"apply": False},
    write_request_predicate=_wheel_activation_write_requested,
    input_validator=_validate_wheel_activation,
    output_contract={
        "schema_version": "wheel_activation.output.v1",
        "source_label": "OM canonical YAML, runtime JSON, and SQLite Wheel activation windows",
        "fact_fields": [
            "action",
            "market",
            "account",
            "status",
            "current_window",
            "latest_window",
            "window_receipt",
            "expected_config_descriptor",
            "expected_source_sha256",
            "paths",
            "config_audit",
            "readiness",
            "ready",
            "enabled_for_new_lifecycle",
            "monitoring_gate",
            "reason_code",
            "membership",
            "source_status",
            "storage_status",
            "pending_authoring_journal",
            "policy_drift",
            "remediation_command",
            "original_request",
            "recovered_transactions",
            "failure_phase",
            "readback_status",
            "retry_hint",
            "request_id",
            "actor",
            "request_hash",
            "idempotent",
            "dry_run",
            "write_applied",
            "audit_id",
        ],
        "missing_data_fields": [],
        "freshness_fields": [
            "expected_source_sha256",
            "config_audit.source_revision.before_sha256",
            "config_audit.source_revision.after_sha256",
            "expected_config_descriptor.generation",
            "expected_config_descriptor.policy_sha256",
            "current_window.generation",
            "current_window.policy_sha256",
            "latest_window.generation",
        ],
    },
    allow_additional_input=False,
)

from src.application.trades.attribution import trade_attribution_read

TRADE_ATTRIBUTION_READ_TOOL = build_agent_tool(
    name="trade_attribution_read",
    description="只读查看当前账户成交归属；prepare_confirmation=true 时观察当前容量，生成确认所需的完整 input_hash。",
    handler=trade_attribution_read,
    requires=(),
    pure_read=True,
    allow_additional_input=False,
    bot_input_fields=("config_key", "account", "symbol", "execution_key", "status", "cursor", "limit"),
    capabilities=("positions",),
    input_schema={
        "config_key": {"type": "string", "enum": ["us", "hk"]},
        "config_path": "host supplied runtime config path",
        "prepare_confirmation": {"type": "boolean", "description": "Observe current capacity to prepare a confirmation input_hash; false keeps the default local-only read."},
        "account": {"type": "string", "required": True, "minLength": 1},
        "execution_key": "optional canonical execution identity",
        "symbol": "optional canonical underlying symbol",
        "status": "optional attribution status", "cursor": "optional opaque filter-bound continuation cursor",
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    output_contract={"schema_version": "trade_attribution_read.v1", "evidence_type": "collection",
                     "bounded_projection": "contract_fields", "coverage": "source_declared",
                     "freshness": "source_declared", "pagination": {"mode": "keyset"},
                     "primary_rows": "rows", "row_count_field": "returned_count",
                     "model_preview_fields": ["account", "market", "rows", "next_cursor", "evidence_complete"],
                     "model_value_fields": ["account", "market", "rows", "next_cursor", "evidence_complete"],
                     "fact_fields": ["rows"], "missing_data_fields": ["rows[].reason_codes"]},
)

TOOLS: tuple[AgentTool, ...] = (
    TRADE_ATTRIBUTION_READ_TOOL,
    OPTION_PERFORMANCE_REPORT_TOOL,
    OPTION_POSITIONS_READ_TOOL,
    WHEEL_END_TOOL,
    WHEEL_CALL_INTENT_TOOL,
    WHEEL_CALL_LINKAGE_TOOL,
    WHEEL_INTENT_TOOL,
    WHEEL_LINKAGE_TOOL,
    WHEEL_BRANCH_DECISION_TOOL,
    WHEEL_ACTIVATION_TOOL,
)


__all__ = [
    "OPTION_PERFORMANCE_REPORT_TOOL",
    "OPTION_POSITIONS_READ_TOOL",
    "WHEEL_ACTIVATION_TOOL",
    "WHEEL_BRANCH_DECISION_TOOL",
    "WHEEL_CALL_INTENT_TOOL",
    "WHEEL_CALL_LINKAGE_TOOL",
    "WHEEL_END_TOOL",
    "WHEEL_INTENT_TOOL",
    "WHEEL_LINKAGE_TOOL",
    "TOOLS",
]
