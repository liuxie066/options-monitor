"""Lightweight declarative specifications for accounts, config, channel, holdings, and bot commands."""
from __future__ import annotations

import argparse

from src.interfaces.cli.command_spec import (
    OMIT,
    ActionSpec,
    CommandGroupSpec,
    MutexGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def parse_cli_bool(value: str) -> bool:
    normalized = str(value).lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected true/false")


def parse_config_bool(raw: str) -> bool:
    value = str(raw or "").strip().lower()
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected boolean: true/false")


def _account_config_path_param() -> ParamSpec:
    return ParamSpec(
        "config_path",
        ("--config-yaml", "--config-path"),
        dest="config_path",
        default=None,
        schema_flags=("--config-yaml", "--config-path", "--config"),
        help="authoritative config.yaml path; --config-path is a compatibility alias",
    )


def _account_common_write_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None, help="source revision from the preview"),
        ParamSpec("rebuild_runtime_root", ("--rebuild-runtime-root",), default=None),
        ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False, help="publish config.yaml and generated snapshots"),
        ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False, help="required with --apply"),
    )


def get_accounts_spec() -> CommandGroupSpec:
    from src.interfaces.cli.specs.ops_hidden import symbol_policy_params

    return CommandGroupSpec(
        name="accounts",
        kind="resource_group",
        description="Inspect and manage config.yaml account authority.",
        help="manage config.yaml account authority",
        subparser_dest="accounts_command",
        actions=(
            ActionSpec(
                name="list",
                command="om accounts list",
                description="List account mappings, environments, and shared market symbols.",
                help="list account mappings, environments and shared market symbols",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-yaml", "--config-path"), dest="config_path", default=None, schema_flags=("--config-yaml", "--config-path", "--config")),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om accounts list --json",),
            ),
            ActionSpec(
                name="add",
                command="om accounts add",
                description="Preview or add an account in config.yaml and rebuild snapshots.",
                help="add account",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("account_label", ("--account-label",), required=True),
                    ParamSpec("account_type", ("--account-type",), enum=("futu",), default="futu", help=argparse.SUPPRESS, hidden=True),
                    _account_config_path_param(),
                    ParamSpec("futu_acc_id", ("--futu-acc-id",), default=None),
                    ParamSpec("futu_host", ("--futu-host",), default=None, hidden=True),
                    ParamSpec("futu_port", ("--futu-port",), "integer", default=None, hidden=True),
                    ParamSpec("trd_env", ("--trd-env",), enum=("REAL", "SIMULATE"), default=None, help="explicit trading environment for a new account"),
                    *_account_common_write_params(),
                    ParamSpec("symbols", ("--symbol",), action="append", dest="symbols", default=None, help="initial symbol for a new market; repeatable", hidden=True),
                    *(
                        ParamSpec(
                            p.name, p.flags, p.param_type,
                            action=p.action, metavar=p.metavar, default=p.default, help=p.help, hidden=True,
                        )
                        for p in symbol_policy_params()
                    ),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Updates shared market accounts and trade_intake account mapping; does not delete ledger records.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om accounts list --json",),
                ),
            ),
            ActionSpec(
                name="edit",
                command="om accounts edit",
                description="Preview or edit an account in config.yaml and rebuild snapshots.",
                help="edit account",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("account_label", ("--account-label",), required=True),
                    _account_config_path_param(),
                    ParamSpec("account_type", ("--account-type",), enum=("futu",), default=None, hidden=True),
                    ParamSpec("futu_acc_id", ("--futu-acc-id",), default=None),
                    ParamSpec("futu_host", ("--futu-host",), default=None, hidden=True),
                    ParamSpec("futu_port", ("--futu-port",), "integer", default=None, hidden=True),
                    ParamSpec("trd_env", ("--trd-env",), enum=("REAL", "SIMULATE"), default=None),
                    *_account_common_write_params(),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Updates shared market accounts and rebuilds generated snapshots.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om accounts list --json",),
                ),
            ),
            ActionSpec(
                name="remove",
                command="om accounts remove",
                description="Preview or remove an account from a market in config.yaml and rebuild snapshots.",
                help="remove account",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("account_label", ("--account-label",), required=True),
                    _account_config_path_param(),
                    *_account_common_write_params(),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    linkages=("Removes account from config.yaml market/mapping; never deletes historical ledger records.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om accounts list --json",),
                ),
            ),
        ),
    )


def get_config_spec() -> CommandGroupSpec:
    from src.interfaces.cli.specs.ops_hidden import symbol_policy_params

    return CommandGroupSpec(
        name="config",
        kind="resource_group",
        description="Validate, build, explain, initialize, and edit configuration files.",
        help="config operations",
        subparser_dest="config_command",
        nested_subparser_dests={
            "symbol": "config_symbol_command",
            "holdings": "config_holdings_command",
        },
        nested_helps={
            "symbol": "edit config.yaml symbol authoring entries",
            "holdings": "manage optional Portfolio Exposure Holdings inclusion",
        },
        actions=(
            ActionSpec(
                name="validate",
                command="om config validate",
                description="Validate generated runtime JSON or authoring config.yaml.",
                help="validate runtime config",
                stage1_tool="config_validate",
                parameters=(
                    ParamSpec("source", ("--source",), default="runtime", metavar="{runtime,yaml}", schema_enum=("runtime", "yaml"), help="validation source; defaults to generated runtime JSON"),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), default=None),
                    ParamSpec("allow_empty_symbols", ("--allow-empty-symbols",), "boolean", action="store_true", default=False, help="allow empty symbols for first-time runtime config scaffolds"),
                    ParamSpec("related_config_path", ("--related-config-path",), "array[string]", action="append", default=None, help="additional generated runtime JSON to include in Futu routing audit; repeatable"),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om config validate --config-key us --json",),
            ),
            ActionSpec(
                name="build",
                command="om config build",
                description="Build generated market runtime config JSON from config.yaml.",
                help="build canonical runtime config from config.yaml",
                parameters=(
                    ParamSpec("source", ("--source",), default="yaml", metavar="{yaml}", schema_enum=("yaml",), help="authoring source; defaults to yaml"),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("system_config", ("--system-config",), default=None),
                    ParamSpec("output", ("--output",), default=None),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", default=False),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None, description="Required in --json mode when writing (without --dry-run).", help="source revision from --dry-run preview (required in --json write mode)"),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="writes_unless_dry_run",
                    affects=("config.<market>.json",),
                    linkages=("Pure snapshot generator from config.yaml; does not modify config.yaml or ledger.",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--expected-source-sha256",),
                    optimistic_lock="config_source_sha256",
                    readback_commands=("om config validate --config-path <output> --json",),
                ),
                examples=("om config build --market us --dry-run --json",),
            ),
            ActionSpec(
                name="build-bot",
                command="om config build-bot",
                description="Build generated Bot runtime config JSON from config.yaml.",
                help="build Bot config from config.yaml",
                parameters=(
                    ParamSpec("source", ("--source",), enum=("yaml",), default="yaml"),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("system_config", ("--system-config",), default=None),
                    ParamSpec("output", ("--output",), default=None),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", default=False),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None, description="Required in --json mode when writing (without --dry-run).", help="source revision from --dry-run preview (required in --json write mode)"),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="writes_unless_dry_run",
                    affects=("resolved/config.bot.json",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--expected-source-sha256",),
                    optimistic_lock="config_source_sha256",
                ),
            ),
            ActionSpec(
                name="init",
                command="om config init",
                description="Create or (with --force) overwrite starter config.yaml and generated runtime snapshots.",
                help="generate starter config.yaml and runtime configs",
                parameters=(
                    ParamSpec("output", ("--output",), default=None, help="config.yaml path; defaults to repo-local config.yaml"),
                    ParamSpec("runtime_output_dir", ("--runtime-output-dir",), default=None, help="directory for generated config.us.json/config.hk.json"),
                    ParamSpec("market", ("--market",), "array[string]", action="append", enum=("us", "hk", "all"), default=None, schema_enum=OMIT),
                    ParamSpec("futu_acc_id", ("--futu-acc-id",), default=None, help="Futu account id; omitted keeps a placeholder in config.yaml", hidden=True),
                    ParamSpec("futu_host", ("--futu-host",), default="127.0.0.1", hidden=True),
                    ParamSpec("futu_port", ("--futu-port",), "integer", default=11111, hidden=True),
                    ParamSpec("trd_env", ("--trd-env",), enum=("REAL", "SIMULATE"), default="REAL", hidden=True),
                    ParamSpec("account_label", ("--account-label", "--account"), dest="account_label", default=None, schema_required=True, help="required user-chosen account label; no default"),
                    ParamSpec("us_symbols", ("--us-symbol",), "array[string]", action="append", dest="us_symbols", default=None, help="required for US; repeat for each monitored symbol"),
                    ParamSpec("hk_symbols", ("--hk-symbol",), "array[string]", action="append", dest="hk_symbols", default=None, help="required for HK; repeat for each monitored symbol"),
                    *(
                        ParamSpec(p.name, p.flags, p.param_type, action=p.action, metavar=p.metavar, default=p.default, help=p.help, hidden=True)
                        for p in symbol_policy_params()
                    ),
                    ParamSpec("no_build", ("--no-build",), "boolean", action="store_true", default=False, help="only write config.yaml; do not build runtime JSON"),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", default=False, help="preview starter YAML without writing files"),
                    ParamSpec("force", ("--force",), "boolean", action="store_true", default=False),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None, description="Required in --json mode when --force overwrites an existing config.yaml.", help="required in --json mode when --force overwrites existing config.yaml"),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="writes_unless_dry_run",
                    affects=("config.yaml", "config.<market>.json", "config.bot.json"),
                    linkages=("First-time creation does not require source sha; --force overwrite in --json requires existing_source_sha256 from preview.",),
                    preview_supported=True,
                    preview_flags=("--dry-run",),
                    apply_flags=("--force", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                ),
            ),
            ActionSpec(
                name="explain",
                command="om config explain",
                description="Explain a resolved config.yaml key and its source trace.",
                help="explain a config.yaml key",
                parameters=(
                    ParamSpec("source", ("--source",), default="yaml", metavar="{yaml}", help="authoring source; defaults to yaml", hidden=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("key", ("--key",), required=True),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("system_config", ("--system-config",), default=None, hidden=True),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
            ),
            ActionSpec(
                name="get",
                command="om config get",
                description="Read a runtime config value by dot path.",
                help="read a runtime config value by dot path",
                parameters=(
                    ParamSpec("key", ("--key",), required=True),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
                side_effects=SideEffectsSpec(mode="read_only"),
            ),
            ActionSpec(
                name="symbol set",
                command="om config symbol set",
                description="Preview or update one symbol strategy override in config.yaml.",
                help="set one symbol strategy override in config.yaml",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("symbol", ("--symbol",), required=True),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("covered_call_enabled", ("--covered-call-enabled",), "boolean", parser_type=parse_config_bool, default=None),
                    ParamSpec("covered_call_min_strike", ("--covered-call-min-strike",), "number", default=None),
                    ParamSpec("sell_put_enabled", ("--sell-put-enabled",), "boolean", parser_type=parse_config_bool, default=None),
                    ParamSpec("sell_put_max_strike", ("--sell-put-max-strike",), "number", default=None),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                    ParamSpec("rebuild_runtime_root", ("--rebuild-runtime-root",), default=None),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("no_backup", ("--no-backup",), "boolean", action="store_true", hidden=True),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    preview_supported=True,
                    apply_flags=("--apply", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                ),
            ),
            ActionSpec(
                name="holdings set",
                command="om config holdings set",
                description="Preview or update Portfolio Exposure Holdings inclusion.",
                help="preview or apply Holdings inclusion",
                parameters=(
                    ParamSpec("enabled", ("--enabled",), "boolean", parser_type=parse_config_bool, required=True),
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                    ParamSpec("enable_pm", ("--enable-pm",), "boolean", action="store_true", default=False, help="enable PM in the same generation as Holdings"),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                    ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256", "--expected-preview-sha256"),
                    optimistic_lock="config_source_sha256",
                    additional_guards=("expected_preview_sha256",),
                ),
            ),
            ActionSpec(
                name="migrate-switches",
                command="om config migrate-switches",
                description="Preview or apply retirement of inert switches in config.yaml.",
                help="preview retirement of inert switches and preserve legacy notification intent",
                parameters=(
                    ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                    ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                    ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256", "--expected-preview-sha256"),
                    optimistic_lock="config_source_sha256",
                    additional_guards=("expected_preview_sha256",),
                ),
            ),
        ),
    )


def get_feature_configure_action(feature: str) -> ActionSpec:
    if feature == "channel":
        return ActionSpec(
            name="configure",
            command="om channel configure",
            description="Preview or configure notification and inbound channel settings.",
            help="configure channel with preview and terminal prompts",
            epilog=(
                "Channel controls example: om channel configure --provider feishu_app "
                "--enabled true --receive-enabled true --notify-enabled false. "
                "Controls preserve notifications.enabled (global emergency stop) and existing routes. "
                "Interactive mode without switch flags runs connection setup."
            ),
            defaults={"feature": "channel"},
            parameters=(
                ParamSpec("config_yaml", ("--config-yaml",), default=None),
                ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                ParamSpec("enabled", ("--enabled",), "boolean", parser_type=parse_cli_bool, default=None),
                ParamSpec("interactive", ("--interactive",), "boolean", action="store_true", hidden=True),
                ParamSpec("receive_enabled", ("--receive-enabled",), "boolean", parser_type=parse_cli_bool, default=None, help="allow inbound messages and replies when the channel master is on"),
                ParamSpec("notify_enabled", ("--notify-enabled",), "boolean", parser_type=parse_cli_bool, default=None, help="allow proactive notifications when channel and global masters are on"),
                ParamSpec("provider", ("--provider",), enum=("feishu", "feishu_app", "wechat_clawbot"), default=None, schema_enum=OMIT),
                ParamSpec("app_id", ("--app-id",), default=None, hidden=True),
                ParamSpec("recipient", ("--recipient",), default=None, help="Feishu open_id notification recipient", hidden=True),
                ParamSpec("allowed_senders", ("--allowed-senders",), default=None, hidden=True),
                ParamSpec("target", ("--target",), default=None, help="existing WeChat binding target", hidden=True),
                ParamSpec("label", ("--label",), default=None, hidden=True),
                ParamSpec("binding_name", ("--binding-name",), default=None, hidden=True),
                ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
                ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
                ParamSpec("expected_env_sha256", ("--expected-env-sha256",), default=None),
                ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env"),
                preview_supported=True,
                apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                optimistic_lock="config_source_sha256",
                additional_guards=("expected_preview_sha256", "expected_env_sha256"),
            ),
            examples=("om channel configure --config-yaml <config_yaml> --enabled false --json",),
        )
    if feature == "holdings":
        return ActionSpec(
            name="configure",
            command="om holdings configure",
            description="Preview or configure optional Portfolio Exposure Holdings source (enabling probes PM valuation evidence; --service-url also updates the instance env file).",
            help="configure holdings with preview and terminal prompts",
            defaults={"feature": "holdings"},
            parameters=(
                ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                ParamSpec("enabled", ("--enabled",), "boolean", parser_type=parse_cli_bool, default=None),
                ParamSpec("interactive", ("--interactive",), "boolean", action="store_true", hidden=True),
                ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
                ParamSpec("service_url", ("--service-url",), default=None),
                ParamSpec("enable_pm", ("--enable-pm",), "boolean", action="store_true", default=False, help="include global PM integration in the same Holdings config publication"),
                ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
                ParamSpec("expected_env_sha256", ("--expected-env-sha256",), default=None, description="Required when committing --service-url updates to the env file."),
                ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                network_dependencies=("portfolio_management_service (when --enabled true preflight probes PM valuation evidence)",),
                default_write_behavior="preview_by_default",
                affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env (when --service-url is provided)"),
                preview_supported=True,
                apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                optimistic_lock="config_source_sha256",
                additional_guards=("expected_preview_sha256", "expected_env_sha256"),
            ),
            examples=("om holdings configure --config-yaml <config_yaml> --enabled false --json",),
        )
    if feature == "bot":
        return ActionSpec(
            name="configure",
            command="om bot configure",
            description="Preview or configure optional Bot LLM settings and credentials.",
            help="configure bot with preview and terminal prompts",
            defaults={"feature": "bot"},
            parameters=(
                ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
                ParamSpec("enabled", ("--enabled",), "boolean", parser_type=parse_cli_bool, default=None),
                ParamSpec("interactive", ("--interactive",), "boolean", action="store_true", hidden=True),
                ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
                ParamSpec("provider", ("--provider",), default=None),
                ParamSpec("model", ("--model",), default=None),
                ParamSpec("profile", ("--profile",), default=None),
                ParamSpec("base_url", ("--base-url",), default=None),
                ParamSpec("context_window_tokens", ("--context-window-tokens",), "integer", default=None),
                ParamSpec("max_output_tokens", ("--max-output-tokens",), "integer", default=None),
                ParamSpec("replace", ("--replace",), "boolean", action="store_true", default=False),
                ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                ParamSpec("expected_env_sha256", ("--expected-env-sha256",), default=None),
                ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
                ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env"),
                preview_supported=True,
                apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                optimistic_lock="config_source_sha256",
                additional_guards=("expected_env_sha256",),
            ),
            examples=("om bot configure --config-yaml <config_yaml> --enabled false --json",),
        )
    # close-advice
    return ActionSpec(
        name="configure",
        command="om close-advice configure",
        description="Preview or configure the scheduled Close Advice feature in config.yaml.",
        help=f"configure {feature} with preview and terminal prompts",
        defaults={"feature": feature},
        parameters=(
            ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
            ParamSpec("runtime_root", ("--runtime-root",), default=None, hidden=True),
            ParamSpec("enabled", ("--enabled",), "boolean", parser_type=parse_cli_bool, default=None),
            ParamSpec("interactive", ("--interactive",), "boolean", action="store_true", hidden=True),
            ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
            ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None, hidden=True),
            ParamSpec("expected_env_sha256", ("--expected-env-sha256",), default=None, hidden=True),
            ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
            ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
            ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
        ),
        output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
        side_effects=SideEffectsSpec(
            mode="local_write",
            mutating=True,
            default_write_behavior="preview_by_default",
            affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
            preview_supported=True,
            apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
            optimistic_lock="config_source_sha256",
            readback_commands=("om config explain --market us --key close_advice.enabled --json",),
        ),
        examples=("om close-advice configure --enabled true --json",),
    )


def get_holdings_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="holdings",
        kind="resource_group",
        description="Configure optional Portfolio Exposure Holdings source.",
        help="configure optional Portfolio Exposure Holdings source",
        subparser_dest="holdings_command",
        actions=(get_feature_configure_action("holdings"),),
    )


def get_channel_spec() -> CommandGroupSpec:
    from src.application.channels.wechat_clawbot.ilink_client import DEFAULT_ILINK_BASE_URL
    from src.interfaces.cli.specs.ops_hidden import get_feishu_transport_actions

    feishu_event, feishu_serve = get_feishu_transport_actions(event_name="event", serve_name="serve")
    wechat_common = (
        ParamSpec("label", ("--label",), default=None),
        ParamSpec("state_dir", ("--state-dir",), default=None),
    )
    return CommandGroupSpec(
        name="channel",
        kind="resource_group",
        description="Configure notification and inbound channel settings.",
        help="manage first-class message channels",
        subparser_dest="channel_command",
        nested_subparser_dests={
            "feishu": "feishu_command",
            "wechat-clawbot": "wechat_clawbot_command",
        },
        nested_helps={
            "feishu": "Feishu events and long connection",
            "wechat-clawbot": "bind and inspect WeChat ClawBot targets",
        },
        actions=(
            get_feature_configure_action("channel"),
            ActionSpec(
                name="feishu event",
                command="om channel feishu event",
                description=feishu_event.description,
                help=feishu_event.help,
                public=False,
                mutex_groups=feishu_event.mutex_groups,
                defaults=feishu_event.defaults,
                parameters=feishu_event.parameters,
            ),
            ActionSpec(
                name="feishu serve",
                command="om channel feishu serve",
                description=feishu_serve.description,
                help=feishu_serve.help,
                public=False,
                defaults=feishu_serve.defaults,
                parameters=feishu_serve.parameters,
            ),
            ActionSpec(
                name="status",
                command="om channel status",
                description="Inspect first-class message channel health.",
                help="inspect first-class message channel health",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("profile_path", ("--profile-path",), default=None),
                    ParamSpec("bot_config", ("--bot-config",), default=None),
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("include_service_status", ("--include-service-status",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot connect",
                command="om channel wechat-clawbot connect",
                description="Scan QR and bind a WeChat ClawBot notification target.",
                help="scan QR and bind a WeChat ClawBot notification target",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("name", ("--name",), default="ops"),
                    ParamSpec("match_text", ("--match-text",), default=None),
                    ParamSpec("from_user_id", ("--from-user-id",), default=None),
                    ParamSpec("base_url", ("--base-url",), default=DEFAULT_ILINK_BASE_URL),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=20),
                    ParamSpec("login_timeout_sec", ("--login-timeout-sec",), "integer", default=180),
                    ParamSpec("bind_timeout_sec", ("--bind-timeout-sec",), "integer", default=180),
                    ParamSpec("poll_interval_sec", ("--poll-interval-sec",), "number", default=3.0),
                    ParamSpec("print_open_command", ("--print-open-command",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot qrcode",
                command="om channel wechat-clawbot qrcode",
                description="Request a WeChat ClawBot QR login code.",
                help="request a WeChat ClawBot QR login code",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("base_url", ("--base-url",), default=DEFAULT_ILINK_BASE_URL),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=20),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot qr-status",
                command="om channel wechat-clawbot qr-status",
                description="Check QR login status and persist state when confirmed.",
                help="check QR login status and persist state when confirmed",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("qrcode", ("--qrcode",), default=None),
                    ParamSpec("base_url", ("--base-url",), default=None),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=20),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot bind",
                command="om channel wechat-clawbot bind",
                description="Bind the latest matching WeChat message as a notification target.",
                help="bind the latest matching WeChat message as a notification target",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("name", ("--name",), required=True),
                    ParamSpec("match_text", ("--match-text",), default=None),
                    ParamSpec("from_user_id", ("--from-user-id",), default=None),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=20),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot list",
                command="om channel wechat-clawbot list",
                description="List persisted WeChat ClawBot bindings.",
                help="list persisted WeChat ClawBot bindings",
                public=False,
                parameters=wechat_common,
            ),
            ActionSpec(
                name="wechat-clawbot poll-once",
                command="om channel wechat-clawbot poll-once",
                description="Poll one WeChat ClawBot inbound batch and optionally reply.",
                help="poll one WeChat ClawBot inbound batch and optionally reply",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None),
                    ParamSpec("bot_config", ("--bot-config",), default=None),
                    ParamSpec("audit_db", ("--audit-db",), default=None),
                    ParamSpec("allowed_senders", ("--allowed-senders",), default=None),
                    ParamSpec("no_reply", ("--no-reply",), "boolean", action="store_true"),
                    ParamSpec("max_reply_chars", ("--max-reply-chars",), "integer", default=3500),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=20),
                ),
            ),
            ActionSpec(
                name="wechat-clawbot serve",
                command="om channel wechat-clawbot serve",
                description="Serve the WeChat ClawBot inbound polling client.",
                help="serve the WeChat ClawBot inbound polling client",
                public=False,
                parameters=(
                    *wechat_common,
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None),
                    ParamSpec("bot_config", ("--bot-config",), default=None),
                    ParamSpec("audit_db", ("--audit-db",), default=None),
                    ParamSpec("allowed_senders", ("--allowed-senders",), default=None),
                    ParamSpec("no_reply", ("--no-reply",), "boolean", action="store_true"),
                    ParamSpec("max_reply_chars", ("--max-reply-chars",), "integer", default=None),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=None),
                    ParamSpec("poll_interval_sec", ("--poll-interval-sec",), "number", default=None),
                    ParamSpec("lock_path", ("--lock-path",), default=None),
                    ParamSpec("check", ("--check",), "boolean", action="store_true", help="validate and print redacted WeChat ClawBot inbound configuration without starting the client"),
                ),
            ),
        ),
    )


def get_bot_control_actions() -> tuple[ActionSpec, ...]:
    return (
        ActionSpec(
            name="handle",
            command="om bot handle",
            description="Handle one local or remote Bot message.",
            help="handle one local or remote Bot message",
            public=False,
            defaults={"bot_control_command": "handle"},
            parameters=(
                ParamSpec("text", ("--text",), required=True),
                ParamSpec("sender_id", ("--sender",), dest="sender_id", default="local"),
                ParamSpec("channel", ("--channel",), default="local"),
                ParamSpec("message_id", ("--message-id",), default=None),
                ParamSpec("conversation_id", ("--conversation-id",), default=None),
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                ParamSpec("config_path", ("--config-path",), default=None),
                ParamSpec("bot_config", ("--bot-config",), default=None),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="commands",
            command="om bot commands",
            description="List supported Bot commands and intents.",
            help="list supported Bot commands and intents",
            public=False,
            defaults={"bot_control_command": "commands"},
            parameters=(ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),),
        ),
        ActionSpec(
            name="capabilities",
            command="om bot capabilities",
            description="List deterministic Control capabilities.",
            help="list deterministic Control capabilities",
            public=False,
            defaults={"bot_control_command": "capabilities"},
            parameters=(ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),),
        ),
        ActionSpec(
            name="llm-check",
            command="om bot llm-check",
            description="Check optional Bot LLM configuration.",
            help="check optional Bot LLM configuration",
            public=False,
            defaults={"bot_control_command": "llm-check"},
            parameters=(
                ParamSpec("bot_config", ("--bot-config",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("live", ("--live",), "boolean", action="store_true", help="report live provider probe removal"),
            ),
        ),
        ActionSpec(
            name="model catalog",
            command="om bot model catalog",
            description="List built-in supported LLM providers.",
            help="list built-in supported LLM providers",
            public=False,
            parameters=(ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),),
        ),
        ActionSpec(
            name="model list",
            command="om bot model list",
            description="List configured Bot model profiles.",
            help="list configured Bot model profiles",
            public=False,
            parameters=(
                ParamSpec("config_yaml", ("--config-yaml",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="model current",
            command="om bot model current",
            description="Show authoring and runtime active model.",
            help="show authoring and runtime active model",
            public=False,
            parameters=(
                ParamSpec("config_yaml", ("--config-yaml",), default=None),
                ParamSpec("bot_config", ("--bot-config",), default=None),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="model add",
            command="om bot model add",
            description="Preview or add a Bot LLM model profile in config.yaml.",
            help="add or update one Bot model profile",
            public=True,
            parameters=(
                ParamSpec("name", ("name",), required=True),
                ParamSpec("provider", ("--provider",), required=True),
                ParamSpec("model", ("--model",), required=True),
                ParamSpec("context_window_tokens", ("--context-window-tokens",), "integer", required=True),
                ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                ParamSpec("base_url", ("--base-url",), default=None, hidden=True),
                ParamSpec("api_key_env", ("--api-key-env",), default=None, hidden=True),
                ParamSpec("confidence_min", ("--confidence-min",), "number", default=None, hidden=True),
                ParamSpec("timeout_seconds", ("--timeout-seconds",), "integer", default=None, hidden=True),
                ParamSpec("max_output_tokens", ("--max-output-tokens",), "integer", default=None, hidden=True),
                ParamSpec("replace", ("--replace",), "boolean", action="store_true", hidden=True),
                ParamSpec("activate", ("--activate",), "boolean", action="store_true", hidden=True),
                ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                preview_supported=True,
                apply_flags=("--apply", "--expected-source-sha256"),
                optimistic_lock="config_source_sha256",
            ),
        ),
        ActionSpec(
            name="model use",
            command="om bot model use",
            description="Preview or switch bot.active_model in config.yaml.",
            help="switch bot.active_model",
            public=True,
            parameters=(
                ParamSpec("name", ("name",), required=True),
                ParamSpec("config_yaml", ("--config-yaml",), default=None, schema_flags=("--config-yaml", "--config")),
                ParamSpec("expected_source_sha256", ("--expected-source-sha256",), default=None),
                ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
            ),
            output_format=OutputFormatSpec(default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=("config.yaml", "config.<market>.json", "resolved/config.bot.json"),
                preview_supported=True,
                apply_flags=("--apply", "--expected-source-sha256"),
                optimistic_lock="config_source_sha256",
            ),
        ),
        ActionSpec(
            name="model check",
            command="om bot model check",
            description="Check one configured model profile.",
            help="check one configured model profile",
            public=False,
            parameters=(
                ParamSpec("name", ("name",), nargs="?"),
                ParamSpec("active", ("--active",), "boolean", action="store_true"),
                ParamSpec("config_yaml", ("--config-yaml",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("live", ("--live",), "boolean", action="store_true", help="report live provider probe removal"),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="pending list",
            command="om bot pending list",
            description="List previewed operations awaiting confirmation.",
            help="list previewed operations awaiting confirmation",
            public=False,
            parameters=(
                ParamSpec("sender_id", ("--sender",), dest="sender_id", default=None),
                ParamSpec("channel", ("--channel",), default=None),
                ParamSpec("conversation_id", ("--conversation-id",), default=None),
                ParamSpec("operation_types", ("--operation-type",), action="append", dest="operation_types", default=None),
                ParamSpec("include_expired", ("--include-expired",), "boolean", action="store_true"),
                ParamSpec("limit", ("--limit",), "integer", default=20),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="audit recent",
            command="om bot audit recent",
            description="Show recent Bot audit records.",
            help="show recent Bot audit records",
            public=False,
            parameters=(
                ParamSpec("sender_id", ("--sender",), dest="sender_id", default=None),
                ParamSpec("channel", ("--channel",), default=None),
                ParamSpec("conversation_id", ("--conversation-id",), default=None),
                ParamSpec("limit", ("--limit",), "integer", default=20),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="upgrade-worker",
            command="om bot upgrade-worker",
            description="Run one confirmed Bot upgrade operation.",
            help="run one confirmed Bot upgrade operation",
            public=False,
            defaults={"bot_control_command": "upgrade-worker"},
            parameters=(
                ParamSpec("operation_id", ("--operation-id",), required=True),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("no_final_receipt", ("--no-final-receipt",), "boolean", action="store_true"),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name="timeline",
            command="om bot timeline",
            description="Read scoped Bot operation timeline for a specific channel/sender/conversation session.",
            help="inspect scoped Bot operation timelines",
            stage1_tool="operation_timeline",
            public=True,
            defaults={"bot_control_command": "timeline"},
            parameters=(
                ParamSpec("channel", ("--channel",), default=None, schema_required=True),
                ParamSpec("sender_id", ("--sender-id",), default=None, schema_required=True),
                ParamSpec("conversation_id", ("--conversation-id",), default=None, schema_required=True),
                ParamSpec("operation_id", ("--operation-id",), default=None),
                ParamSpec("operation_types", ("--operation-type",), "array[string]", action="append", dest="operation_types", default=None),
                ParamSpec("statuses", ("--status",), "array[string]", action="append", dest="statuses", default=None),
                ParamSpec("limit", ("--limit",), "integer", default=10, schema_default=20),
                ParamSpec("audit_scan_limit", ("--audit-scan-limit",), "integer", default=None),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
            ),
            output_format=OutputFormatSpec(supported=("text", "json"), default="json", envelope_kind="om_envelope"),
            side_effects=SideEffectsSpec(mode="read_only"),
            examples=("om bot timeline --channel local --sender-id u1 --conversation-id c1 --json",),
        ),
    )


def get_bot_spec() -> CommandGroupSpec:
    control_actions = get_bot_control_actions()
    # Keep public schema action order: timeline, configure, model add, model use
    timeline_act = next(a for a in control_actions if a.name == "timeline")
    model_add = next(a for a in control_actions if a.name == "model add")
    model_use = next(a for a in control_actions if a.name == "model use")
    other_controls = tuple(a for a in control_actions if a.name not in {"timeline", "model add", "model use"})

    return CommandGroupSpec(
        name="bot",
        kind="resource_group",
        description="Inspect Bot operation timelines and manage Bot model configuration.",
        help="Bot control and durable inspection commands",
        subparser_dest="bot_command",
        nested_subparser_dests={
            "model": "bot_model_command",
            "pending": "bot_pending_command",
            "audit": "bot_audit_command",
        },
        nested_helps={
            "model": "manage optional Bot LLM model profiles",
            "pending": "inspect pending Bot operations",
            "audit": "inspect Bot audit records",
        },
        nested_defaults={
            "model": {"bot_control_command": "model"},
            "pending": {"bot_control_command": "pending"},
            "audit": {"bot_control_command": "audit"},
        },
        actions=(
            timeline_act,
            get_feature_configure_action("bot"),
            model_add,
            model_use,
            *other_controls,
            ActionSpec(
                name="run",
                command="om bot run",
                description="[retired] legacy local model run entry (disabled; returns LEGACY_MODEL_PATH_DISABLED)",
                public=False,
                mutex_groups=(MutexGroupSpec("scope"), MutexGroupSpec("model")),
                parameters=(
                    ParamSpec("text", ("--text",), required=True),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None, mutex_group="scope"),
                    ParamSpec("config_path", ("--config-path",), default=None, mutex_group="scope"),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("month", ("--month",), default=None),
                    ParamSpec("include_events", ("--include-events",), "boolean", action="store_true"),
                    ParamSpec("host_db", ("--host-db",), default=None, help="optional Bot Host SQLite path (unused while retired)"),
                    ParamSpec("session_key", ("--session-key",), default=None, help="optional session key (unused while retired)"),
                    ParamSpec("model_config_json", ("--model-config-json",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy local model path is disabled"),
                    ParamSpec("bot_config", ("--bot-config",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy local model path is disabled"),
                ),
            ),
            ActionSpec(
                name="eval",
                command="om bot eval",
                description="[retired] legacy Bot eval entry (disabled; returns LEGACY_MODEL_PATH_DISABLED)",
                public=False,
                mutex_groups=(MutexGroupSpec("model"),),
                parameters=(
                    ParamSpec("fixture", ("--fixture",), required=True),
                    ParamSpec("text", ("--text",), default="请根据 eval fixture 回答这个只读问题"),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default="us"),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("month", ("--month",), default=None),
                    ParamSpec("include_events", ("--include-events",), "boolean", action="store_true"),
                    ParamSpec("model_config_json", ("--model-config-json",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled"),
                    ParamSpec("bot_config", ("--bot-config",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled"),
                    ParamSpec("model_turn_json", ("--model-turn-json",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled"),
                    ParamSpec("model_turn_json_file", ("--model-turn-json-file",), default=None, mutex_group="model", help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled"),
                ),
            ),
            ActionSpec(
                name="runs",
                command="om bot runs",
                description="List durable Bot runs.",
                help="list durable Bot runs",
                public=False,
                parameters=(
                    ParamSpec("host_db", ("--host-db",), required=True),
                    ParamSpec("limit", ("--limit",), "integer", default=20),
                ),
            ),
            ActionSpec(
                name="cancel",
                command="om bot cancel",
                description="Request cancellation of a running Bot run.",
                help="request cancellation of a running Bot run",
                public=False,
                parameters=(
                    ParamSpec("host_db", ("--host-db",), required=True),
                    ParamSpec("run_id", ("--run-id",), required=True),
                ),
            ),
            ActionSpec(
                name="events",
                command="om bot events",
                description="Poll durable Bot run events.",
                help="poll durable Bot run events",
                public=False,
                parameters=(
                    ParamSpec("host_db", ("--host-db",), required=True),
                    ParamSpec("run_id", ("--run-id",), required=True),
                    ParamSpec("after_event_id", ("--after-event-id",), default=None),
                ),
            ),
            ActionSpec(
                name="replies",
                command="om bot replies",
                description="List durable Bot reply outbox entries.",
                help="list durable Bot reply outbox entries",
                public=False,
                parameters=(
                    ParamSpec("host_db", ("--host-db",), required=True),
                    ParamSpec("limit", ("--limit",), "integer", default=50),
                ),
            ),
        ),
    )


__all__ = [
    "get_accounts_spec",
    "get_bot_control_actions",
    "get_bot_spec",
    "get_channel_spec",
    "get_config_spec",
    "get_feature_configure_action",
    "get_holdings_spec",
    "parse_cli_bool",
]
