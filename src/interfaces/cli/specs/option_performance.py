"""Lightweight declarative specification for `om option-performance`."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    OMIT,
    ActionSpec,
    CommandGroupSpec,
    MutexGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)

from domain.domain.performance_query_enums import (
    COHORT_LEG_TYPES,
    COHORT_STRATEGIES,
    COHORT_V5_CONTRACT_VERSIONS,
    EVALUATION_STRATEGIES,
    EVALUATION_VIEWS,
    PERFORMANCE_PERIODS,
)
from src.interfaces.cli.specs._write_flags import ledger_write_flag_params


def _config_params(*, with_schema_defaults: bool = False) -> tuple[ParamSpec, ...]:
    return (
        ParamSpec(
            "config_key",
            ("--config-key",),
            enum=("us", "hk"),
            default=None,
            # Preserve baseline schema display default "us" without injecting it into argparse
            # (so HK --config-path without --config-key continues to infer HK from path).
            schema_default="us" if with_schema_defaults else OMIT,
        ),
        ParamSpec(
            "config_path",
            ("--config-path",),
            default=None,
            schema_flags=("--config-path", "--config"),
        ),
        ParamSpec("data_config", ("--data-config",), default=None),
    )


def _config_scope_params(*, with_schema_defaults: bool = False) -> tuple[ParamSpec, ...]:
    return (
        *_config_params(with_schema_defaults=with_schema_defaults),
        ParamSpec("account", ("--account",), default=None),
        ParamSpec("broker", ("--broker",), default=None),
    )


def _apply_mode_params(apply_help: str = "write validated evidence to the local ledger SQLite file") -> tuple[ParamSpec, ...]:
    return (
        ParamSpec(
            "dry_run",
            ("--dry-run",),
            "boolean",
            action="store_true",
            mutex_group="mode",
            help="validate and preview without writing (default)",
        ),
        ParamSpec(
            "apply",
            ("--apply",),
            "boolean",
            action="store_true",
            mutex_group="mode",
            help=apply_help,
        ),
    )


def _high_risk_write_params() -> tuple[ParamSpec, ...]:
    return ledger_write_flag_params(high_risk=True)


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="option-performance",
        kind="resource_group",
        description="Read option performance reports.",
        help="period option performance reports and explicit evidence lifecycle",
        subparser_dest="option_performance_command",
        nested_subparser_dests={
            "evidence": "evidence_command",
            "cash-conversion": "cash_conversion_command",
        },
        nested_helps={
            "evidence": "validate, import, or capture performance evidence",
            "cash-conversion": "inspect or backfill immutable event-time CNY cash conversions",
        },
        handler="src.interfaces.cli.option_performance:handle_option_performance_command",
        actions=(
            ActionSpec(
                name="report",
                command="om option-performance report",
                description="Build a read-only period option performance report with optional view/grouping/pagination.",
                help="build a read-only option performance report",
                stage1_tool="option_performance_report",
                public=True,
                parameters=(
                    *_config_scope_params(with_schema_defaults=True),
                    ParamSpec("period", ("--period",), enum=PERFORMANCE_PERIODS, default=None, schema_enum=OMIT),
                    ParamSpec("as_of_date", ("--as-of-date",), default=None, help="MTD/YTD inclusive YYYY-MM-DD"),
                    ParamSpec("month", ("--month",), default=None, help="Natural month YYYY-MM"),
                    ParamSpec("year", ("--year",), default=None, help="Natural year YYYY"),
                    ParamSpec("include_rows", ("--include-rows",), "boolean", action="store_true", default=False),
                    ParamSpec(
                        "basis",
                        ("--basis",),
                        enum=("terminated", "cashflow", "opening_cohort", "evaluation"),
                        default="terminated",
                        help="Defaults to terminated option income. Evaluation shows YTD opening behavior.",
                    ),
                    ParamSpec(
                        "contract_version",
                        ("--contract-version",),
                        enum=COHORT_V5_CONTRACT_VERSIONS,
                        default=None,
                        description="Explicit opening_cohort contract version (v4 legacy or v5 dual-window).",
                        help="Explicit contract version for opening_cohort (v4 legacy or v5 dual-window).",
                    ),
                    ParamSpec(
                        "opening_start",
                        ("--opening-start",),
                        default=None,
                        description="v5 opening_cohort inclusive opening start YYYY-MM-DD (mutually exclusive with period/month/year).",
                        help="v5 opening_cohort inclusive opening start YYYY-MM-DD",
                    ),
                    ParamSpec(
                        "opening_end",
                        ("--opening-end",),
                        default=None,
                        description="v5 opening_cohort inclusive opening end YYYY-MM-DD (mutually exclusive with period/month/year).",
                        help="v5 opening_cohort inclusive opening end YYYY-MM-DD",
                    ),
                    ParamSpec(
                        "observation_date",
                        ("--observation-date",),
                        default=None,
                        description="v5 opening_cohort inclusive observation cutoff YYYY-MM-DD (defaults to latest available in-scope ledger event date).",
                        help="v5 opening_cohort inclusive observation cutoff YYYY-MM-DD",
                    ),
                    ParamSpec(
                        "leg_type",
                        ("--leg-type",),
                        enum=COHORT_LEG_TYPES,
                        default=None,
                        description="v5 opening_cohort leg filter.",
                        help="v5 opening_cohort leg filter",
                    ),
                    ParamSpec(
                        "strategy",
                        ("--strategy",),
                        enum=COHORT_STRATEGIES,
                        default=None,
                        description="v5 opening_cohort strategy filter.",
                        help="v5 opening_cohort strategy filter",
                    ),
                    ParamSpec(
                        "eval_view",
                        ("--eval-view",),
                        enum=EVALUATION_VIEWS,
                        default=None,
                        schema_enum=OMIT,
                        help="Opening behavior, strategy, collateral and capital (allocation and daily returns)",
                    ),
                    ParamSpec("eval_strategy", ("--eval-strategy",), enum=EVALUATION_STRATEGIES, default=None, schema_enum=OMIT),
                    ParamSpec("eval_symbol", ("--eval-symbol",), default=None),
                    ParamSpec("evidence_file", ("--evidence-file",), default=None, hidden=True),
                    ParamSpec("window_kind", ("--window-kind",), enum=("observation", "statement"), default=None),
                    ParamSpec("start_at_ms", ("--start-at-ms",), "integer", default=None),
                    ParamSpec("end_at_ms", ("--end-at-ms",), "integer", default=None),
                    ParamSpec("view", ("--view",), default=None),
                    ParamSpec(
                        "group_by",
                        ("--group-by",),
                        "string",
                        action="append",
                        default=None,
                        description="Single breakdown key in v4, or repeatable/comma-separated dimension list in v5 opening_cohort.",
                    ),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=None),
                    ParamSpec("cursor", ("--cursor",), default=None),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=(
                    "om option-performance report --config-key us --period mtd --json",
                    "om option-performance report --config-key hk --basis opening_cohort --opening-start 2026-12-01 --opening-end 2026-12-31 --observation-date 2027-03-31 --json",
                ),
            ),
            # Hidden internal / lifecycle actions: compiled into argparse only, omitted from public --schema.
            ActionSpec(
                name="serve",
                command="om option-performance serve",
                description="Serve the canonical read-only query on authenticated loopback HTTP.",
                help="serve the canonical read-only query on authenticated loopback HTTP",
                public=False,
                parameters=(
                    *_config_params(),
                    ParamSpec("port", ("--port",), "integer", default=8766),
                    ParamSpec("evidence_file", ("--evidence-file",), default=None),
                ),
            ),
            ActionSpec(
                name="evidence import",
                command="om option-performance evidence import",
                description="Import a v1 evidence envelope.",
                help="import a v1 evidence envelope",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    *_config_params(),
                    ParamSpec("file", ("--file",), required=True, help="JSON v1 evidence envelope"),
                    *_apply_mode_params(),
                ),
            ),
            ActionSpec(
                name="evidence capture",
                command="om option-performance evidence capture",
                description="Capture current live evidence.",
                help="capture current live evidence",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    *_config_scope_params(),
                    *_apply_mode_params(),
                ),
            ),
            ActionSpec(
                name="cash-conversion backfill",
                command="om option-performance cash-conversion backfill",
                description="Backfill missing/pending cash_conversion.v1 from persisted FX evidence.",
                help="backfill missing/pending cash_conversion.v1 from persisted FX evidence",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    *_config_scope_params(),
                    ParamSpec("start_date", ("--start-date",), default=None, help="inclusive event date YYYY-MM-DD"),
                    ParamSpec("end_date", ("--end-date",), default=None, help="inclusive event date YYYY-MM-DD"),
                    ParamSpec("include_rows", ("--include-rows",), "boolean", action="store_true", help="include per-fact changes and unresolved rows"),
                    *_apply_mode_params(apply_help="atomically enrich canonical ledger events and write an audit receipt"),
                ),
            ),
            ActionSpec(
                name="cash-conversion correct",
                command="om option-performance cash-conversion correct",
                description="Replace observed conversions only when persisted FX evidence explicitly supersedes their rate fact.",
                help="replace observed conversions only when persisted FX evidence explicitly supersedes their rate fact",
                public=False,
                parameters=(
                    *_config_scope_params(),
                    ParamSpec("start_date", ("--start-date",), default=None, help="inclusive event date YYYY-MM-DD"),
                    ParamSpec("end_date", ("--end-date",), default=None, help="inclusive event date YYYY-MM-DD"),
                    ParamSpec("include_rows", ("--include-rows",), "boolean", action="store_true", help="include per-fact corrections"),
                    *_high_risk_write_params(),
                ),
            ),
        ),
    )


__all__ = ["get_spec"]
