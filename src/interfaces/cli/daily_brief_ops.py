from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools.daily_brief import query_daily_brief_tool_view, read_daily_brief_view
from src.application.runtime_paths import resolve_runtime_root
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_daily_brief_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "daily-brief",
        help="read the canonical local Daily Decision Brief without refreshing or sending",
    )
    daily_sub = parser.add_subparsers(dest="daily_brief_command", required=True)

    latest = daily_sub.add_parser("latest", help="read the latest available brief")
    _add_latest_arguments(latest)

    day = daily_sub.add_parser("day", help="read a trading-day brief")
    _add_day_arguments(day)
    day.add_argument("--date", dest="market_trading_date", required=True, help="market trading date YYYY-MM-DD")
    day.add_argument("--revision", type=int, help="exact non-negative revision")


def _add_latest_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--account", help="optional account label; omitted reads all enabled accounts")
    parser.add_argument("--market", choices=("US", "HK", "us", "hk"), help="optional market; omitted reads all")
    parser.add_argument("--section", default=None, help="optional bounded report section")
    parser.add_argument("--cursor", default=None, help="optional pagination cursor")
    parser.add_argument("--json", action="store_true", help="print structured JSON instead of Markdown")


def _add_day_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--account", required=True, help="account label such as lx")
    parser.add_argument("--market", choices=("US", "HK", "us", "hk"), required=True, help="explicit market for historical queries")
    parser.add_argument("--section", default=None, help="optional bounded report section")
    parser.add_argument("--cursor", default=None, help="optional pagination cursor")
    parser.add_argument("--json", action="store_true", help="print structured JSON instead of Markdown")


def handle_daily_brief_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path],
) -> int:
    command = str(args.daily_brief_command or "")
    repo_root = repo_base_fn()
    runtime_root = resolve_runtime_root(repo_root=repo_root).runtime_root
    revision = getattr(args, "revision", None)
    market_trading_date = getattr(args, "market_trading_date", None)
    section = getattr(args, "section", None)
    cursor = getattr(args, "cursor", None)
    if command == "latest":
        revision = None
        market_trading_date = None
    elif command != "day":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported daily-brief command: {command}")
    if revision is not None and revision < 0:
        raise AgentToolError(code="INPUT_ERROR", message="revision must be non-negative")

    if section is not None or cursor is not None:
        tool_payload: dict[str, object] = {}
        if getattr(args, "account", None):
            tool_payload["account"] = args.account
        if getattr(args, "market", None):
            tool_payload["market"] = args.market
        if market_trading_date is not None:
            tool_payload["date"] = market_trading_date
        if revision is not None:
            tool_payload["revision"] = revision
        if section is not None:
            tool_payload["section"] = section
        if cursor is not None:
            tool_payload["cursor"] = cursor
        data, _warnings, _meta = query_daily_brief_tool_view(tool_payload)
        if args.json or is_json_mode():
            return emit_json(data)
        text = str(data.get("text") or data.get("rendered_markdown") or "").rstrip()
        sys.stdout.write(text + "\n")
        return 0

    try:
        data = read_daily_brief_view(
            base=runtime_root,
            account=getattr(args, "account", None),
            market=getattr(args, "market", None),
            market_trading_date=market_trading_date,
            revision=revision,
        )
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    if args.json or is_json_mode():
        return emit_json(data)
    sys.stdout.write(str(data["rendered_markdown"]).rstrip() + "\n")
    return 0


__all__ = ["add_daily_brief_commands", "handle_daily_brief_command"]
