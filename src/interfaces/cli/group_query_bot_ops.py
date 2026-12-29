"""Thin lazy bridge; registering/help never imports the optional plugin."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr
import importlib
import io
import json

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from src.application.plugin_runtime import PluginUnavailableError, require_plugin


def _run_group_query_bot_cli(argv: list[str]) -> int | None:
    parser = argparse.ArgumentParser(prog="om")
    add_group_query_bot_commands(parser.add_subparsers(dest="command", required=True))
    try:
        with redirect_stderr(io.StringIO()):
            args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            raise
        # The full parser owns invalid-input usage text, including all commands.
        return None
    try:
        return handle_group_query_bot_command(args)
    except AgentToolError as err:
        print(json.dumps(build_response(tool_name="om", ok=False,
                                        error=build_error_payload(err)),
                         ensure_ascii=False, indent=2))
        return 2


def add_group_query_bot_commands(subparsers) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_group_query_bot_spec

    build_group_subparser(subparsers, get_group_query_bot_spec())


def handle_group_query_bot_command(args: argparse.Namespace) -> int:
    command = getattr(args, "group_query_bot_command", None)
    try:
        require_plugin("group-query-bot")
        module = importlib.import_module("om_group_query_bot.cli")
        if command == "preflight":
            result = module.run_preflight(args.config, confirm=args.confirm)
        elif command == "serve":
            if not args.confirm:
                raise AgentToolError(
                    code="GROUP_QUERY_BOT_CONFIRM_REQUIRED",
                    message="serve 连接真实飞书与模型，需显式 --confirm",
                    hint="核对专用配置和凭据后加 --confirm")
            result = module.run_serve(args.config)
        elif command == "api-serve":
            result = module.run_api_serve(args.config)
        else:
            raise AgentToolError(code="GROUP_QUERY_BOT_UNKNOWN_COMMAND",
                                 message="未知的群查询bot命令")
    except PluginUnavailableError as exc:
        raise AgentToolError(code=exc.code, message="群查询bot插件未安装或版本不匹配",
                             hint="显式安装匹配版本的group-query-bot插件后重试") from exc
    except AgentToolError:
        raise
    except Exception as exc:
        # Operator errors and transport responses can include secrets; return a stable code only.
        raise AgentToolError(code="GROUP_QUERY_BOT_COMMAND_FAILED",
                             message="群查询bot命令未完成，请核对专用配置、凭据和接入条件") from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
