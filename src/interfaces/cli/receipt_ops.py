"""Native CLI command for reading persisted trade, monitor, and scheduled receipts."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.agent_tools.receipts import _receipt_read
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_receipt_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.strategy_query import get_receipts_spec

    build_group_subparser(subparsers, get_receipts_spec())


def handle_receipt_command(args: argparse.Namespace) -> int:
    if args.receipts_command != "read":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported receipts command: {args.receipts_command}")
    if args.limit is not None and not 1 <= int(args.limit) <= 50:
        raise AgentToolError(code="INPUT_ERROR", message="--limit must be between 1 and 50")
    payload: dict[str, Any] = {}
    for key in (
        "type",
        "account",
        "market",
        "start_time",
        "end_time",
        "deal_id",
        "run_id",
        "event_id",
        "symbol",
        "limit",
        "cursor",
        "config_key",
        "config_path",
    ):
        val = getattr(args, key, None)
        if val is not None:
            payload[key] = val
    data, warnings, meta = _receipt_read(payload)
    envelope = build_response(tool_name="receipts.read", ok=True, data=data, warnings=warnings, meta=meta)
    if args.format == "json" or is_json_mode():
        return emit_json(envelope)
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return 0


__all__ = ["add_receipt_commands", "handle_receipt_command"]
