from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.inbound import (
    build_feishu_ws_settings,
    check_feishu_ws_settings,
    handle_feishu_payload,
    purge_existing_feishu_expired_replies,
    serve_feishu_ws,
)
from src.application.settings import resolve_command_env_file
from src.interfaces.cli.cli_runtime import emit_json


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _print(payload: dict[str, Any]) -> int:
    return emit_json(payload)


def add_inbound_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_inbound_spec

    build_group_subparser(subparsers, get_inbound_spec())


def register_feishu_transport_commands(inbound_sub: Any, *, event_name: str = "feishu", serve_name: str = "feishu-ws") -> None:
    from src.interfaces.cli.command_spec import add_action_arguments
    from src.interfaces.cli.specs.ops_hidden import get_feishu_transport_actions

    for action in get_feishu_transport_actions(event_name=event_name, serve_name=serve_name):
        sub_parser = inbound_sub.add_parser(action.name, help=action.help or action.description)
        add_action_arguments(sub_parser, action)


def _load_json_payload(*, json_text: str | None, file_path: str | None, stdin_enabled: bool = False) -> dict[str, Any]:
    try:
        if file_path:
            payload = json.loads(Path(file_path).read_text(encoding="utf-8"))
        elif stdin_enabled:
            payload = json.loads(sys.stdin.read())
        elif json_text:
            payload = json.loads(json_text)
        else:
            raise AgentToolError(code="INPUT_ERROR", message="missing JSON payload")
    except AgentToolError:
        raise
    except Exception as exc:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="failed to parse JSON payload",
            details={"error": f"{type(exc).__name__}: {exc}"},
        ) from exc
    if not isinstance(payload, dict):
        raise AgentToolError(code="INPUT_ERROR", message="JSON payload must be an object")
    return payload


def handle_inbound_command(
    args: argparse.Namespace,
    *,
    handle_feishu_payload_fn: Callable[..., dict[str, Any]] = handle_feishu_payload,
    build_feishu_ws_settings_fn: Callable[..., Any] = build_feishu_ws_settings,
    check_feishu_ws_settings_fn: Callable[..., dict[str, Any]] = check_feishu_ws_settings,
    serve_feishu_ws_fn: Callable[..., Any] = serve_feishu_ws,
) -> int:
    if args.inbound_command == "feishu":
        out = handle_feishu_payload_fn(
            _load_json_payload(
                json_text=args.input_json,
                file_path=args.input_file,
                stdin_enabled=bool(args.stdin),
            ),
            config_key=args.config_key,
            config_path=args.config_path,
            audit_db=args.audit_db,
            bot_config_path=args.bot_config,
        )
        if args.format == "text":
            data_raw = out.get("data")
            data = data_raw if isinstance(data_raw, dict) else {}
            text = str(data.get("response_text") or data.get("challenge") or "").strip() or _dumps(out)
            sys.stdout.write(text + "\n")
            return 0 if out.get("ok", True) else 2
        return _print(out)

    if args.inbound_command == "feishu-ws":
        resolved_env_file = resolve_command_env_file(args.env_file) or args.env_file
        if not args.check:
            purge_existing_feishu_expired_replies(
                audit_db=args.audit_db,
                environ=os.environ,
                env_file=resolved_env_file,
            )
        if args.credential_env_file and not args.check:
            raise AgentToolError(
                code="INPUT_ERROR",
                message="--credential-env-file is only supported with --check",
            )
        settings = build_feishu_ws_settings_fn(
            config_key=args.config_key,
            config_path=args.config_path,
            bot_config_path=args.bot_config,
            audit_db=args.audit_db,
            reply_enabled=False if bool(args.no_reply) else None,
            reply_in_thread=args.reply_in_thread,
            max_reply_chars=args.max_reply_chars,
            queue_size=args.queue_size,
            environ=os.environ,
            env_file=resolved_env_file,
            credential_env_file=args.credential_env_file,
            metadata_only=bool(args.check),
        )
        if args.check:
            return _print(check_feishu_ws_settings_fn(settings))
        serve_feishu_ws_fn(settings, lock_path=args.lock_path)
        return 0

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported inbound command: {args.inbound_command}")
