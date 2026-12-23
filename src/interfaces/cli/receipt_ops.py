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
    parser = subparsers.add_parser("receipts", help="read persisted trade, monitor, and scheduled receipts")
    sub = parser.add_subparsers(dest="receipts_command", required=True)
    read = sub.add_parser("read", help="query retained receipts with signed cursor pagination")
    read.add_argument("--type", choices=("trade", "monitor", "scheduled"), default=None)
    read.add_argument("--account", default=None)
    read.add_argument("--market", choices=("US", "HK", "us", "hk"), default=None)
    read.add_argument("--start-time", default=None)
    read.add_argument("--end-time", default=None)
    read.add_argument("--deal-id", default=None)
    read.add_argument("--run-id", default=None)
    read.add_argument("--event-id", default=None)
    read.add_argument("--symbol", default=None)
    read.add_argument("--limit", type=int, default=10)
    read.add_argument("--cursor", default=None)
    read.add_argument("--config-key", choices=("us", "hk"), default=None)
    read.add_argument("--config-path", "--config", dest="config_path", default=None)
    read.add_argument("--format", choices=("text", "json"), default="json")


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
