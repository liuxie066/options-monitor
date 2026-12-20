from __future__ import annotations

import argparse
from collections.abc import Callable
from importlib import import_module
import json
import sys
from typing import Any

_CLI_SYMBOL_MODULES = {
    "src.application.pipeline_runtime": ('run_scan_pipeline',),
    "src.application.version_check": ('check_version_update',),
    "src.interfaces.cli.account_ops": (
        "add_account",
        "add_account_commands",
        "edit_account",
        "handle_account_command",
        "remove_account",
    ),
    "src.interfaces.cli.analysis_ops": ("add_analysis_commands", "handle_analysis_command"),
    "src.interfaces.cli.bot_control_ops": ('check_bot_llm', 'handle_bot_control_command', 'handle_bot_turn',),
    "src.interfaces.cli.channel_ops": ('add_channel_commands', 'handle_channel_command',),
    "src.interfaces.cli.feature_ops": ('add_holdings_commands', 'run_feature_configure',),
    "src.interfaces.cli.home": (
        "command_guide",
        "interactive_home",
        "render_credential_readiness",
        "render_settings_doctor",
        "render_setup_check",
    ),
    "src.interfaces.cli.inbound_ops": (
        "add_inbound_commands",
        "build_feishu_ws_settings",
        "check_feishu_ws_settings",
        "handle_feishu_payload",
        "handle_inbound_command",
        "serve_feishu_ws",
    ),
    "src.interfaces.cli.config_ops": (
        "_validate_runtime_config",
        "add_config_commands",
        "build_yaml_bot_config_file",
        "build_yaml_runtime_config_file",
        "explain_yaml_config_key",
        "get_runtime_config_value",
        "handle_config_command",
        "init_yaml_config",
        "set_yaml_symbol_config",
        "validate_yaml_runtime_config",
    ),
    "src.interfaces.cli.bot_ops": ('add_bot_commands', 'handle_bot_command',),
    "src.interfaces.cli.decision_history_ops": ('add_decision_history_commands', 'handle_decision_history_command',),
    "src.interfaces.cli.daily_brief_ops": ('add_daily_brief_commands', 'handle_daily_brief_command',),
    "src.interfaces.cli.operator_ops": ('add_operator_commands', 'handle_operator_command', 'preview_notification', 'run_scan',),
    "src.interfaces.cli.option_performance": ('add_option_performance_commands', 'handle_option_performance_command',),
    "src.interfaces.cli.portfolio_ops": ('add_portfolio_commands', 'handle_portfolio_command',),
    "src.interfaces.cli.plugin_ops": ('add_plugin_commands', 'handle_plugin_command',),
    "src.interfaces.cli.report_ops": ('add_report_commands', 'handle_report_command',),
    "src.interfaces.cli.group_query_bot_ops": ('add_group_query_bot_commands', 'handle_group_query_bot_command',),
    "src.interfaces.quality.cli": ('add_quality_commands', 'handle_quality_command',),
    "src.interfaces.cli.observability_ops": (
        "add_diagnostic_commands",
        "add_runtime_observability_commands",
        "collect_runtime_logs",
        "collect_runtime_runs",
        "execute_tool",
        "format_runtime_logs",
        "format_runtime_runs",
        "format_runtime_status_journal_summary",
        "format_runtime_status_summary",
        "handle_observability_command",
        "run_healthcheck",
        "runtime_status_payload_from_args",
        "support_bundle_response",
    ),
    "src.interfaces.cli.research": ('add_research_commands', 'handle_research_command',),
    "src.interfaces.cli.run_ops": ('add_run_commands', 'handle_run_command', 'run_tick', 'run_tick_cron',),
    "src.interfaces.cli.scheduler_ops": (
        "add_scheduler_commands",
        "handle_scheduler_command",
        "query_sell_put_cash",
        "run_scheduler",
    ),
    "src.interfaces.cli.secret_ops": ('add_secret_commands', 'read_credential_readiness', 'run_store_command',),
    "src.interfaces.cli.service_ops": (
        "add_service_update_commands",
        "capture_preserved_timer_activation_states",
        "handle_service_update_command",
        "load_service_profile",
        "render_service_bundle",
        "service_cleanup",
        "service_drift",
        "service_preflight",
        "service_repo_base",
        "service_rollback",
        "service_status_from_profile",
        "service_upgrade",
        "service_upgrade_check",
        "service_upgrade_verify",
        "write_service_bundle",
    ),
    "src.interfaces.cli.settings_ops": (
        "add_settings_commands",
        "diagnose_effective_settings",
        "explain_effective_setting",
        "handle_settings_command",
        "inspect_effective_settings",
    ),
    "src.interfaces.cli.setup_ops": ('add_setup_commands', 'handle_setup_command', 'run_setup_check', 'run_setup_init',),
}
_CLI_SYMBOL_OWNERS = {name: module for module, names in _CLI_SYMBOL_MODULES.items() for name in names}
_CLI_SYMBOL_ALIASES = {'run_scan_pipeline': 'main'}


def __getattr__(name: str):
    module = _CLI_SYMBOL_OWNERS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), _CLI_SYMBOL_ALIASES.get(name, name))
    globals()[name] = value
    return value


def _lazy_cli_symbol(name: str):
    # Resolve through the module namespace so callers can still replace a dependency.
    if name in globals():
        return globals()[name]
    return __getattr__(name)


# Services enter through -m; keep the independent group plugin out of scan imports.
if __name__ == "__main__" and sys.argv[1:2] == ["group-query-bot"]:
    from src.interfaces.cli.group_query_bot_ops import _run_group_query_bot_cli

    group_exit = _run_group_query_bot_cli(sys.argv[1:])
    if group_exit is not None:
        raise SystemExit(group_exit)

if __name__ == "__main__" and sys.argv[1:3] == ["run", "trade-intake"]:
    from src.interfaces.cli.trade_intake_ops import _run_trade_intake_cli

    trade_exit = _run_trade_intake_cli(sys.argv[1:])
    if trade_exit is not None:
        raise SystemExit(trade_exit)

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response

from src.application.runtime_paths import repo_base
from src.interfaces.cli.command_environment import command_environment


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _print(payload: dict[str, Any]) -> int:
    sys.stdout.write(_dumps(payload))
    return 0 if payload.get("ok", True) else 2


def _print_error(err: AgentToolError, args: argparse.Namespace | None = None) -> int:
    payload = build_response(tool_name="om", ok=False, error=build_error_payload(err))
    if args is not None and args.command == "position-advice" and args.format == "text":
        from src.interfaces.cli.position_advice import render_covered_call_roll, render_position_advice, render_short_put_roll

        render = {"roll-down": render_short_put_roll, "roll-up": render_covered_call_roll}.get(args.position_advice_command, render_position_advice)
        sys.stdout.write(render(payload))
        return 2
    return _print(payload)


def _dispatch_with_environment(
    argv: list[str], dispatch: Callable[[], int], *,
    discover_local: bool, args: argparse.Namespace | None = None,
) -> int:
    try:
        with command_environment(argv, repo_root=repo_base(), discover_local=discover_local):
            return dispatch()
    except AgentToolError as err:
        return _print_error(err, args)
    except ValueError as exc:
        return _print_error(AgentToolError(code="CONFIG_ERROR", message=str(exc)), args)


# Account workers invoke this command in a fresh interpreter for each account.
if __name__ == "__main__" and sys.argv[1:2] == ["scan-pipeline"]:
    raise SystemExit(_dispatch_with_environment(
        sys.argv[1:], lambda: int(_lazy_cli_symbol("run_scan_pipeline")(sys.argv[2:])), discover_local=True,
    ))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    if argv is not None:
        argv = list(argv)
        if argv and argv[0] in {"assistant", "agent"}:
            argv[0] = "bot"
        if argv[:2] == ["config", "build-assistant"]:
            argv[1] = "build-bot"
        argv = ["--bot-config" if arg == "--assistant-config" else arg for arg in argv]
    parser = argparse.ArgumentParser(prog="om", description="options-monitor CLI; use `om help` for tasks, `om tools spec` for structured tools; agent/assistant alias bot")
    sub = parser.add_subparsers(dest="command", required=True)
    raw_argv = sys.argv[1:] if argv is None else argv
    selected = raw_argv[0] if raw_argv else None
    full_help = bool(selected and selected.startswith("-"))

    def add_group(builder: str, *commands: str) -> None:
        if full_help or selected in commands:
            _lazy_cli_symbol(builder)(sub)
        else:
            for command in commands:
                sub.add_parser(command)

    add_group("add_diagnostic_commands", 'healthcheck', 'doctor', 'support')
    tools_parser = sub.add_parser("tools", help="结构化 Tool Gateway（om-agent 兼容入口）")
    if full_help or selected == "tools":
        from src.interfaces.agent.cli import add_gateway_commands

        add_gateway_commands(tools_parser, command_dest="tools_command")

    add_group("add_bot_commands", 'bot')

    add_group("add_inbound_commands", 'inbound')
    add_group("add_runtime_observability_commands", 'status', 'runs', 'logs')

    add_group("add_research_commands", 'research')

    add_group("add_operator_commands", 'scan', 'close-advice', 'position-advice', 'notify')

    add_group("add_channel_commands", 'channel')
    add_group("add_holdings_commands", 'holdings')

    add_group("add_account_commands", 'accounts')

    add_group("add_config_commands", 'config')

    add_group("add_settings_commands", 'settings')

    add_group("add_secret_commands", 'secrets')

    sub.add_parser("version", help="check latest released version from git tags")

    add_group("add_scheduler_commands", 'scheduler', 'sell-put-cash')

    add_group("add_service_update_commands", 'service', 'update')

    add_group("add_setup_commands", 'multiplier-cache', 'setup')

    add_group("add_option_performance_commands", 'option-performance')

    add_group("add_portfolio_commands", 'portfolio')
    add_group("add_plugin_commands", 'plugins')
    add_group("add_group_query_bot_commands", 'group-query-bot')

    add_group("add_daily_brief_commands", 'daily-brief')
    add_group("add_report_commands", 'report')
    add_group("add_analysis_commands", 'analysis')
    add_group("add_decision_history_commands", 'decision-history')
    add_group("add_quality_commands", 'quality')

    sub.add_parser("symbols", help="manage monitored symbols in config.yaml")
    sub.add_parser("option-positions", help="option position operations")
    sub.add_parser("wheel", help="Wheel lifecycle operations")
    sub.add_parser("trade-events", help="review, repair, replay, and void trade events")

    add_group("add_run_commands", 'run')

    return parser.parse_args(argv)


def _main(argv: list[str] | None = None, *, parsed_args: argparse.Namespace | None = None) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    if not actual_argv:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return _lazy_cli_symbol("interactive_home")(lambda command: main(command, discover_local=True))
        sys.stdout.write(_lazy_cli_symbol("command_guide")())
        return 0
    if actual_argv in (["help"], ["--help"], ["-h"]):
        sys.stdout.write(_lazy_cli_symbol("command_guide")())
        return 0
    if actual_argv == ["help", "all"]:
        try:
            parse_args(["--help"])
        except SystemExit as exc:
            return int(exc.code)
    if actual_argv and actual_argv[0] == "agent":
        actual_argv[0] = "bot"
    if actual_argv and actual_argv[0] == "scan-pipeline":
        return int(_lazy_cli_symbol("run_scan_pipeline")(actual_argv[1:]))
    if actual_argv and actual_argv[0] == "option-positions":
        from src.interfaces.cli.option_positions import main as run_option_positions_cli

        return int(run_option_positions_cli(actual_argv[1:]))
    if actual_argv and actual_argv[0] == "wheel":
        from src.interfaces.cli.wheel import main as run_wheel_cli

        return int(run_wheel_cli(actual_argv[1:]))
    if actual_argv and actual_argv[0] == "trade-events":
        from src.interfaces.cli.trade_events import main as run_trade_events_cli

        return int(run_trade_events_cli(actual_argv[1:]))
    if actual_argv and actual_argv[0] == "symbols":
        from src.interfaces.cli.symbols import main as run_symbols_cli

        return int(run_symbols_cli(actual_argv[1:]))
    if actual_argv and actual_argv[0] == "assistant":
        actual_argv[0] = "bot"
    args = parsed_args if parsed_args is not None else parse_args(actual_argv)
    try:
        if args.command == "plugins":
            return _lazy_cli_symbol("handle_plugin_command")(args)
        if args.command == "group-query-bot":
            return _lazy_cli_symbol("handle_group_query_bot_command")(args)
        if args.command in {"healthcheck", "doctor", "support", "status", "runs", "logs"}:
            return _lazy_cli_symbol("handle_observability_command")(
                args,
                repo_base_fn=repo_base,
                run_healthcheck_fn=_lazy_cli_symbol("run_healthcheck"),
                support_bundle_response_fn=_lazy_cli_symbol("support_bundle_response"),
                execute_tool_fn=_lazy_cli_symbol("execute_tool"),
                runtime_status_payload_from_args_fn=_lazy_cli_symbol("runtime_status_payload_from_args"),
                format_runtime_status_summary_fn=_lazy_cli_symbol("format_runtime_status_summary"),
                format_runtime_status_journal_summary_fn=_lazy_cli_symbol("format_runtime_status_journal_summary"),
                collect_runtime_runs_fn=_lazy_cli_symbol("collect_runtime_runs"),
                format_runtime_runs_fn=_lazy_cli_symbol("format_runtime_runs"),
                collect_runtime_logs_fn=_lazy_cli_symbol("collect_runtime_logs"),
                format_runtime_logs_fn=_lazy_cli_symbol("format_runtime_logs"),
            )

        if args.command == "bot" and getattr(args, "bot_control_command", None):
            return _lazy_cli_symbol("handle_bot_control_command")(
                args,
                repo_base_fn=repo_base,
                check_bot_llm_fn=_lazy_cli_symbol("check_bot_llm"),
                handle_bot_turn_fn=_lazy_cli_symbol("handle_bot_turn"),
            )

        if args.command == "bot":
            result = _lazy_cli_symbol("handle_bot_command")(args)
            return result if isinstance(result, int) else _print(result)

        if args.command == "inbound":
            return _lazy_cli_symbol("handle_inbound_command")(
                args,
                handle_feishu_payload_fn=_lazy_cli_symbol("handle_feishu_payload"),
                build_feishu_ws_settings_fn=_lazy_cli_symbol("build_feishu_ws_settings"),
                check_feishu_ws_settings_fn=_lazy_cli_symbol("check_feishu_ws_settings"),
                serve_feishu_ws_fn=_lazy_cli_symbol("serve_feishu_ws"),
            )

        if args.command == "research":
            return _print(_lazy_cli_symbol("handle_research_command")(
                args,
                repo_base_fn=repo_base,
            ))

        if args.command in {"scan", "close-advice", "position-advice", "notify"}:
            result = _lazy_cli_symbol("handle_operator_command")(
                args,
                run_scan_fn=_lazy_cli_symbol("run_scan"),
                preview_notification_fn=_lazy_cli_symbol("preview_notification"),
            )
            if args.command == "position-advice" and args.format == "text":
                from src.interfaces.cli.position_advice import render_covered_call_roll, render_position_advice, render_short_put_roll

                render = {"roll-down": render_short_put_roll, "roll-up": render_covered_call_roll}.get(args.position_advice_command, render_position_advice)
                sys.stdout.write(render(result))
                return 0
            return _print(result)

        if args.command == "channel":
            result = _lazy_cli_symbol("handle_channel_command")(args, repo_base_fn=repo_base)
            return result if isinstance(result, int) else _print(result)

        if args.command == "holdings":
            return _print(_lazy_cli_symbol("run_feature_configure")(args, repo_base_fn=repo_base))

        if args.command == "accounts":
            return _print(_lazy_cli_symbol("handle_account_command")(
                args,
                add_account_fn=_lazy_cli_symbol("add_account"),
                edit_account_fn=_lazy_cli_symbol("edit_account"),
                remove_account_fn=_lazy_cli_symbol("remove_account"),
            ))

        if args.command == "config":
            return _print(_lazy_cli_symbol("handle_config_command")(
                args,
                repo_base_fn=repo_base,
                validate_runtime_config_fn=_lazy_cli_symbol("_validate_runtime_config"),
                validate_yaml_runtime_config_fn=_lazy_cli_symbol("validate_yaml_runtime_config"),
                build_yaml_runtime_config_file_fn=_lazy_cli_symbol("build_yaml_runtime_config_file"),
                build_yaml_bot_config_file_fn=_lazy_cli_symbol("build_yaml_bot_config_file"),
                explain_yaml_config_key_fn=_lazy_cli_symbol("explain_yaml_config_key"),
                init_yaml_config_fn=_lazy_cli_symbol("init_yaml_config"),
                get_runtime_config_value_fn=_lazy_cli_symbol("get_runtime_config_value"),
                set_yaml_symbol_config_fn=_lazy_cli_symbol("set_yaml_symbol_config"),
            ))

        if args.command == "settings":
            result = _lazy_cli_symbol("handle_settings_command")(
                args,
                repo_base_fn=repo_base,
                inspect_effective_settings_fn=_lazy_cli_symbol("inspect_effective_settings"),
                diagnose_effective_settings_fn=_lazy_cli_symbol("diagnose_effective_settings"),
                explain_effective_setting_fn=_lazy_cli_symbol("explain_effective_setting"),
            )
            if args.settings_command == "doctor" and args.format == "text":
                sys.stdout.write(_lazy_cli_symbol("render_settings_doctor")(result["data"]))
                return 0 if result.get("ok", True) else 2
            return _print(result)

        if args.command == "secrets":
            if args.store_action == "status" and args.format == "text":
                sys.stdout.write(_lazy_cli_symbol("render_credential_readiness")(_lazy_cli_symbol("read_credential_readiness")(args)))
                return 0
            return _print(_lazy_cli_symbol("run_store_command")(args))

        if args.command == "version":
            sys.stdout.write(_dumps(_lazy_cli_symbol("check_version_update")()))
            return 0

        if args.command == "option-performance":
            return _print(_lazy_cli_symbol("handle_option_performance_command")(args))

        if args.command == "portfolio":
            return _lazy_cli_symbol("handle_portfolio_command")(args)

        if args.command == "decision-history":
            return _lazy_cli_symbol("handle_decision_history_command")(args, repo_base_fn=repo_base)
        if args.command == "daily-brief":
            return _lazy_cli_symbol("handle_daily_brief_command")(args, repo_base_fn=repo_base)
        if args.command == "report":
            return _lazy_cli_symbol("handle_report_command")(args, repo_base_fn=repo_base)
        if args.command == "analysis":
            return _lazy_cli_symbol("handle_analysis_command")(args, repo_base_fn=repo_base)

        if args.command == "quality":
            result = _lazy_cli_symbol("handle_quality_command")(args)
            return int(result) if isinstance(result, int) else _print(result)

        if args.command in {"scheduler", "sell-put-cash"}:
            return _lazy_cli_symbol("handle_scheduler_command")(
                args,
                repo_base_fn=repo_base,
                run_scheduler_fn=_lazy_cli_symbol("run_scheduler"),
                query_sell_put_cash_fn=_lazy_cli_symbol("query_sell_put_cash"),
            )

        if args.command in {"service", "update"}:
            return _print(_lazy_cli_symbol("handle_service_update_command")(
                args,
                repo_base_fn=_lazy_cli_symbol("service_repo_base"),
                load_service_profile_fn=_lazy_cli_symbol("load_service_profile"),
                render_service_bundle_fn=_lazy_cli_symbol("render_service_bundle"),
                service_preflight_fn=_lazy_cli_symbol("service_preflight"),
                service_status_from_profile_fn=_lazy_cli_symbol("service_status_from_profile"),
                write_service_bundle_fn=_lazy_cli_symbol("write_service_bundle"),
                service_drift_fn=_lazy_cli_symbol("service_drift"),
                capture_preserved_timer_activation_states_fn=_lazy_cli_symbol("capture_preserved_timer_activation_states"),
                service_cleanup_fn=_lazy_cli_symbol("service_cleanup"),
                service_upgrade_check_fn=_lazy_cli_symbol("service_upgrade_check"),
                service_upgrade_verify_fn=_lazy_cli_symbol("service_upgrade_verify"),
                service_upgrade_fn=_lazy_cli_symbol("service_upgrade"),
                service_rollback_fn=_lazy_cli_symbol("service_rollback"),
            ))

        if args.command in {"setup", "multiplier-cache"}:
            if args.command == "setup" and args.setup_command == "init":
                if sys.stdin.isatty() and not (args.dry_run or args.apply):
                    from src.interfaces.cli.journeys import first_install
                    return first_install(args, lambda command: main(command, discover_local=True),
                                         base_init=_lazy_cli_symbol("run_setup_init"), repo_base_fn=repo_base)
                output, _applied = _lazy_cli_symbol("run_setup_init")(args, repo_base_fn=repo_base)
                sys.stdout.write(output)
                return 0
            result = _lazy_cli_symbol("handle_setup_command")(
                args,
                repo_base_fn=repo_base,
                run_setup_check_fn=_lazy_cli_symbol("run_setup_check"),
            )
            if args.command == "setup" and args.format == "text":
                sys.stdout.write(_lazy_cli_symbol("render_setup_check")(result["data"]))
                return 0 if result.get("ok", True) else 2
            return _print(result)

        if args.command == "run":
            from src.interfaces.cli.run_ops import handle_run_command

            handle_run_command = globals().get("handle_run_command", handle_run_command)
            return handle_run_command(
                args, run_tick_fn=_lazy_cli_symbol("run_tick"), run_tick_cron_fn=_lazy_cli_symbol("run_tick_cron"),
            )
    except AgentToolError as err:
        return _print_error(err, args)

    raise SystemExit(f"unsupported command: {args.command}")


def main(argv: list[str] | None = None, *, discover_local: bool = False) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    if actual_argv[:1] == ["tools"]:
        from src.interfaces.agent.cli import main as gateway_main

        # The gateway owns its existing env policy, independent of operator discovery.
        return gateway_main(actual_argv[1:], discover_local=argv is None or discover_local, prog="om tools")
    if actual_argv[:1] == ["group-query-bot"]:
        # This plugin uses only its explicit config; never discover OM account/env files.
        return _main(actual_argv)
    # Validate the advice output contract before runtime discovery can fail.
    args = parse_args(actual_argv) if actual_argv[:1] == ["position-advice"] else None
    return _dispatch_with_environment(
        actual_argv, lambda: _main(argv, parsed_args=args),
        discover_local=argv is None or discover_local, args=args,
    )


if __name__ == "__main__":
    raise SystemExit(main())
