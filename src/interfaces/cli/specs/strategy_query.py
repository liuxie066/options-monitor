"""Lightweight declarative specifications for candidates, receipts, withdrawals, portfolio, scheduler, and sell-put-cash."""
from __future__ import annotations

from domain.domain.portfolio_query_enums import (
    ASSIGNMENT_SCENARIOS,
    PORTFOLIO_GREEKS_SOURCE_MODES as GREEKS_STRESS_SOURCE_MODES,
)
from src.interfaces.cli.command_spec import (
    OMIT,
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_candidates_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="candidates",
        kind="resource_group",
        description="Query option candidates and explain candidate ranking or filtering.",
        help="query option candidates and explain ranking or filtering",
        subparser_dest="candidates_command",
        actions=(
            ActionSpec(
                name="query",
                command="om candidates query",
                description="Query live or closed-market reference option candidates for 1..5 queries.",
                help="query live or closed-market reference option candidates",
                stage1_tool="option_candidates",
                parameters=(
                    ParamSpec("symbol", ("--symbol",), default=None, description="Single-query symbol."),
                    ParamSpec("strategy", ("--strategy",), enum=("short_put", "short_call"), default=None, description="Single-query strategy."),
                    ParamSpec("strike", ("--strike",), "number", default=None),
                    ParamSpec("max_abs_delta", ("--max-abs-delta",), "number", default=None),
                    ParamSpec("dte", ("--dte",), default=None, description="DTE range as MIN,MAX.", help="inclusive DTE range MIN,MAX"),
                    ParamSpec("queries_json", ("--queries-json",), default=None, description="JSON list of 1..5 query objects.", help="JSON list of 1..5 query objects"),
                    ParamSpec("request_file", ("--request-file",), default=None, description="Path to JSON payload containing queries.", help="JSON file with queries list or {queries: [...]}"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="read_only",
                    network_dependencies=("opend_local_gateway",),
                    linkages=("May refresh local quote cache / rate-gate counters when live market quotes are queried.",),
                ),
                examples=("om candidates query --symbol NVDA --strategy short_put --json",),
            ),
            ActionSpec(
                name="rank-explain",
                command="om candidates rank-explain",
                description="Explain candidate ranking for an authorized account.",
                help="explain candidate ranking from a sealed opening snapshot",
                stage1_tool="candidate_rank_explain",
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("mode", ("--mode",), enum=("put", "call", "all"), default="all"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("top_n", ("--top-n",), "integer", default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=None),
                    ParamSpec("cursor", ("--cursor",), default=None),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om candidates rank-explain --account lx --config-key us --json",),
            ),
            ActionSpec(
                name="filter-explain",
                command="om candidates filter-explain",
                description="Explain why contracts for a symbol were filtered out.",
                help="explain why contracts were filtered out",
                stage1_tool="candidate_filter_explain",
                parameters=(
                    ParamSpec("symbol", ("--symbol",), required=True),
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                    ParamSpec("conversation_id", ("--conversation-id",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=None),
                    ParamSpec("cursor", ("--cursor",), default=None),
                    ParamSpec("rule", ("--rule",), default=None),
                    ParamSpec("function", ("--function",), default=None),
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("run_selector", ("--run-selector",), enum=("latest", "latest_notification"), default=None),
                    ParamSpec("notification_date", ("--notification-date",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om candidates filter-explain --symbol NVDA --account lx --config-key us --json",),
            ),
        ),
    )


def get_receipts_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="receipts",
        kind="resource_group",
        description="Read persisted trade, monitor, and scheduled notification receipts.",
        help="read persisted trade, monitor, and scheduled receipts",
        subparser_dest="receipts_command",
        actions=(
            ActionSpec(
                name="read",
                command="om receipts read",
                description="Read paginated trade, monitor, or scheduled delivery receipts.",
                help="query retained receipts with signed cursor pagination",
                stage1_tool="receipt_read",
                parameters=(
                    ParamSpec("type", ("--type",), enum=("trade", "monitor", "scheduled"), default=None),
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), default=None, schema_enum=("US", "HK")),
                    ParamSpec("start_time", ("--start-time",), default=None),
                    ParamSpec("end_time", ("--end-time",), default=None),
                    ParamSpec("deal_id", ("--deal-id",), default=None),
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("event_id", ("--event-id",), default=None),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=10, schema_default=OMIT),
                    ParamSpec("cursor", ("--cursor",), default=None),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om receipts read --type monitor --account lx --market US --json",),
            ),
        ),
    )


def get_withdrawals_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="withdrawals",
        kind="resource_group",
        description="Preview and apply withdrawal reserve corrections.",
        help="manage withdrawal reservation corrections",
        subparser_dest="withdrawals_command",
        actions=(
            ActionSpec(
                name="correct",
                command="om withdrawals correct",
                description="Preview or apply a withdrawal reserve correction (settle, restore, or cancel).",
                help="preview or apply a withdrawal reservation correction",
                stage1_tool="withdrawal_correct",
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("record_id", ("--record-id",), required=True),
                    ParamSpec("action", ("--action",), enum=("settle", "restore", "cancel"), required=True),
                    ParamSpec("reason", ("--reason",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("flow_ids", ("--flow-id",), "array[string]", action="append", dest="flow_ids", default=None, description="Repeatable broker flow IDs (for settle)."),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("expected_hash", ("--expected-hash",), default=None, description="Preview hash required when applying."),
                    ParamSpec("operation_id", ("--operation-id",), default=None, description="Idempotency operation ID required when applying."),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    network_dependencies=("pm_loopback_api (when --action settle)", "opend_local_gateway (when --action settle)"),
                    default_write_behavior="preview_by_default",
                    affects=("output_shared/state/withdrawal_reserve.sqlite",),
                    linkages=("Preview never forwards expected_hash; apply verifies preview_hash, operation_id, and live record state in transaction.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-hash", "--operation-id"),
                    optimistic_lock="preview_hash_and_operation_id",
                    readback_commands=("om sell-put-cash --account <account> --json",),
                ),
                examples=("om withdrawals correct --account lx --record-id rec_1 --action restore --reason fix --actor agent --json",),
            ),
        ),
    )


def get_portfolio_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="portfolio",
        kind="resource_group",
        description="Read-only portfolio context, assignment scenarios, and Greeks stress grids.",
        help="read-only cross-product portfolio analysis",
        subparser_dest="portfolio_command",
        actions=(
            ActionSpec(
                name="context",
                command="om portfolio context",
                description="Load account portfolio context (cash, holdings, collateral) with local cache update.",
                help="load account portfolio context (cash, holdings, collateral) with local cache update",
                stage1_tool="get_portfolio_context",
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("data_config", ("--data-config",), default=None),
                    ParamSpec("broker", ("--broker",), default=None),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="read_with_local_cache",
                    mutating=False,
                    network_dependencies=("opend_local_gateway",),
                    affects=("output_shared/agent_tools/portfolio_context_state",),
                ),
                examples=("om portfolio context --account lx --config-key us --json",),
            ),
            ActionSpec(
                name="assignment-scenario",
                command="om portfolio assignment-scenario",
                description="Project selected open short options as assigned across accounts.",
                help="project selected open short options as assigned",
                stage1_tool="portfolio_assignment_scenario",
                parameters=(
                    ParamSpec("accounts", ("--accounts",), "array[string]", nargs="+", required=True, help="OM account labels, for example: --accounts lx sy"),
                    ParamSpec("scenario", ("--scenario",), enum=ASSIGNMENT_SCENARIOS, default="all_short", help="assignment assumption (default: all_short)"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text", help="output format (default: text)"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only", network_dependencies=("opend_local_gateway", "pm_loopback_api")),
                examples=("om portfolio assignment-scenario --accounts lx --scenario all_short --json",),
            ),
            ActionSpec(
                name="risk-grid",
                command="om portfolio risk-grid",
                description="Account-level portfolio Greeks (1-sigma) and 2D stress grid.",
                help="read-only account-level portfolio Greeks (1σ) and 2D stress grid",
                stage1_tool="portfolio_greeks_stress",
                parameters=(
                    ParamSpec("account", ("--account",), required=True, help="OM account label (e.g. lx)"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default="us", help="market config key"),
                    ParamSpec("source_mode", ("--source-mode",), enum=GREEKS_STRESS_SOURCE_MODES, default="live_read", help="evidence source mode: live_read or frozen_run"),
                    ParamSpec("run_id", ("--run-id",), default=None, help="sealed run_id for frozen_run mode"),
                    ParamSpec("allow_closed_market_reference", ("--allow-closed-market-reference",), "boolean", action="store_true", default=False, help="mark live_read query as closed_market_reference"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text", help="output format (default: text)"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only", network_dependencies=("opend_local_gateway (when live_read)",)),
                examples=("om portfolio risk-grid --account lx --config-key us --json",),
            ),
        ),
    )


def get_scheduler_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="scheduler",
        kind="hybrid",
        description="Evaluate schedule decisions directly or query read-only scheduler status and deployment tasks.",
        help="scan scheduler / frequency controller",
        subparser_dest="scheduler_command",
        direct_invocation=ActionSpec(
            name="",
            command="om scheduler",
            description="Evaluate schedule window or mark scheduler state directly.",
            parameters=(
                ParamSpec("config", ("--config",), required=True),
                ParamSpec("state_dir", ("--state-dir",), default=None),
                ParamSpec("state", ("--state",), default=None),
                ParamSpec("schedule_key", ("--schedule-key",), default="schedule"),
                ParamSpec("account", ("--account",), default=None),
                ParamSpec("run_if_due", ("--run-if-due",), "boolean", action="store_true", hidden=True),
                ParamSpec("mark_notified", ("--mark-notified",), "boolean", action="store_true", default=False),
                ParamSpec("mark_scanned", ("--mark-scanned",), "boolean", action="store_true", default=False),
                ParamSpec("jsonl", ("--jsonl",), "boolean", action="store_true", default=False),
                ParamSpec("force", ("--force",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                default_write_behavior="read_only_unless_mark_flags",
                affects=("output_shared/state/scheduler_state.json (when --mark-notified or --mark-scanned is passed)",),
                linkages=("Read-only unless --mark-notified or --mark-scanned is passed, which mutates scheduler_state.json.",),
                readback_commands=("om scheduler status --config <config_path> --json",),
                write_contract_fields=(),
            ),
            examples=("om scheduler --config config.us.json --json",),
        ),
        actions=(
            ActionSpec(
                name="status",
                command="om scheduler status",
                description="Read-only scheduler window and target evaluation.",
                help="read-only scheduler window and target evaluation",
                stage1_tool="scheduler_status",
                parameters=(
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("state_dir", ("--state-dir",), default=None),
                    ParamSpec("state", ("--state",), default=None),
                    ParamSpec("schedule_key", ("--schedule-key",), default=None, schema_default="schedule"),
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("force", ("--force",), "boolean", action="store_true", default=False),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om scheduler status --config-key us --json",),
            ),
            ActionSpec(
                name="tasks",
                command="om scheduler tasks",
                description="Inspect deployment-level scheduled tasks and configured/enabled/active status.",
                help="list deployment-level scheduled tasks and enabled/active status",
                stage1_tool="scheduled_tasks_read",
                parameters=(
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om scheduler tasks --config-key us --json",),
            ),
        ),
    )


def get_sell_put_cash_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="sell-put-cash",
        kind="single_command",
        description="Query CSP collateral usage and available cash headroom.",
        help="query cash headroom for sell-put",
        direct_invocation=ActionSpec(
            name="",
            command="om sell-put-cash",
            description="Query CSP collateral usage and available cash headroom.",
            stage1_tool="query_cash_headroom",
            parameters=(
                ParamSpec("config", ("--config", "--config-path"), dest="config", default=None),
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                ParamSpec("data_config", ("--data-config",), default=None),
                ParamSpec("broker", ("--broker",), dest="broker", default=None, description="Explicit broker name (e.g. 富途/长桥). Defaults to account config when omitted; does not accept market tokens."),
                ParamSpec("market", ("--market",), dest="market", default=None, description="Legacy compatibility alias accepting market code (us/hk) or broker name. Defaults to account config when omitted."),
                ParamSpec("account", ("--account",), default=None),
                ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                ParamSpec("top", ("--top",), "integer", default=10),
                ParamSpec("no_exchange_rates", ("--no-exchange-rates",), "boolean", action="store_true", default=False),
                ParamSpec("out_dir", ("--out-dir",), default=None),
            ),
            output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
            side_effects=SideEffectsSpec(
                mode="read_with_local_cache",
                mutating=False,
                network_dependencies=("opend_local_gateway",),
                affects=("out_dir", "output_shared/state/exchange_rates_cache.json"),
                linkages=("May create out_dir and refresh local FX/cash caches; does not modify option-position ledger.",),
            ),
            examples=("om sell-put-cash --config-key us --account lx --json",),
        ),
    )


__all__ = [
    "get_candidates_spec",
    "get_portfolio_spec",
    "get_receipts_spec",
    "get_scheduler_spec",
    "get_sell_put_cash_spec",
    "get_withdrawals_spec",
]
