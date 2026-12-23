"""Native CLI commands for option candidate queries, rank-explain, and filter-explain."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from src.application.agent_tool_config import repo_base, resolve_runtime_config_path
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.agent_tools.candidate import (
    _candidate_filter_explain_tool,
    _candidate_rank_explain_tool,
    _normalize_candidate_filter_bot_input,
)
from src.application.option_candidates import (
    normalize_queries,
    option_candidates_context,
    option_candidates_tool,
)
from src.application.runtime_paths import resolve_runtime_root
from src.interfaces.cli.cli_runtime import emit_json, explicit_runtime_root, is_json_mode


def add_candidate_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser("candidates", help="query option candidates and explain ranking or filtering")
    sub = parser.add_subparsers(dest="candidates_command", required=True)

    query = sub.add_parser("query", help="query live or closed-market reference option candidates")
    query.add_argument("--symbol", default=None)
    query.add_argument("--strategy", choices=("short_put", "short_call"), default=None)
    query.add_argument("--strike", type=float, default=None)
    query.add_argument("--max-abs-delta", type=float, default=None)
    query.add_argument("--dte", default=None, help="inclusive DTE range MIN,MAX")
    query.add_argument("--queries-json", default=None, help="JSON list of 1..5 query objects")
    query.add_argument("--request-file", default=None, help="JSON file with queries list or {queries: [...]}")
    query.add_argument("--config-key", choices=("us", "hk"), default=None)
    query.add_argument("--config-path", "--config", dest="config_path", default=None)
    query.add_argument("--format", choices=("text", "json"), default="json")

    rank = sub.add_parser("rank-explain", help="explain candidate ranking from a sealed opening snapshot")
    rank.add_argument("--account", required=True)
    rank.add_argument("--mode", choices=("put", "call", "all"), default="all")
    rank.add_argument("--config-key", choices=("us", "hk"), default=None)
    rank.add_argument("--config-path", "--config", dest="config_path", default=None)
    rank.add_argument("--top-n", type=int, default=None)
    rank.add_argument("--limit", type=int, default=None)
    rank.add_argument("--cursor", default=None)
    rank.add_argument("--symbol", default=None)
    rank.add_argument("--run-id", default=None)
    rank.add_argument("--runtime-root", default=None)
    rank.add_argument("--format", choices=("text", "json"), default="json")

    filt = sub.add_parser("filter-explain", help="explain why contracts were filtered out")
    filt.add_argument("--symbol", required=True)
    filt.add_argument("--account", required=True)
    filt.add_argument("--config-key", choices=("us", "hk"), default=None)
    filt.add_argument("--config-path", "--config", dest="config_path", default=None)
    filt.add_argument("--runtime-root", default=None)
    filt.add_argument("--conversation-id", default=None)
    filt.add_argument("--limit", type=int, default=None)
    filt.add_argument("--cursor", default=None)
    filt.add_argument("--rule", default=None)
    filt.add_argument("--function", default=None)
    filt.add_argument("--run-id", default=None)
    filt.add_argument("--run-selector", choices=("latest", "latest_notification"), default=None)
    filt.add_argument("--notification-date", default=None)
    filt.add_argument("--format", choices=("text", "json"), default="json")


def _parse_dte(raw: str | None) -> list[int] | None:
    if raw is None or not str(raw).strip():
        return None
    parts = [item.strip() for item in str(raw).split(",") if item.strip()]
    if len(parts) != 2:
        raise AgentToolError(code="INPUT_ERROR", message="--dte must be MIN,MAX (two integers)")
    try:
        return [int(parts[0]), int(parts[1])]
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message="--dte must contain integers: MIN,MAX") from exc


def _build_queries_payload(args: argparse.Namespace) -> dict[str, Any]:
    has_single = any(
        getattr(args, attr, None) is not None
        for attr in ("symbol", "strategy", "strike", "max_abs_delta", "dte")
    )
    has_batch = bool(args.queries_json or args.request_file)
    if args.queries_json and args.request_file:
        raise AgentToolError(code="INPUT_ERROR", message="provide either --queries-json or --request-file, not both")
    if has_single and has_batch:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="single-query flags cannot be combined with --queries-json or --request-file",
        )
    if args.request_file:
        try:
            path = Path(args.request_file).expanduser()
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AgentToolError(code="INPUT_ERROR", message=f"failed to read --request-file: {exc}") from exc
        if isinstance(raw, list):
            return {"queries": raw}
        if isinstance(raw, dict):
            return raw
        raise AgentToolError(code="INPUT_ERROR", message="--request-file must contain a JSON object or list")
    if args.queries_json:
        try:
            raw = json.loads(args.queries_json)
        except ValueError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=f"invalid --queries-json: {exc}") from exc
        if isinstance(raw, list):
            return {"queries": raw}
        if isinstance(raw, dict):
            return raw
        raise AgentToolError(code="INPUT_ERROR", message="--queries-json must decode to a JSON list or object")
    if not args.symbol or not args.strategy:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="candidates query requires --symbol and --strategy (or --queries-json / --request-file)",
        )
    item: dict[str, Any] = {"symbol": args.symbol, "strategy": args.strategy}
    if args.strike is not None:
        item["strike"] = args.strike
    if args.max_abs_delta is not None:
        item["max_abs_delta"] = args.max_abs_delta
    dte = _parse_dte(args.dte)
    if dte is not None:
        item["dte"] = dte
    return {"queries": [item]}


def _emit_or_text(envelope: dict[str, Any], *, output_format: str) -> int:
    if output_format == "json" or is_json_mode():
        return emit_json(envelope)
    sys.stdout.write(json.dumps(envelope.get("data"), ensure_ascii=False, indent=2) + "\n")
    return 0 if envelope.get("ok", True) else 2


def handle_candidate_command(args: argparse.Namespace) -> int:
    cmd = args.candidates_command
    if cmd == "query":
        payload = _build_queries_payload(args)
        try:
            normalize_queries(payload)
        except ValueError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        config_paths: list[Path] | None = None
        if args.config_path or args.config_key:
            resolved = resolve_runtime_config_path(config_key=args.config_key, config_path=args.config_path)
            config_paths = [resolved]
        runtime_root = resolve_runtime_root(
            repo_root=repo_base(),
            runtime_root=explicit_runtime_root(),
        ).runtime_root
        with option_candidates_context(config_paths=config_paths, runtime_root=runtime_root):
            data, warnings, meta = option_candidates_tool(payload)
        return _emit_or_text(
            build_response(tool_name="candidates.query", ok=True, data=data, warnings=warnings, meta=meta),
            output_format=args.format,
        )

    if cmd == "rank-explain":
        payload: dict[str, Any] = {"account": args.account, "mode": args.mode}
        for key in ("config_key", "config_path", "top_n", "limit", "cursor", "symbol", "run_id", "runtime_root"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if "runtime_root" not in payload and explicit_runtime_root():
            payload["runtime_root"] = explicit_runtime_root()
        data, warnings, meta = _candidate_rank_explain_tool(payload)
        return _emit_or_text(
            build_response(tool_name="candidates.rank_explain", ok=True, data=data, warnings=warnings, meta=meta),
            output_format=args.format,
        )

    if cmd == "filter-explain":
        payload = {"symbol": args.symbol, "account": args.account}
        for key in (
            "config_key",
            "config_path",
            "runtime_root",
            "conversation_id",
            "limit",
            "cursor",
            "rule",
            "function",
            "run_id",
            "run_selector",
            "notification_date",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if "runtime_root" not in payload and explicit_runtime_root():
            payload["runtime_root"] = explicit_runtime_root()
        try:
            payload = _normalize_candidate_filter_bot_input(payload)
        except ValueError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        data, warnings, meta = _candidate_filter_explain_tool(payload)
        return _emit_or_text(
            build_response(tool_name="candidates.filter_explain", ok=True, data=data, warnings=warnings, meta=meta),
            output_format=args.format,
        )

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported candidates command: {cmd}")


__all__ = ["add_candidate_commands", "handle_candidate_command"]
