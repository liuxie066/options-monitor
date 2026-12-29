"""Lightweight declarative specification for `om quality`."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="quality",
        kind="resource_group",
        description="Inspect OM runtime and data-quality status.",
        help="read or refresh OM runtime and data-quality status",
        subparser_dest="quality_command",
        actions=(
            ActionSpec(
                name="status",
                command="om quality status",
                description="Read published OM data-quality status with optional account/market/dataset filtering.",
                help="read the latest published quality artifact",
                stage1_tool="quality_status",
                public=True,
                parameters=(
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), default=None),
                    ParamSpec("dataset_id", ("--dataset-id",), default=None),
                    ParamSpec("json", ("--json",), "boolean", action="store_true", hidden=True, help="emit the canonical JSON payload"),
                ),
                output_format=OutputFormatSpec(default="json", envelope_kind="native_json"),
                side_effects=SideEffectsSpec(mode="read_only"),
                examples=("om quality status --json", "om quality status --account lx --market us --json"),
            ),
            # Hidden maintenance subcommands: parser only, omitted from public --schema.
            ActionSpec(
                name="refresh",
                command="om quality refresh",
                description="Run read-only quality checks and publish an atomic artifact.",
                help="run read-only quality checks and publish an atomic artifact",
                public=False,
                parameters=(
                    ParamSpec("config_keys", ("--config-key",), action="append", enum=("us", "hk"), dest="config_keys", default=None),
                    ParamSpec("no_deep", ("--no-deep",), "boolean", action="store_true", help="skip authoritative OpenD reads"),
                    ParamSpec("day_end_strict", ("--day-end-strict",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="integrity-status",
                command="om quality integrity-status",
                description="Read the latest explicit full-replay integrity artifact.",
                help="read the latest explicit full-replay integrity artifact",
                public=False,
                parameters=(ParamSpec("json", ("--json",), "boolean", action="store_true"),),
            ),
            ActionSpec(
                name="integrity",
                command="om quality integrity",
                description="Run full ledger/lifecycle replay and publish the separate integrity artifact.",
                help="run full ledger/lifecycle replay and publish the separate integrity artifact",
                public=False,
                parameters=(
                    ParamSpec("config_keys", ("--config-key",), action="append", enum=("us", "hk"), dest="config_keys", default=None),
                    ParamSpec("no_deep", ("--no-deep",), "boolean", action="store_true"),
                    ParamSpec("day_end_strict", ("--day-end-strict",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="cutover",
                command="om quality cutover",
                description="Validate quality hot-path evidence; use --apply to activate immutably.",
                help="validate quality hot-path evidence; use --apply to activate immutably",
                public=False,
                parameters=(
                    ParamSpec("evidence", ("--evidence",), required=True),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="recheck-due",
                command="om quality recheck-due",
                description="Run a refresh only when ledger or convergence evidence is due.",
                help="run a refresh only when ledger or convergence evidence is due",
                public=False,
                parameters=(
                    ParamSpec("config_keys", ("--config-key",), action="append", enum=("us", "hk"), dest="config_keys", default=None),
                ),
            ),
        ),
    )


__all__ = ["get_spec"]
