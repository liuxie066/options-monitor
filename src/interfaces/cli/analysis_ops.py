"""CLI entrypoint for `om analysis weekly`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.analysis.live_runtime import (
    render_weekly_analysis_markdown,
    run_weekly_analysis,
)
from src.application.runtime_paths import resolve_runtime_root
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_analysis_commands(subparsers: argparse._SubParsersAction) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_analysis_spec

    build_group_subparser(subparsers, get_analysis_spec())


def handle_analysis_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path],
) -> int:
    command = str(getattr(args, "analysis_command", "") or "")
    if command != "weekly":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported analysis command: {command}")

    repo_root = repo_base_fn()
    runtime_root = resolve_runtime_root(
        repo_root=repo_root,
        runtime_root=getattr(args, "runtime_root", None),
    ).runtime_root
    result = run_weekly_analysis(
        runtime_root=runtime_root,
        source_run_id=getattr(args, "run_id", None),
        markets=getattr(args, "market", None),
        accounts=getattr(args, "account", None),
        require_delivered=bool(getattr(args, "require_delivered", False)),
        enabled=False if getattr(args, "no_analysis", False) else None,
        model_id=getattr(args, "model", None),
        save_artifacts=not bool(getattr(args, "no_save", False)),
    )
    if getattr(args, "json", False) or is_json_mode():
        emit_json(result)
    else:
        sys.stdout.write(render_weekly_analysis_markdown(result))
    return 0 if result.get("ok", False) or result.get("status") == "skipped" else 2


__all__ = ["add_analysis_commands", "handle_analysis_command"]
