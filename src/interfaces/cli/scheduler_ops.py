from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_config import repo_base, resolve_runtime_config_path
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.cash_headroom_query import query_sell_put_cash
from src.application.runtime_paths import resolve_runtime_root
from src.application.scan_scheduler import reject_scheduler_run_if_due, run_scheduler
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_scheduler_subcommands(parser: argparse.ArgumentParser) -> None:
    from src.interfaces.cli.command_spec import _populate_group_actions
    from src.interfaces.cli.specs.strategy_query import get_scheduler_spec

    _populate_group_actions(parser, get_scheduler_spec(), subcommand_mode=True)


def add_scheduler_commands(subparsers: Any, *, scheduler_subcommand_mode: bool = False) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.strategy_query import get_scheduler_spec, get_sell_put_cash_spec

    build_group_subparser(subparsers, get_scheduler_spec(), subcommand_mode=scheduler_subcommand_mode)
    build_group_subparser(subparsers, get_sell_put_cash_spec())


def handle_scheduler_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path] = repo_base,
    run_scheduler_fn: Callable[..., object] = run_scheduler,
    query_sell_put_cash_fn: Callable[..., object] = query_sell_put_cash,
) -> int:
    if args.command == "scheduler" and getattr(args, "scheduler_command", None) == "status":
        from src.application.agent_tools.config import _scheduler_status_tool

        payload: dict[str, Any] = {}
        for key in ("config_key", "config_path", "state_dir", "state", "schedule_key", "account"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if args.force:
            payload["force"] = True
        data, warnings, meta = _scheduler_status_tool(payload)
        envelope = build_response(tool_name="scheduler.status", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or is_json_mode():
            return emit_json(envelope)
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.command == "scheduler" and getattr(args, "scheduler_command", None) == "tasks":
        from src.application.agent_tools.scheduled_tasks_impl import run_scheduled_tasks_tool

        payload = {}
        for key in ("config_key", "config_path"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        data, warnings, meta = run_scheduled_tasks_tool(payload)
        envelope = build_response(tool_name="scheduler.tasks", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or is_json_mode():
            return emit_json(envelope)
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.command == "scheduler":
        reject_scheduler_run_if_due(bool(args.run_if_due))

    runtime_root = resolve_runtime_root(repo_root=repo_base_fn()).runtime_root

    if args.command == "scheduler":
        payload = run_scheduler_fn(
            config=args.config,
            state_dir=args.state_dir or str((runtime_root / "output_shared" / "state").resolve()),
            state=args.state,
            schedule_key=args.schedule_key,
            account=args.account,
            run_if_due=bool(args.run_if_due),
            mark_notified=bool(args.mark_notified),
            mark_scanned=bool(args.mark_scanned),
            jsonl=bool(args.jsonl),
            force=bool(args.force),
        )
        if is_json_mode() and isinstance(payload, dict):
            return emit_json(payload)
        return 0

    if args.command == "sell-put-cash":
        resolved_config = args.config
        if not resolved_config and getattr(args, "config_key", None):
            resolved_config = str(resolve_runtime_config_path(config_key=args.config_key))
        try:
            payload = query_sell_put_cash_fn(
                config=resolved_config,
                data_config=args.data_config,
                market=args.market,
                broker=getattr(args, "broker", None),
                account=args.account,
                output_format="json" if is_json_mode() else args.format,
                top=args.top,
                no_exchange_rates=bool(args.no_exchange_rates),
                out_dir=args.out_dir or str((runtime_root / "output_shared" / "state").resolve()),
            )
        except ValueError as exc:
            if "account_broker_conflict" in str(exc):
                raise AgentToolError(code="CONFIG_ERROR", message=str(exc)) from exc
            raise
        if is_json_mode() and isinstance(payload, dict):
            return emit_json(payload)
        return 0

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported scheduler command: {args.command}")
