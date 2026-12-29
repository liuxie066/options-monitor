"""Declarative CLI spec for `om wheel`."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    MutexGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def _config_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec(
            "config_key",
            ("--config-key",),
            enum=("us", "hk"),
            mutex_group="config",
            description="Mutually exclusive with --config; one required.",
        ),
        ParamSpec(
            "config",
            ("--config",),
            dest="config_path",
            mutex_group="config",
            description="Mutually exclusive with --config-key; one required.",
        ),
    )


def _hidden_runtime_tail(*, include_data_config: bool = True) -> tuple[ParamSpec, ...]:
    from src.interfaces.cli.specs._write_flags import ledger_write_flag_params

    params: list[ParamSpec] = []
    if include_data_config:
        params.append(ParamSpec("data_config", ("--data-config",), hidden=True))
    params.extend(
        [
            ParamSpec("runtime_root", ("--runtime-root",), hidden=True),
            ParamSpec("as_of_ms", ("--as-of-ms",), "integer", hidden=True),
            *ledger_write_flag_params(high_risk=True, hidden=True, include_flags=("yes", "dry_run")),
        ]
    )
    return tuple(params)


def _write_apply_confirm() -> tuple[ParamSpec, ...]:
    from src.interfaces.cli.specs._write_flags import ledger_write_flag_params

    return ledger_write_flag_params(high_risk=True, include_flags=("apply", "confirm"))


def _format_text_json(*, hidden: bool = False) -> ParamSpec:
    return ParamSpec("format", ("--format",), enum=("text", "json"), default="text", hidden=hidden)


def _activation_runtime_hidden(*, include_config: bool = True, include_format: bool = True, include_write_tail: bool = True) -> tuple[ParamSpec, ...]:
    from src.interfaces.cli.specs._write_flags import ledger_write_flag_params

    params: list[ParamSpec] = []
    if include_config:
        params.append(ParamSpec("config_path", ("--config",), dest="config_path", hidden=True))
    params.append(ParamSpec("data_config", ("--data-config",), hidden=True))
    params.append(ParamSpec("runtime_root", ("--runtime-root",), hidden=True))
    if include_format:
        params.append(_format_text_json(hidden=True))
    if include_write_tail:
        params.extend(ledger_write_flag_params(high_risk=True, hidden=True, include_flags=("yes", "dry_run")))
    return tuple(params)


def get_spec() -> CommandGroupSpec:
    native_text_json = OutputFormatSpec(supported=("text", "json"), default="text", envelope_kind="native_json")
    wheel_write_effects = SideEffectsSpec(
        mode="local_write",
        mutating=True,
        default_write_behavior="preview_by_default",
        affects=("option-positions SQLite Wheel ledger",),
        preview_supported=True,
        apply_flags=("--apply", "--confirm"),
        optimistic_lock="batch_generation_hash",
    )

    branch_params = (
        *_config_params(),
        ParamSpec("account", ("--account",), required=True),
        ParamSpec("wheel_branch_id", ("--wheel-branch-id",), mutex_group="identity", description="Mutually exclusive with --stock-lot-id; one required."),
        ParamSpec("stock_lot_id", ("--stock-lot-id",), mutex_group="identity", description="Legacy Call-only alias (assigned stock lot ID). Mutually exclusive with --wheel-branch-id; one required."),
        ParamSpec("expected_batch_generation_hash", ("--expected-batch-generation-hash",), required=True),
        ParamSpec("request_id", ("--request-id",), required=True),
        ParamSpec("actor", ("--actor",), required=True),
        *_write_apply_confirm(),
        _format_text_json(),
        *_hidden_runtime_tail(include_data_config=True),
    )

    neutral_prefix = (
        *_config_params(),
        ParamSpec("account", ("--account",), required=True),
        ParamSpec("direction", ("--direction",), enum=("call", "put"), default="call"),
        ParamSpec("wheel_branch_id", ("--wheel-branch-id",), mutex_group="identity", description="Mutually exclusive with --stock-lot-id; one required (required for --direction put)."),
        ParamSpec("stock_lot_id", ("--stock-lot-id",), mutex_group="identity", description="Legacy Call-only alias (valid only when --direction call; rejected for --direction put). Mutually exclusive with --wheel-branch-id; one required."),
    )
    neutral_batch_hash_param = ParamSpec(
        "expected_batch_generation_hash",
        ("--expected-batch-generation-hash",),
        required=True,
    )

    activation_write_params = (
        ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
        ParamSpec("account", ("--account",), required=True),
        ParamSpec("expected_current_generation", ("--expected-current-generation",), "integer", required=True),
        ParamSpec("request_id", ("--request-id",), required=True),
        ParamSpec("actor", ("--actor",), required=True),
        ParamSpec("expected_source_sha256", ("--expected-source-sha256",)),
        *_write_apply_confirm(),
        *_activation_runtime_hidden(include_config=True, include_format=True, include_write_tail=True),
    )

    return CommandGroupSpec(
        name="wheel",
        kind="resource_group",
        description="Manage Wheel lifecycle, branch, intent, linkage, and activation windows.",
        subparser_dest="wheel_command",
        nested_subparser_dests={
            "branch": "branch_action",
            "activation": "activation_action",
            "intent": "intent_action",
            "linkage": "linkage_action",
        },
        nested_helps={
            "branch": "start or end one Wheel branch",
            "activation": "inspect or change the local Wheel activation window",
            "intent": "manage Wheel option intents",
            "linkage": "resolve Wheel option attribution",
        },
        actions=(
            ActionSpec(
                name="recover",
                command="om wheel recover",
                description="recover one missing assignment Wheel branch",
                public=False,
                mutex_groups=(MutexGroupSpec("config", required=True),),
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("assignment_event_id", ("--assignment-event-id",), required=True),
                    ParamSpec("allow_completed_combo_yield", ("--allow-completed-combo-yield",), "boolean", default=False),
                    ParamSpec("expected_preview_hash", ("--expected-preview-hash",)),
                    *_config_params(),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=True),
                ),
            ),
            ActionSpec(
                name="end",
                command="om wheel end",
                description="Preview or manually end one Wheel lifecycle (requires one of --config-key/--config).",
                help="manually end one Wheel lifecycle",
                stage1_tool="wheel_end",
                mutex_groups=(MutexGroupSpec("config", required=True),),
                parameters=(
                    *_config_params(),
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("stock_lot_id", ("--stock-lot-id",), required=True),
                    ParamSpec("expected_batch_generation_hash", ("--expected-batch-generation-hash",), required=True),
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=True),
                ),
                required_one_of=(("--config-key", "--config"),),
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("option-positions SQLite Wheel ledger",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm"),
                    optimistic_lock="batch_generation_hash",
                    readback_commands=("om option-positions assigned-stock --config-path <config_path> --account <account> --json",),
                ),
            ),
            ActionSpec(
                name="branch start",
                command="om wheel branch start",
                description="Preview or start a Wheel branch (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_branch_decision",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=branch_params,
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=wheel_write_effects,
            ),
            ActionSpec(
                name="branch end",
                command="om wheel branch end",
                description="Preview or end a Wheel branch (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_branch_decision",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=branch_params,
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=wheel_write_effects,
            ),
            ActionSpec(
                name="intent create",
                command="om wheel intent create",
                description="Preview or create a Wheel call/put intent (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_intent",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=(
                    *neutral_prefix,
                    ParamSpec("run_id", ("--run-id",), required=True),
                    ParamSpec("final_candidate_id", ("--final-candidate-id",), required=True),
                    ParamSpec("expected_snapshot_hash", ("--expected-snapshot-hash",), required=True),
                    ParamSpec("expires_at_ms", ("--expires-at-ms",), "integer", required=True),
                    ParamSpec("broker_order_id", ("--broker-order-id",)),
                    neutral_batch_hash_param,
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("data_config", ("--data-config",)),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=False),
                ),
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("option-positions SQLite Wheel ledger",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm"),
                    optimistic_lock="batch_generation_hash",
                    additional_guards=("expected_snapshot_hash",),
                ),
            ),
            ActionSpec(
                name="intent cancel",
                command="om wheel intent cancel",
                description="Preview or cancel a Wheel call/put intent (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_intent",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=(
                    *neutral_prefix,
                    ParamSpec("intent_id", ("--intent-id",), required=True),
                    ParamSpec("reason", ("--reason",), required=True),
                    ParamSpec("broker_order_inactive_confirmed", ("--broker-order-inactive-confirmed",), "boolean", default=False),
                    neutral_batch_hash_param,
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("data_config", ("--data-config",)),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=False),
                ),
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=wheel_write_effects,
            ),
            ActionSpec(
                name="linkage confirm",
                command="om wheel linkage confirm",
                description="Preview or confirm Wheel trade attribution linkage (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_linkage",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=(
                    *neutral_prefix,
                    ParamSpec("option_record_id", ("--option-record-id", "--call-record-id"), dest="option_record_id", required=True, description="Option lot record ID (`--call-record-id` is a legacy Call alias)."),
                    ParamSpec("linkage_candidate_id", ("--linkage-candidate-id",), required=True),
                    ParamSpec("expected_input_hash", ("--expected-input-hash",), required=True, help="trade_attribution_read prepare_confirmation=true input_hash (full attribution snapshot)"),
                    neutral_batch_hash_param,
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("data_config", ("--data-config",)),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=False),
                ),
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("option-positions SQLite Wheel ledger",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm"),
                    optimistic_lock="batch_generation_hash",
                    additional_guards=("expected_input_hash",),
                    readback_commands=("om option-positions attribution --account <account> --config-path <config_path> --json",),
                ),
            ),
            ActionSpec(
                name="linkage reject",
                command="om wheel linkage reject",
                description="Preview or reject Wheel trade attribution linkage (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
                stage1_tool="wheel_linkage",
                mutex_groups=(MutexGroupSpec("identity", required=True), MutexGroupSpec("config", required=True)),
                parameters=(
                    *neutral_prefix,
                    ParamSpec("option_record_id", ("--option-record-id", "--call-record-id"), dest="option_record_id", required=True, description="Option lot record ID (`--call-record-id` is a legacy Call alias)."),
                    ParamSpec("linkage_candidate_id", ("--linkage-candidate-id",), required=True),
                    ParamSpec("expected_input_hash", ("--expected-input-hash",), required=True, help="linkage candidate input_snapshot_hash"),
                    ParamSpec("reason", ("--reason",), required=True),
                    neutral_batch_hash_param,
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("data_config", ("--data-config",)),
                    *_write_apply_confirm(),
                    _format_text_json(),
                    *_hidden_runtime_tail(include_data_config=False),
                ),
                required_one_of=(("--config-key", "--config"), ("--wheel-branch-id", "--stock-lot-id")),
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("option-positions SQLite Wheel ledger",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm"),
                    optimistic_lock="batch_generation_hash",
                    additional_guards=("expected_input_hash",),
                ),
            ),
            ActionSpec(
                name="activation status",
                command="om wheel activation status",
                description="Inspect local Wheel activation window and policy binding status.",
                stage1_tool="wheel_activation",
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("config", ("--config",), dest="config_path"),
                    _format_text_json(),
                    *_activation_runtime_hidden(include_config=False, include_format=False, include_write_tail=False),
                ),
                output_format=native_text_json,
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om wheel activation status --market us --account lx --json",),
            ),
            ActionSpec(
                name="activation enable",
                command="om wheel activation enable",
                description="Preview or enable local Wheel activation window (updates config.yaml, snapshots, and SQLite window).",
                stage1_tool="wheel_activation",
                parameters=activation_write_params,
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "option-positions SQLite Wheel activation window"),
                    linkages=("Coupled with config.yaml, generated market snapshots, SQLite activation window, and rebind-policy/accept-policy drift checks.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    additional_guards=("expected_current_generation",),
                    readback_commands=("om wheel activation status --market <market> --account <account> --config <config_path> --json",),
                ),
            ),
            ActionSpec(
                name="activation disable",
                command="om wheel activation disable",
                description="Preview or disable local Wheel activation window.",
                stage1_tool="wheel_activation",
                parameters=activation_write_params,
                output_format=native_text_json,
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    default_write_behavior="preview_by_default",
                    affects=("config.yaml", "config.<market>.json", "option-positions SQLite Wheel activation window"),
                    linkages=("Coupled with config.yaml, generated market snapshots, and SQLite activation window.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm", "--expected-source-sha256"),
                    optimistic_lock="config_source_sha256",
                    additional_guards=("expected_current_generation",),
                    readback_commands=("om wheel activation status --market <market> --account <account> --config <config_path> --json",),
                ),
            ),
            ActionSpec(
                name="activation rebind-policy",
                command="om wheel activation rebind-policy",
                description="accept the configured policy without reopening the window",
                public=False,
                parameters=(
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("request_id", ("--request-id",), required=True),
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("expected_preview_hash", ("--expected-preview-hash",)),
                    *_write_apply_confirm(),
                    *_activation_runtime_hidden(include_config=True, include_format=True, include_write_tail=True),
                ),
            ),
            ActionSpec(
                name="activation accept-policy",
                command="om wheel activation accept-policy",
                description="accept the configured policy for drifting accounts in one market",
                help=(
                    "accept the configured policy for every drifting account in one market; "
                    "rebuilds the runtime snapshot when a rebind needs it, then delegates to "
                    "rebind-policy. write_applied means a snapshot rebuild or a binding insert "
                    "happened, never that every account was accepted"
                ),
                public=False,
                parameters=(
                    ParamSpec("actor", ("--actor",), required=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("account", ("--account",), help="limit acceptance to one already-activated account"),
                    ParamSpec(
                        "expected_plan_hash",
                        ("--expected-plan-hash", "--expected-preview-hash"),
                        dest="expected_plan_hash",
                        help="optional plan hash from a dry run; when given it must match",
                    ),
                    *_write_apply_confirm(),
                    *_activation_runtime_hidden(include_config=True, include_format=True, include_write_tail=True),
                ),
            ),
        ),
    )


__all__ = ["get_spec"]
