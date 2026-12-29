"""Lightweight declarative specification for `om symbols`."""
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


def _scope_params(*, include_format: bool = True) -> tuple[ParamSpec, ...]:
    params: list[ParamSpec] = [
        ParamSpec(
            "market",
            ("--market",),
            enum=("us", "hk"),
            default=None,
            help="optional for recognizable symbols or a single configured market",
        ),
        ParamSpec(
            "config_yaml",
            ("--config-yaml", "--config"),
            dest="config_yaml",
            default=None,
            help="authoritative config.yaml; defaults to the active runtime root",
        ),
    ]
    if include_format:
        params.append(
            ParamSpec("format", ("--format",), enum=("text", "json"), default="text")
        )
    return tuple(params)


def _write_tail_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec(
            "expected_source_sha256",
            ("--expected-source-sha256",),
            default=None,
            help="source revision from the preview",
        ),
        ParamSpec(
            "rebuild_runtime_root",
            ("--rebuild-runtime-root",),
            default=None,
            help="generated snapshot directory; defaults to the YAML directory",
        ),
        ParamSpec(
            "dry_run",
            ("--dry-run",),
            "boolean",
            action="store_true",
            default=False,
            # Preserve baseline schema display default=True while parser store_true defaults to False.
            schema_default=True,
            mutex_group="mode",
            help="preview only (the default)",
        ),
        ParamSpec(
            "apply",
            ("--apply",),
            "boolean",
            action="store_true",
            default=False,
            mutex_group="mode",
            help="publish YAML and generated snapshots",
        ),
        ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
    )


def _dte_and_override_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec("sell_put_min_dte", ("--sell-put-min-dte",), "integer", default=None),
        ParamSpec("sell_put_max_dte", ("--sell-put-max-dte",), "integer", default=None),
        ParamSpec("sell_call_min_dte", ("--sell-call-min-dte",), "integer", default=None),
        ParamSpec("sell_call_max_dte", ("--sell-call-max-dte",), "integer", default=None),
        ParamSpec("limit_expirations", ("--limit-expirations",), "integer", default=None),
        ParamSpec(
            "use",
            ("--use",),
            "array[string]",
            action="append",
            default=None,
            help="template profile name; repeatable",
        ),
        ParamSpec("accounts", ("--accounts",), "array[string]", nargs="+", default=None),
        ParamSpec("broker", ("--broker",), default=None),
    )


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="symbols",
        kind="resource_group",
        description="Inspect, resolve, and manage monitored symbols in config.yaml.",
        help="manage monitored symbols in config.yaml",
        subparser_dest="command",
        handler="src.interfaces.cli.symbols:main",
        actions=(
            ActionSpec(
                name="list",
                command="om symbols list",
                description="List monitored symbols and effective strategies from config.yaml.",
                help="list this market's monitored symbols",
                stage1_tool="manage_symbols",
                parameters=_scope_params(include_format=True),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om symbols list --market us --json",),
            ),
            ActionSpec(
                name="resolve",
                command="om symbols resolve",
                description="Resolve a symbol alias or shorthand to its canonical underlier and market.",
                help="resolve symbol alias or code to canonical identity",
                stage1_tool="symbol_resolve",
                parameters=(
                    ParamSpec("symbol", ("symbol",), required=True),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om symbols resolve 700 --json",),
            ),
            ActionSpec(
                name="show",
                command="om symbols show",
                description="Read effective strategy configuration for a monitored symbol.",
                help="read effective strategy configuration for one monitored symbol",
                stage1_tool="symbol_config_read",
                parameters=(
                    ParamSpec("symbol", ("symbol",), required=True),
                    ParamSpec("config_key", ("--config-key", "--market"), dest="config_key", enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None),
                    ParamSpec(
                        "strategy",
                        ("--strategy",),
                        default=None,
                        # Preserve business-layer strategy normalization while exposing baseline schema enum.
                        schema_enum=("csp", "cc", "sell_put", "sell_call", "covered_call"),
                    ),
                    ParamSpec("field", ("--field",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om symbols show NVDA --config-key us --json",),
            ),
            ActionSpec(
                name="add",
                command="om symbols add",
                description="Preview or add a monitored symbol in config.yaml and rebuild market/Bot snapshots.",
                help="preview or apply a YAML symbol add",
                stage1_tool="manage_symbols",
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("symbol", ("symbol",), required=True),
                    *_scope_params(include_format=False),
                    ParamSpec("strategy", ("--strategy",), enum=("csp", "cc", "both"), default=None, help="required: enable CSP, CC, or both"),
                    ParamSpec("csp_min_strike", ("--csp-min-strike",), "number", default=None, help="optional CSP lower strike bound"),
                    ParamSpec("csp_max_strike", ("--csp-max-strike",), "number", default=None, help="required when CSP is enabled"),
                    ParamSpec("cc_min_strike", ("--cc-min-strike",), "number", default=None, help="required when CC is enabled"),
                    ParamSpec("cc_max_strike", ("--cc-max-strike",), "number", default=None, help="optional CC upper strike bound"),
                    *_dte_and_override_params(),
                    *_write_tail_params(),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Affects all accounts sharing the target market; rebuilds generated market and Bot snapshots.",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--apply", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=(
                        "om symbols list --market <market> --config-yaml <config_yaml> --json",
                        "om symbols show <symbol> --config-yaml <config_yaml> --json",
                    ),
                ),
                examples=("om symbols add NVDA --market us --strategy csp --csp-max-strike 100 --config-yaml <config_yaml> --json",),
            ),
            ActionSpec(
                name="edit",
                command="om symbols edit",
                description="Preview or edit a monitored symbol's overrides in config.yaml and rebuild snapshots.",
                help="preview or apply a YAML symbol edit",
                stage1_tool="manage_symbols",
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("symbol", ("symbol",), required=True),
                    *_scope_params(include_format=False),
                    ParamSpec(
                        "set",
                        ("--set",),
                        "array[string]",
                        action="append",
                        default=[],
                        schema_default=OMIT,
                        metavar="PATH=VALUE",
                        description="PATH=VALUE override; repeatable.",
                        help="set one YAML strategy override; repeat as needed",
                    ),
                    *_dte_and_override_params(),
                    ParamSpec("upsert", ("--upsert",), "boolean", action="store_true", default=False),
                    ParamSpec(
                        "ensure_use",
                        ("--ensure-use",),
                        "array[string]",
                        action="append",
                        default=None,
                        metavar="TEMPLATE",
                        description="Template profile name to ensure in use list; repeatable.",
                        help="ensure template name is present in use list; repeatable",
                    ),
                    *_write_tail_params(),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Affects all accounts sharing the target market; rebuilds generated market and Bot snapshots.",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--apply", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om symbols show <symbol> --config-yaml <config_yaml> --json",),
                ),
                examples=("om symbols edit NVDA --market us --set sell_put.max_strike=95 --config-yaml <config_yaml> --json",),
            ),
            ActionSpec(
                name="rm",
                command="om symbols rm",
                description="Preview or remove a monitored symbol from config.yaml and rebuild snapshots.",
                help="preview or apply a YAML symbol rm",
                stage1_tool="manage_symbols",
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("symbol", ("symbol",), required=True),
                    *_scope_params(include_format=False),
                    *_write_tail_params(),
                ),
                output_format=OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Affects all accounts sharing the target market; does not delete historical ledger records.",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--apply", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om symbols list --market <market> --config-yaml <config_yaml> --json",),
                ),
                examples=("om symbols rm NVDA --market us --config-yaml <config_yaml> --json",),
            ),
        ),
    )


__all__ = ["get_spec"]
