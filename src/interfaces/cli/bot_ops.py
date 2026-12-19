from __future__ import annotations

import argparse
import json
from typing import Any

from src.application.bot.contracts import AppResult, new_id, to_payload
from src.application.analysis_routing import PROMPT_NOT_OPEN_TEXT
from src.application.bot.host_store import BotHostStore


def add_bot_commands(subparsers: Any) -> argparse.ArgumentParser:
    bot = subparsers.add_parser("bot", help="Bot control, durable inspection, and migration commands")
    bot_sub = bot.add_subparsers(dest="bot_command", required=True)
    from src.interfaces.cli.bot_control_ops import register_bot_control_subcommands
    from src.interfaces.cli.feature_ops import add_feature_configure_parser
    register_bot_control_subcommands(bot_sub)
    add_feature_configure_parser(bot_sub, "bot")

    run = bot_sub.add_parser(
        "run",
        help="[retired] legacy local model run entry (disabled; returns LEGACY_MODEL_PATH_DISABLED)",
    )
    run.add_argument("--text", required=True)
    run_scope = run.add_mutually_exclusive_group()
    run_scope.add_argument("--config-key", default=None, choices=("us", "hk"))
    run_scope.add_argument("--config-path", default=None)
    run.add_argument("--symbol", default=None)
    run.add_argument("--month", default=None)
    run.add_argument("--include-events", action="store_true")
    run.add_argument("--host-db", default=None, help="optional Bot Host SQLite path (unused while retired)")
    run.add_argument("--session-key", default=None, help="optional session key (unused while retired)")
    run_model = run.add_mutually_exclusive_group()
    run_model.add_argument(
        "--model-config-json",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy local model path is disabled",
    )
    run_model.add_argument(
        "--bot-config",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy local model path is disabled",
    )

    eval_cmd = bot_sub.add_parser(
        "eval",
        help="[retired] legacy Bot eval entry (disabled; returns LEGACY_MODEL_PATH_DISABLED)",
    )
    eval_cmd.add_argument("--fixture", required=True)
    eval_cmd.add_argument("--text", default="请根据 eval fixture 回答这个只读问题")
    eval_cmd.add_argument("--config-key", default="us", choices=("us", "hk"))
    eval_cmd.add_argument("--symbol", default=None)
    eval_cmd.add_argument("--month", default=None)
    eval_cmd.add_argument("--include-events", action="store_true")
    eval_model = eval_cmd.add_mutually_exclusive_group()
    eval_model.add_argument(
        "--model-config-json",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled",
    )
    eval_model.add_argument(
        "--bot-config",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled",
    )
    eval_model.add_argument(
        "--model-turn-json",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled",
    )
    eval_model.add_argument(
        "--model-turn-json-file",
        default=None,
        help="[retired] accepted only for CLI compatibility; legacy Bot eval path is disabled",
    )

    runs = bot_sub.add_parser("runs", help="list durable Bot runs")
    runs.add_argument("--host-db", required=True)
    runs.add_argument("--limit", type=int, default=20)

    cancel = bot_sub.add_parser("cancel", help="request cancellation of a running Bot run")
    cancel.add_argument("--host-db", required=True)
    cancel.add_argument("--run-id", required=True)

    events = bot_sub.add_parser("events", help="poll durable Bot run events")
    events.add_argument("--host-db", required=True)
    events.add_argument("--run-id", required=True)
    events.add_argument("--after-event-id", default=None)

    replies = bot_sub.add_parser("replies", help="list durable Bot reply outbox entries")
    replies.add_argument("--host-db", required=True)
    replies.add_argument("--limit", type=int, default=50)
    migrate = bot_sub.add_parser("migrate", help="inspect or apply one-time Bot migration while all writers are stopped")
    migrate.add_argument("--host-db", required=True)
    migrate.add_argument("--config", action="append", default=[])
    mode = migrate.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    migrate.add_argument("--writers-stopped", action="store_true")
    return bot


def handle_bot_command(args: argparse.Namespace) -> dict[str, Any] | int:
    if getattr(args, "bot_control_command", None):
        from src.interfaces.cli.bot_control_ops import handle_bot_control_command
        return handle_bot_control_command(args)
    if args.bot_command == "configure":
        from src.interfaces.cli.feature_ops import run_feature_configure
        return run_feature_configure(args)
    if args.bot_command == "migrate":
        from src.application.bot.migration import migrate_bot
        return migrate_bot(host_db=args.host_db, config_paths=args.config, apply=args.apply, writers_stopped=args.writers_stopped)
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
