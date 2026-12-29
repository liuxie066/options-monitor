from __future__ import annotations

import argparse
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.notification_pipeline import preview_notification
from src.application.scan_pipeline import run_scan
from src.application.symbol_mutations import split_symbol_whitelist
from src.interfaces.cli.cli_runtime import explicit_runtime_root, is_json_mode


def add_operator_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.operator import (
        get_close_advice_spec,
        get_notify_spec,
        get_position_advice_spec,
        get_scan_spec,
    )

    build_group_subparser(subparsers, get_scan_spec())
    build_group_subparser(subparsers, get_close_advice_spec())
    build_group_subparser(subparsers, get_position_advice_spec())
    build_group_subparser(subparsers, get_notify_spec())


def _scan_execution_stages(result: dict[str, Any], *, config_key: str | None) -> dict[str, Any]:
    ok = bool(result.get("ok", True))
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    verification = data.get("artifact_verification") if isinstance(data.get("artifact_verification"), dict) else {}
    written = verification.get("written_this_invocation") is True
    matches = verification.get("content_matches_rows") is True
    exists = verification.get("exists") is True
    if not ok:
        persisted_status = "failed"
        persisted_reason = "scan_failed"
    elif exists and written and matches:
        persisted_status = "verified"
        persisted_reason = None
    elif exists and not matches:
        persisted_status = "unverified"
        persisted_reason = "artifact_content_mismatch"
    elif not exists:
        persisted_status = "unverified"
        persisted_reason = "artifact_not_written"
    else:
        persisted_status = "unverified"
        persisted_reason = "artifact_not_written_this_invocation"
    return {
        "accepted": {
            "status": "accepted" if ok else "rejected",
            "invocation_kind": "scan",
            "run_created": False,
            "wrapper_run_id": None,
            "run_id": None,
            "market": str(config_key).upper() if config_key else None,
            "accounts": sorted((data.get("summary") or {}).get("account_counts", {}).keys())
            if isinstance(data.get("summary"), dict)
            else [],
            "scheduler_skipped_accounts": [],
        },
        "persisted_verified": {
            "status": persisted_status,
            "reason": persisted_reason,
            "verified_accounts": [],
            "missing_accounts": [],
            "failed_accounts": [],
            "artifact_verification": verification,
        },
        "notification_delivery": {
            "status": "not_applicable",
            "reason": "scan_does_not_send_notifications",
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": [],
        },
    }


def handle_operator_command(
    args: argparse.Namespace,
    *,
    run_scan_fn: Callable[..., dict[str, Any]] = run_scan,
    preview_notification_fn: Callable[..., dict[str, Any]] = preview_notification,
) -> dict[str, Any]:
    if args.command == "scan":
        items = split_symbol_whitelist(args.symbols)
        symbols = [item.upper() for item in items] if items is not None else None
        scan_kwargs: dict[str, Any] = {
            "config_key": args.config_key,
            "config_path": args.config_path,
            "symbols": symbols,
            "top_n": args.top_n,
            "no_context": bool(args.no_context),
        }
        if getattr(args, "data_config", None):
            scan_kwargs["data_config"] = args.data_config
        result = run_scan_fn(**scan_kwargs)
        if is_json_mode() and isinstance(result, dict):
            result = dict(result)
            result["execution_stages"] = _scan_execution_stages(result, config_key=args.config_key)
        return result

    if args.command == "close-advice":
        if getattr(args, "close_advice_command", None) == "configure":
            from src.interfaces.cli.feature_ops import run_feature_configure

            return run_feature_configure(args)
        if getattr(args, "close_advice_command", None) == "read":
            from src.application.agent_tools.close_advice import _close_advice_read_tool

            payload: dict[str, Any] = {}
            for key in ("config_key", "config_path", "market_scope", "run_id", "runs_root", "report_path", "csv_path", "output_dir"):
                val = getattr(args, key, None)
                if val is not None:
                    payload[key] = val
            query: dict[str, Any] = {}
            for key in ("account", "symbol", "option_type", "side", "strike", "expiration", "limit"):
                val = getattr(args, key, None)
                if val is not None:
                    query[key] = val
            if query:
                payload["query"] = query
            data, warnings, meta = _close_advice_read_tool(payload)
            return build_response(tool_name="close_advice.read", ok=True, data=data, warnings=warnings, meta=meta)
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"unsupported close-advice command: {getattr(args, 'close_advice_command', None)}",
        )

    if args.command == "position-advice":
        if args.position_advice_command == "read":
            from src.application.agent_tools.position_advice_read_impl import position_advice_read_tool

            payload: dict[str, Any] = {}
            for key in ("account", "market", "action"):
                val = getattr(args, key, None)
                if val is not None:
                    payload[key] = val
            data, warnings, meta = position_advice_read_tool(payload)
            return build_response(tool_name="position_advice.read", ok=True, data=data, warnings=warnings, meta=meta)
        import json
        from pathlib import Path
        from src.application.tool_execution import execute_tool

        try:
            request_path = Path(args.request_file)
            if request_path.stat().st_size > 262144:
                raise ValueError("position advice request must not exceed 256 KiB")
            payload = json.loads(request_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("position advice request must be a JSON object")
            if args.config_key:
                payload["config_key"] = args.config_key
            if getattr(args, "config_path", None):
                payload["config_path"] = args.config_path
        except (OSError, ValueError) as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        tool_name = {
            "roll-down": "short_put_roll_candidates",
            "roll-up": "covered_call_roll_candidates",
        }.get(args.position_advice_command, "position_advice_evaluate")
        result = execute_tool(tool_name, payload)
        if not result["ok"]:
            raise AgentToolError(**result["error"])
        return result["data"]

    if args.command == "notify" and args.notify_command == "preview":
        return preview_notification_fn(
            account=args.account,
            market=args.market,
            date=args.date,
            revision=args.revision,
        )

    if args.command == "notify" and args.notify_command == "perception":
        from src.application.agent_tools.notification_perception import _notification_perception_read_tool

        if args.limit is not None and not 1 <= int(args.limit) <= 50:
            raise AgentToolError(code="INPUT_ERROR", message="--limit must be between 1 and 50")
        payload = {}
        for key in ("run_id", "conversation_id", "event_kind", "start_utc", "end_utc", "limit", "cursor", "runtime_root"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if "runtime_root" not in payload and explicit_runtime_root():
            payload["runtime_root"] = explicit_runtime_root()
        data, warnings, meta = _notification_perception_read_tool(payload)
        return build_response(tool_name="notify.perception", ok=True, data=data, warnings=warnings, meta=meta)

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported operator command: {args.command}")
