"""Lightweight declarative specification for `om incidents`."""
from __future__ import annotations

from domain.domain.incidents import (
    DEFAULT_INCIDENTS_LIMIT,
    MAX_INCIDENTS_LIMIT,
)
from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="incidents",
        kind="resource_group",
        description="Read deduplicated, redacted runtime fault incidents with incremental cursor pagination.",
        help="read deduplicated, redacted runtime fault incidents with incremental cursor pagination",
        subparser_dest="incidents_command",
        actions=(
            ActionSpec(
                name="list",
                command="om incidents list",
                description="List deduplicated, redacted background runtime and reconciliation fault incidents with incremental v1 cursor pagination.",
                help="list active runtime fault incidents in strictly read-only mode",
                parameters=(
                    ParamSpec("since", ("--since",), default=None, description="Opaque v1 incremental cursor from previous response data.next_cursor.", help="Opaque v1 incremental cursor from previous next_cursor."),
                    ParamSpec("limit", ("--limit",), "integer", default=DEFAULT_INCIDENTS_LIMIT, description=f"Maximum incidents returned per page (1..{MAX_INCIDENTS_LIMIT}).", help=f"Maximum incidents per page (1..{MAX_INCIDENTS_LIMIT})."),
                    ParamSpec("instance", ("--instance",), default=None, description="Optional explicit safe instance label override."),
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None, description="Optional market filter (us or hk)."),
                    ParamSpec("config_path", ("--config-path", "--config"), dest="config_path", default=None, description="Optional runtime config file path.", help="Optional runtime config path."),
                    ParamSpec("db", ("--db",), default=None, description="Optional explicit option_positions.sqlite3 path."),
                    ParamSpec("profile_path", ("--profile-path",), default=None, description="Optional service profile JSON path."),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, description="Explicit runtime root directory."),
                    ParamSpec("include_resolved", ("--include-resolved",), "boolean", action="store_true", default=False, description="Include resolved/recovered incidents alongside active faults."),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
                output_format=OutputFormatSpec(
                    supported=("text", "json"),
                    default="json",
                    envelope_kind="om_envelope",
                    exit_codes={"0": "success", "2": "invalid_cursor_input_or_config_error"},
                ),
                side_effects=SideEffectsSpec(
                    mode="read_only",
                    mutating=False,
                    linkages=("Strictly zero-write local inspection of persisted runtime, quality, and SQLite state.",),
                ),
                examples=("om incidents list --json", "om incidents list --limit 50 --json"),
            ),
        ),
    )


__all__ = ["get_spec"]
