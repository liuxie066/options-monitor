"""Native CLI facade for Pull-mode read-only runtime fault incidents (`./om incidents list`)."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any, Callable

from domain.domain.incidents import (
    DEFAULT_INCIDENTS_LIMIT,
    IncidentCursorError,
    MAX_INCIDENTS_LIMIT,
)
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.incidents import format_incidents_text, list_incidents
from src.application.runtime_paths import repo_base
from src.interfaces.cli.cli_runtime import (
    emit_json,
    explicit_runtime_root,
    is_json_mode,
    is_no_local_env_file,
)


def add_incident_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "incidents",
        help="read deduplicated, redacted runtime fault incidents with incremental cursor pagination",
    )
    sub = parser.add_subparsers(dest="incidents_command", required=True)
    list_cmd = sub.add_parser("list", help="list active runtime fault incidents in strictly read-only mode")
    list_cmd.add_argument("--since", default=None, help="Opaque v1 incremental cursor from previous next_cursor.")
    list_cmd.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_INCIDENTS_LIMIT,
        help=f"Maximum incidents per page (1..{MAX_INCIDENTS_LIMIT}).",
    )
    list_cmd.add_argument("--instance", default=None, help="Optional explicit safe instance label override.")
    list_cmd.add_argument("--config-key", choices=("us", "hk"), default=None, help="Optional market filter (us or hk).")
    list_cmd.add_argument("--config-path", "--config", dest="config_path", default=None, help="Optional runtime config path.")
    list_cmd.add_argument("--db", default=None, help="Optional explicit option_positions.sqlite3 path.")
    list_cmd.add_argument("--profile-path", default=None, help="Optional service profile JSON path.")
    list_cmd.add_argument("--runtime-root", default=None, help="Explicit runtime root directory.")
    list_cmd.add_argument(
        "--include-resolved",
        action="store_true",
        default=False,
        help="Include resolved/recovered incidents alongside active faults.",
    )
    list_cmd.add_argument("--format", choices=("text", "json"), default="json")


def handle_incident_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path] = repo_base,
) -> int:
    if getattr(args, "incidents_command", None) != "list":
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"unsupported incidents command: {getattr(args, 'incidents_command', None)}",
        )
    limit = getattr(args, "limit", DEFAULT_INCIDENTS_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_INCIDENTS_LIMIT):
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"--limit must be an integer between 1 and {MAX_INCIDENTS_LIMIT}",
        )

    effective_runtime_root = getattr(args, "runtime_root", None) or explicit_runtime_root()
    try:
        data, warnings, meta = list_incidents(
            repo_root=repo_base_fn(),
            runtime_root=effective_runtime_root,
            config_key=getattr(args, "config_key", None),
            config_path=getattr(args, "config_path", None),
            db_path=getattr(args, "db", None),
            profile_path=getattr(args, "profile_path", None),
            instance=getattr(args, "instance", None),
            since=getattr(args, "since", None),
            limit=limit,
            include_resolved=bool(getattr(args, "include_resolved", False)),
            allow_default_profile_probe=not is_no_local_env_file(),
        )
    except IncidentCursorError as exc:
        raise AgentToolError(code="INVALID_CURSOR", message=str(exc)) from exc

    envelope = build_response(
        tool_name="incidents.list",
        ok=True,
        data=data,
        warnings=warnings,
        meta=meta,
    )
    if getattr(args, "format", "json") == "json" or is_json_mode():
        return emit_json(envelope)
    sys.stdout.write(format_incidents_text(data, warnings=warnings))
    return 0


__all__ = ["add_incident_commands", "handle_incident_command"]
