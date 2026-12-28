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
    sub = parser.add_subparsers(dest="scheduler_command", required=True)
    status = sub.add_parser("status", help="read-only scheduler window and target evaluation")
    status.add_argument("--config-key", choices=("us", "hk"), default=None)
    status.add_argument("--config-path", "--config", dest="config_path", default=None)
    status.add_argument("--state-dir", default=None)
    status.add_argument("--state", default=None)
    status.add_argument("--schedule-key", default=None)
    status.add_argument("--account", default=None)
    status.add_argument("--force", action="store_true")
    status.add_argument("--format", choices=("text", "json"), default="json")

    tasks = sub.add_parser("tasks", help="list deployment-level scheduled tasks and enabled/active status")
    tasks.add_argument("--config-key", choices=("us", "hk"), default=None)
    tasks.add_argument("--config-path", "--config", dest="config_path", default=None)
    tasks.add_argument("--format", choices=("text", "json"), default="json")


def add_scheduler_commands(subparsers: Any, *, scheduler_subcommand_mode: bool = False) -> None:
    scheduler = subparsers.add_parser("scheduler", help="scan scheduler / frequency controller")
    if scheduler_subcommand_mode:
        add_scheduler_subcommands(scheduler)
    else:
        scheduler.add_argument("--config", required=True)
        scheduler.add_argument("--state-dir", default=None)
        scheduler.add_argument("--state", default=None)
        scheduler.add_argument("--schedule-key", default="schedule")
        scheduler.add_argument("--account", default=None)
        scheduler.add_argument("--run-if-due", action="store_true")
        scheduler.add_argument("--mark-notified", action="store_true")
        scheduler.add_argument("--mark-scanned", action="store_true")
        scheduler.add_argument("--jsonl", action="store_true")
        scheduler.add_argument("--force", action="store_true")

    sell_put_cash = subparsers.add_parser("sell-put-cash", help="query cash headroom for sell-put")
    sell_put_cash.add_argument("--config", "--config-path", dest="config", default=None)
    sell_put_cash.add_argument("--config-key", choices=("us", "hk"), default=None)
    sell_put_cash.add_argument("--data-config", default=None)
    sell_put_cash.add_argument("--market", dest="market", default=None)
    sell_put_cash.add_argument("--broker", dest="broker", default=None)
    sell_put_cash.add_argument("--account", default=None)
    sell_put_cash.add_argument("--format", choices=("text", "json"), default="text")
    sell_put_cash.add_argument("--top", type=int, default=10)
    sell_put_cash.add_argument("--no-exchange-rates", action="store_true")
    sell_put_cash.add_argument("--out-dir", default=None)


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
