"""Lightweight declarative specifications for scan, close-advice, position-advice, notify, daily-brief, and decision-history."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    OMIT,
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_scan_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="scan",
        kind="single_command",
        description="Run opportunity scan and write local scan reports without sending notifications.",
        help="run opportunity scan",
        direct_invocation=ActionSpec(
            name="",
            command="om scan",
            description="Run opportunity scan and write local scan reports without sending notifications.",
            stage1_tool="scan_opportunities",
            parameters=(
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                ParamSpec("data_config", ("--data-config",), default=None),
                ParamSpec("symbols", ("--symbols",), default=None, description="Comma-separated symbol whitelist.", help="comma-separated symbols"),
                ParamSpec("top_n", ("--top-n",), "integer", default=None),
                ParamSpec("no_context", ("--no-context",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(
                default="json",
                envelope_kind="om_envelope",
                response_fields=("schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"),
            ),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                network_dependencies=("opend_local_gateway",),
                default_write_behavior="writes_unless_dry_run",
                affects=("output_shared/agent_tools/reports/symbols_summary.csv",),
                linkages=("Does not send notifications; writes local scan report artifacts only.",),
                readback_commands=("om status --json",),
                write_contract_fields=(),
            ),
            examples=("om scan --config-key us --json",),
        ),
    )


def get_close_advice_spec() -> CommandGroupSpec:
    from src.interfaces.cli.specs.accounts_config import get_feature_configure_action

    return CommandGroupSpec(
        name="close-advice",
        kind="resource_group",
        description="Read persisted Close Advice or configure scheduled Close Advice.",
        help="read persisted Close Advice or configure the scheduled Close Advice feature",
        subparser_dest="close_advice_command",
        actions=(
            ActionSpec(
                name="read",
                command="om close-advice read",
                description="Read persisted Close Advice recommendations with optional filters.",
                help="read persisted close-advice recommendations",
                stage1_tool="close_advice_read",
                parameters=(
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("market_scope", ("--market-scope",), enum=("us", "hk", "all"), default=None),
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("option_type", ("--option-type",), enum=("put", "call"), default=None),
                    ParamSpec("side", ("--side",), enum=("buy", "sell", "short", "long"), default=None, schema_enum=("buy", "sell")),
                    ParamSpec("strike", ("--strike",), "number", default=None),
                    ParamSpec("expiration", ("--expiration",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=None),
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("runs_root", ("--runs-root",), default=None),
                    ParamSpec("report_path", ("--report-path",), default=None),
                    ParamSpec("csv_path", ("--csv-path",), default=None),
                    ParamSpec("output_dir", ("--output-dir",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om close-advice read --config-key us --json",),
            ),
            get_feature_configure_action("close-advice"),
        ),
    )


def get_position_advice_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="position-advice",
        kind="resource_group",
        description="Read persisted position advice or evaluate ad-hoc positions and roll candidates.",
        help="持仓评估与建议",
        subparser_dest="position_advice_command",
        actions=(
            ActionSpec(
                name="read",
                command="om position-advice read",
                description="Read persisted position advice (close / roll_up / roll_down) from local Daily Decision Briefs.",
                help="读取已落盘的持仓平仓/移仓建议（只读）",
                stage1_tool="position_advice_read",
                parameters=(
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), default=None, schema_enum=("US", "HK")),
                    ParamSpec("action", ("--action",), enum=("close", "roll_up", "roll_down"), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om position-advice read --account lx --market US --json",),
            ),
            ActionSpec(
                name="evaluate",
                command="om position-advice evaluate",
                description="Evaluate ledger selections or ad-hoc positions from --request-file without writing ledger or notifying.",
                help="评估账本选择或临时持仓，不写账本、不通知",
                stage1_tool="position_advice_evaluate",
                parameters=(
                    ParamSpec("request_file", ("--request-file",), required=True, help="JSON: account plus symbols/lot_ids/contracts, or positions"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text", help="人工展示（默认）或原业务 JSON；其他命令保留各自默认格式"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="read_with_isolated_report",
                    network_dependencies=("opend_local_gateway",),
                    affects=("isolated per-request report directory",),
                ),
                examples=("om position-advice evaluate --request-file req.json --json",),
            ),
            ActionSpec(
                name="roll-down",
                command="om position-advice roll-down",
                description="Evaluate short put roll-down candidates from --request-file.",
                help="查询已有 short put 向下移仓候选，不下单、不写账本、不通知",
                stage1_tool="short_put_roll_candidates",
                parameters=(
                    ParamSpec("request_file", ("--request-file",), required=True, help="JSON: 必填 account、lot_id、max_new_expiration（无默认）；可选 min_new_strike > 0、limit 1..50（默认 10）"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text", help="人工展示（默认）或原业务 JSON"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="read_with_isolated_report",
                    network_dependencies=("opend_local_gateway",),
                    affects=("isolated per-request report directory",),
                ),
                examples=("om position-advice roll-down --request-file roll.json --json",),
            ),
            ActionSpec(
                name="roll-up",
                command="om position-advice roll-up",
                description="Evaluate covered call roll-up candidates from --request-file.",
                help="查询 Covered Call 上滚候选与净支出，不下单、不写账本、不通知",
                stage1_tool="covered_call_roll_candidates",
                parameters=(
                    ParamSpec("request_file", ("--request-file",), required=True, help="JSON: 必填 account、lot_id、max_new_expiration；可选 max_new_strike > 旧 strike、limit 1..50"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text", help="人工展示（默认）或原业务 JSON"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="read_with_isolated_report",
                    network_dependencies=("opend_local_gateway",),
                    affects=("isolated per-request report directory",),
                ),
                examples=("om position-advice roll-up --request-file roll_up.json --json",),
            ),
        ),
    )


def get_notify_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="notify",
        kind="resource_group",
        description="Preview Daily Decision Brief notifications and read notification perception events.",
        help="notification helpers",
        subparser_dest="notify_command",
        actions=(
            ActionSpec(
                name="preview",
                command="om notify preview",
                description="Preview a persisted Daily Decision Brief notification payload.",
                help="preview a persisted Daily Decision Brief",
                stage1_tool="preview_notification",
                parameters=(
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), default=None, schema_enum=("US", "HK")),
                    ParamSpec("date", ("--date",), default=None),
                    ParamSpec("revision", ("--revision",), "integer", default=None),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om notify preview --account lx --market US --json",),
            ),
            ActionSpec(
                name="perception",
                command="om notify perception",
                description="Read notification perception events, freshness, and warnings.",
                help="read notification perception events from audit artifacts",
                stage1_tool="notification_perception_read",
                parameters=(
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("conversation_id", ("--conversation-id",), default=None),
                    ParamSpec("event_kind", ("--event-kind",), default=None),
                    ParamSpec("start_utc", ("--start-utc",), default=None),
                    ParamSpec("end_utc", ("--end-utc",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=10, schema_default=OMIT),
                    ParamSpec("cursor", ("--cursor",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om notify perception --limit 10 --json",),
            ),
        ),
    )


def get_daily_brief_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="daily-brief",
        kind="resource_group",
        description="Read persisted Daily Decision Briefs.",
        help="read the canonical local Daily Decision Brief without refreshing or sending",
        subparser_dest="daily_brief_command",
        actions=(
            ActionSpec(
                name="latest",
                command="om daily-brief latest",
                description="Read the latest persisted Daily Decision Brief without refreshing or sending.",
                help="read the latest available brief",
                stage1_tool="daily_decision_brief_read",
                parameters=(
                    ParamSpec("account", ("--account",), default=None, help="optional account label; omitted reads all enabled accounts"),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), default=None, schema_enum=("US", "HK"), help="optional market; omitted reads all"),
                    ParamSpec("section", ("--section",), default=None, help="optional bounded report section"),
                    ParamSpec("cursor", ("--cursor",), default=None, help="optional pagination cursor"),
                    ParamSpec("json", ("--json",), "boolean", action="store_true", hidden=True, help="print structured JSON instead of Markdown"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om daily-brief latest --account lx --market US --json",),
            ),
            ActionSpec(
                name="day",
                command="om daily-brief day",
                description="Read a specific trading-day Daily Decision Brief.",
                help="read a trading-day brief",
                stage1_tool="daily_decision_brief_read",
                parameters=(
                    ParamSpec("account", ("--account",), required=True, help="account label such as lx"),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), required=True, schema_enum=("US", "HK"), help="explicit market for historical queries"),
                    ParamSpec("date", ("--date",), dest="market_trading_date", required=True, help="market trading date YYYY-MM-DD"),
                    ParamSpec("revision", ("--revision",), "integer", default=None, help="exact non-negative revision"),
                    ParamSpec("section", ("--section",), default=None, help="optional bounded report section"),
                    ParamSpec("cursor", ("--cursor",), default=None, help="optional pagination cursor"),
                    ParamSpec("json", ("--json",), "boolean", action="store_true", hidden=True, help="print structured JSON instead of Markdown"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om daily-brief day --account lx --market US --date 2026-07-21 --json",),
            ),
        ),
    )


def get_decision_history_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="decision-history",
        kind="resource_group",
        description="Query persisted decision history or import legacy history.",
        help="decision history query and migration",
        subparser_dest="history_command",
        actions=(
            ActionSpec(
                name="read",
                command="om decision-history read",
                description="Query persisted decision history with full account/market authority and signed cursor binding (requires --config-key or --config-path).",
                help="read immutable decision history with scope verification",
                stage1_tool="decision_history_read",
                required_one_of=(("--config-key", "--config-path"),),
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), required=True, schema_enum=("US", "HK")),
                    ParamSpec("start_date", ("--start-date",), required=True),
                    ParamSpec("end_date", ("--end-date",), required=True),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("futu_account_id", ("--futu-account-id",), default=None),
                    ParamSpec("broker_id", ("--broker-id",), default=None),
                    ParamSpec("broker_account_id", ("--broker-account-id",), default=None),
                    ParamSpec("trade_env", ("--trade-env",), default=None),
                    ParamSpec("cursor", ("--cursor",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=10),
                    ParamSpec("reference_json", ("--reference-json",), default=None),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None, description="Config key (us/hk); provide --config-key or --config-path."),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None, description="Explicit runtime config path; provide --config-key or --config-path."),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om decision-history read --account lx --market US --config-path <config_path> --start-date 2026-07-01 --end-date 2026-07-31 --json",),
            ),
            ActionSpec(
                name="import",
                command="om decision-history import",
                description="Preview or apply legacy JSON decision history import.",
                help="preview verified legacy JSON import; writes only with --apply and --preview-hash",
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("market", ("--market",), enum=("US", "HK", "us", "hk"), required=True, schema_enum=("US", "HK")),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("preview_hash", ("--preview-hash",), default=None),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("output_shared/state/decision_history.sqlite",),
                    preview_supported=True,
                    apply_flags=("--apply", "--preview-hash"),
                    optimistic_lock="ledger_unique_key",
                    readback_commands=("om decision-history read --account <account> --market <market> --config-path <config_path> --start-date <start_date> --end-date <end_date> --json",),
                ),
                examples=("om decision-history import --account lx --market US --json",),
            ),
        ),
    )


__all__ = [
    "get_close_advice_spec",
    "get_daily_brief_spec",
    "get_decision_history_spec",
    "get_notify_spec",
    "get_position_advice_spec",
    "get_scan_spec",
]
