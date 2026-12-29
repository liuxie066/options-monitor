from __future__ import annotations

import argparse
import json
from typing import Any

from src.application.bot.contracts import AppResult, new_id, to_payload
from src.application.analysis_routing import PROMPT_NOT_OPEN_TEXT
from src.application.bot.host_store import BotHostStore


def add_bot_commands(subparsers: Any) -> argparse.ArgumentParser:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.accounts_config import get_bot_spec

    return build_group_subparser(subparsers, get_bot_spec())


def handle_bot_command(args: argparse.Namespace) -> dict[str, Any] | int:
    if getattr(args, "bot_control_command", None):
        from src.interfaces.cli.bot_control_ops import handle_bot_control_command
        return handle_bot_control_command(args)
    if args.bot_command == "configure":
        from src.interfaces.cli.feature_ops import run_feature_configure
        return run_feature_configure(args)
    if args.bot_command == "run":
        request_id = new_id("req")
        return to_payload(
            AppResult(
                status="not_ready",
                ok=False,
                error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_cli_bot_run_disabled"},
                user_response=PROMPT_NOT_OPEN_TEXT,
                request_id=request_id,
                decision_trace={"legacy_model_disabled": True},
            ),
            include_events=bool(args.include_events),
        )

    if args.bot_command == "runs":
        store = BotHostStore(args.host_db)
        store.mark_stale_runs_interrupted()
        return {
            "ok": True,
            "status": "answered",
            "runs": [_run_summary(item) for item in store.list_runs(limit=args.limit)],
        }

    if args.bot_command == "cancel":
        cancelled = BotHostStore(args.host_db).request_cancel(args.run_id)
        return {
            "ok": cancelled,
            "status": "cancel_requested" if cancelled else "not_ready",
            "run_id": args.run_id,
            "user_response": (
                "已请求取消 Bot 运行。"
                if cancelled
                else "该运行不存在、已作出准入决定或已进入终态。"
            ),
        }

    if args.bot_command == "events":
        store = BotHostStore(args.host_db)
        events = store.run_events(args.run_id, after_event_id=args.after_event_id)
        return {
            "ok": True,
            "status": "answered",
            "run_id": args.run_id,
            "events": list(events),
        }

    if args.bot_command == "replies":
        return {
            "ok": True,
            "status": "answered",
            "replies": [_reply_summary(item) for item in BotHostStore(args.host_db).list_replies(limit=args.limit)],
        }

    if args.bot_command == "eval":
        request_id = new_id("req")
        return to_payload(
            AppResult(
                status="not_ready",
                ok=False,
                error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_cli_bot_eval_disabled"},
                user_response=PROMPT_NOT_OPEN_TEXT,
                request_id=request_id,
                decision_trace={"legacy_model_disabled": True},
            ),
            include_events=bool(args.include_events),
        )

    return {
        "ok": False,
        "status": "failed",
        "user_response": f"unsupported bot command: {getattr(args, 'bot_command', None)}",
    }


def _run_summary(record: dict[str, Any]) -> dict[str, Any]:
    response = _json_dict(record.get("response_json"))
    return {
        "run_id": record.get("run_id"),
        "session_key": record.get("session_key"),
        "status": record.get("status"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "termination_reason": record.get("termination_reason"),
        "metrics": _json_dict(record.get("metrics_json")),
        "response_status": response.get("status"),
    }


def _reply_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_key": record.get("delivery_key"),
        "channel": record.get("channel"),
        "session_key": record.get("session_key"),
        "run_id": record.get("run_id"),
        "status": record.get("status"),
        "attempt_count": int(record.get("attempt_count") or 0),
        "next_attempt_at": record.get("next_attempt_at"),
        "last_error": record.get("last_error"),
    }


def _json_dict(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value or "{}"))
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}
