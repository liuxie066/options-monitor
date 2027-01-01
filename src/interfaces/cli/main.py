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
    "src.interfaces.cli.candidate_ops": ('add_candidate_commands', 'handle_candidate_command',),
    "src.interfaces.cli.channel_ops": ('add_channel_commands', 'handle_channel_command',),
    "src.interfaces.cli.command_environment": ('command_environment',),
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
    "src.interfaces.cli.incident_ops": (
        "add_incident_commands",
        "handle_incident_command",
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
    "src.interfaces.cli.receipt_ops": ('add_receipt_commands', 'handle_receipt_command',),
    "src.interfaces.cli.report_ops": ('add_report_commands', 'handle_report_command',),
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
    "src.interfaces.cli.version_ops": ("handle_version_command", "handle_version_update_command"),
    "src.interfaces.cli.withdrawal_ops": ('add_withdrawal_commands', 'handle_withdrawal_command',),
}
_CLI_SYMBOL_OWNERS = {name: module for module, names in _CLI_SYMBOL_MODULES.items() for name in names}
_CLI_SYMBOL_ALIASES = {'run_scan_pipeline': 'main'}

# Lightweight hidden-command spec loaders so `parse_args()` never imports business executors.
_HIDDEN_SPEC_LOADERS: dict[str, str] = {
    "support": "src.interfaces.cli.specs.observability:get_support_spec",
    "inbound": "src.interfaces.cli.specs.ops_hidden:get_inbound_spec",
    "research": "src.interfaces.cli.specs.ops_hidden:get_research_spec",
    "settings": "src.interfaces.cli.specs.ops_hidden:get_settings_spec",
    "secrets": "src.interfaces.cli.specs.ops_hidden:get_secrets_spec",
    "service": "src.interfaces.cli.specs.ops_hidden:get_service_spec",
    "update": "src.interfaces.cli.specs.ops_hidden:get_update_spec",
    "multiplier-cache": "src.interfaces.cli.specs.ops_hidden:get_multiplier_cache_spec",
    "setup": "src.interfaces.cli.specs.ops_hidden:get_setup_spec",
    "plugins": "src.interfaces.cli.specs.ops_hidden:get_plugins_spec",
    "report": "src.interfaces.cli.specs.ops_hidden:get_report_spec",
    "analysis": "src.interfaces.cli.specs.ops_hidden:get_analysis_spec",
}

_DIRECT_DELEGATE_COMMANDS: tuple[tuple[str, str], ...] = (
    ("symbols", "manage monitored symbols in config.yaml"),
    ("option-positions", "option position operations"),
    ("wheel", "Wheel lifecycle operations"),
    ("trade-events", "review, repair, replay, and void trade events"),
)

_PARSE_ORDER_COMMANDS: tuple[str, ...] = (
    "healthcheck",
    "doctor",
    "support",
    "bot",
    "inbound",
    "status",
    "runs",
    "logs",
    "incidents",
    "research",
    "scan",
    "close-advice",
    "position-advice",
    "notify",
    "channel",
    "holdings",
    "accounts",
    "config",
    "settings",
    "secrets",
    "version",
    "scheduler",
    "sell-put-cash",
    "candidates",
    "receipts",
    "withdrawals",
    "service",
    "update",
    "multiplier-cache",
    "setup",
    "option-performance",
    "portfolio",
    "plugins",
    "daily-brief",
    "report",
    "analysis",
    "decision-history",
    "quality",
)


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


if __name__ == "__main__" and sys.argv[1:3] == ["run", "trade-intake"]:
    from src.interfaces.cli.trade_intake_ops import _run_trade_intake_cli

    trade_exit = _run_trade_intake_cli(sys.argv[1:])
    if trade_exit is not None:
        raise SystemExit(trade_exit)

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response

from src.application.runtime_paths import repo_base
from src.interfaces.cli.cli_runtime import (
    apply_json_mode_to_namespace,
    attach_global_flags_to_parser,
    capture_argparse_stderr,
    cli_invocation_scope,
    emit_error_json,
    emit_json,
    handle_local_version,
    is_json_mode,
    json_already_emitted,
    json_output_scope,
    parse_cli_invocation,
    strip_leading_global_flags,
    validate_output_format_flags,
)


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _print(payload: dict[str, Any]) -> int:
    return emit_json(payload)


def _print_error(err: AgentToolError, args: argparse.Namespace | None = None) -> int:
    payload = build_response(tool_name="om", ok=False, error=build_error_payload(err))
    if (
        not is_json_mode()
        and args is not None
        and args.command == "position-advice"
        and getattr(args, "position_advice_command", None) in {"evaluate", "roll-down", "roll-up"}
        and args.format == "text"
    ):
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
        with _lazy_cli_symbol("command_environment")(argv, repo_root=repo_base(), discover_local=discover_local):
            return dispatch()
    except AgentToolError as err:
        return _print_error(err, args)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        if isinstance(exc, ValueError) or is_json_mode():
            return _print_error(AgentToolError(code="CONFIG_ERROR", message=str(exc)), args)
        raise
    except SystemExit as exc:
        if not is_json_mode():
            raise
        if exc.code in (None, 0):
            return 0
        if json_already_emitted():
            return int(exc.code) if isinstance(exc.code, int) else 2
        message = str(exc.code).strip() if isinstance(exc.code, str) and str(exc.code).strip() else f"command exited with code {exc.code}"
        code = "CONFIRMATION_REQUIRED" if "requires" in message.lower() else "CONFIG_ERROR"
        exit_code = int(exc.code) if isinstance(exc.code, int) and exc.code > 0 else 2
        return emit_error_json(AgentToolError(code=code, message=message), tool_name="om", exit_code=exit_code)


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
        argv = ["--bot-config" if arg == "--assistant-config" else arg for arg in argv]
    parser = argparse.ArgumentParser(prog="om", description="options-monitor CLI; use `om help` for tasks, `om --schema` for structured discovery; agent/assistant alias bot")
    sub = parser.add_subparsers(dest="command", required=True)
    raw_argv = sys.argv[1:] if argv is None else argv
    effective_argv = strip_leading_global_flags(list(raw_argv))
    selected = effective_argv[0] if effective_argv else None
    full_help = bool(selected and selected.startswith("-"))

    def _load_parser_spec(command: str):
        hidden_loader = _HIDDEN_SPEC_LOADERS.get(command)
        if hidden_loader is not None:
            module_name, attr_name = hidden_loader.split(":", 1)
            return getattr(import_module(module_name), attr_name)()
        from src.interfaces.cli.registry import load_command_spec

        spec = load_command_spec(command)
        assert spec is not None, f"missing command spec for {command!r}"
        return spec

    def add_spec_command(command: str, *, subcommand_mode: bool = False) -> None:
        if full_help or selected == command:
            from src.interfaces.cli.command_spec import build_group_subparser

            build_group_subparser(sub, _load_parser_spec(command), subcommand_mode=subcommand_mode)
        else:
            sub.add_parser(command)

    for command in _PARSE_ORDER_COMMANDS:
        subcommand_mode = False
        if command == "version":
            subcommand_mode = effective_argv[:2] == ["version", "update"]
        elif command == "scheduler":
            subcommand_mode = effective_argv[:2] in (["scheduler", "status"], ["scheduler", "tasks"])
        add_spec_command(command, subcommand_mode=subcommand_mode)

    for command, help_text in _DIRECT_DELEGATE_COMMANDS:
        sub.add_parser(command, help=help_text)

    add_spec_command("run")

    attach_global_flags_to_parser(parser)
    parsed = parser.parse_args(argv)
    return apply_json_mode_to_namespace(parsed)


def _parse_args_handling_json_errors(argv: list[str]) -> argparse.Namespace:
    if not is_json_mode():
        return parse_args(argv)
    with capture_argparse_stderr() as err_buf:
        try:
            return parse_args(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            if code == 0:
                raise
            message = err_buf.getvalue().strip() or "invalid command arguments"
            raise AgentToolError(code="INPUT_ERROR", message=message) from exc


def _main(argv: list[str] | None = None, *, parsed_args: argparse.Namespace | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    actual_argv = strip_leading_global_flags(raw_argv)
    if not actual_argv:
        if is_json_mode():
            return emit_error_json(
                AgentToolError(
                    code="INPUT_ERROR",
                    message="no command specified",
                    hint="Run `om --schema` to discover available commands.",
                ),
                tool_name="om",
                exit_code=2,
            )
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
    args = parsed_args if parsed_args is not None else _parse_args_handling_json_errors(actual_argv)
    try:
        if args.command == "plugins":
            return _lazy_cli_symbol("handle_plugin_command")(args)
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
            if (
                not is_json_mode()
                and args.command == "position-advice"
                and getattr(args, "position_advice_command", None) in {"evaluate", "roll-down", "roll-up"}
                and args.format == "text"
            ):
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
            return _lazy_cli_symbol("handle_version_command")(
                args,
                check_version_update_fn=_lazy_cli_symbol("check_version_update"),
                repo_base_fn=repo_base,
            )

        if args.command == "candidates":
            return _lazy_cli_symbol("handle_candidate_command")(args)

        if args.command == "receipts":
            return _lazy_cli_symbol("handle_receipt_command")(args)

        if args.command == "incidents":
            return _lazy_cli_symbol("handle_incident_command")(args, repo_base_fn=repo_base)

        if args.command == "withdrawals":
            return _lazy_cli_symbol("handle_withdrawal_command")(args)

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
                output, applied = _lazy_cli_symbol("run_setup_init")(args, repo_base_fn=repo_base)
                if is_json_mode():
                    return _print(build_response(
                        tool_name="setup.init",
                        ok=True,
                        data={"dry_run": not bool(applied), "write_applied": bool(applied), "text": output},
                    ))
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


def _handle_version_update_command(args: argparse.Namespace) -> int:
    return _lazy_cli_symbol("handle_version_update_command")(args, repo_base_fn=repo_base)


def _handle_retired_tools_command(ctx: Any) -> int:
    err = AgentToolError(
        code="COMMAND_RETIRED",
        message="`om tools` and `om-agent` have been retired.",
        details={"retired_command": "tools", "replacement": "om --schema"},
        hint="Use native `./om --schema`, `./om <resource> <action> --json`, and root `SKILL.md` instead.",
    )
    if ctx.json_mode or str(ctx.explicit_format or "").strip().lower() == "json":
        return emit_error_json(err, tool_name="om", exit_code=2)
    sys.stderr.write(
        "om: `om tools` and `om-agent` have been retired. "
        "Use `./om --schema`, `./om <resource> <action> --json`, and `SKILL.md` instead.\n"
    )
    sys.stderr.flush()
    return 2


def _guard_legacy_upgrade_controller_pre_switch(ctx: Any, target_root: Any) -> int | None:
    """Refuse pre-switch CLI probes (--version/--schema) driven by an older OM controller holding upgrade.lock.guard (R1-03)."""
    from src.application.file_locks import find_legacy_upgrade_lock_for_target

    legacy_rt = find_legacy_upgrade_lock_for_target(target_root)
    if legacy_rt is None:
        return None
    err = AgentToolError(
        code="RESOURCE_BUSY",
        message=(
            "cross_boundary_upgrade_controller_required: older OM controller holds upgrade.lock.guard "
            "without Plan B transition lock token; aborting before symlink switch"
        ),
        details={"runtime_root": str(legacy_rt), "target_dir": str(target_root)},
        hint="Run `./om update apply` from the new release directory (cd <new-release> && ./om update apply --repo-root <abs-current> --runtime-root <abs-runtime> --confirm).",
    )
    if ctx.json_mode or str(ctx.explicit_format or "").strip().lower() == "json":
        sys.stderr.write(f"om: {err.message}. {err.hint}\n")
        sys.stderr.flush()
        return emit_error_json(err, tool_name="om", exit_code=2)
    sys.stderr.write(f"om: {err.message}. {err.hint}\n")
    sys.stderr.flush()
    return 2


def main(argv: list[str] | None = None, *, discover_local: bool = False) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    ctx = parse_cli_invocation(actual_argv)
    try:
        validate_output_format_flags(ctx)
    except AgentToolError as err:
        return emit_error_json(err, tool_name="om", exit_code=2)
    if ctx.version_flag:
        blocked = _guard_legacy_upgrade_controller_pre_switch(ctx, repo_base())
        if blocked is not None:
            return blocked
        return handle_local_version(as_json=ctx.json_mode, repo_root=repo_base())
    if ctx.schema_mode:
        blocked = _guard_legacy_upgrade_controller_pre_switch(ctx, repo_base())
        if blocked is not None:
            return blocked
        from src.interfaces.cli.registry import handle_schema_request

        return handle_schema_request(actual_argv, repo_root=repo_base())
    stripped_argv = strip_leading_global_flags(actual_argv)
    if stripped_argv[:1] == ["tools"]:
        return _handle_retired_tools_command(ctx)
    with cli_invocation_scope(ctx):
        with json_output_scope(enabled=ctx.json_mode):
            # Validate the advice output contract before runtime discovery can fail.
            args = None
            if stripped_argv[:1] == ["position-advice"]:
                try:
                    args = _parse_args_handling_json_errors(stripped_argv)
                except AgentToolError as err:
                    return _print_error(err)
            before_dd = actual_argv[: actual_argv.index("--")] if "--" in actual_argv else actual_argv
            has_profile_path = any(
                arg == "--profile-path" or arg.startswith("--profile-path=")
                for arg in before_dd
            )
            incidents_with_profile = (
                stripped_argv[:1] == ["incidents"]
                and has_profile_path
                and ctx.explicit_runtime_root is None
            )
            env_argv = (
                ["--no-local-env-file", *actual_argv]
                if incidents_with_profile and not ctx.no_local_env_file
                else actual_argv
            )
            effective_discover_local = False if incidents_with_profile else (argv is None or discover_local)
            return _dispatch_with_environment(
                env_argv, lambda: _main(actual_argv, parsed_args=args),
                discover_local=effective_discover_local, args=args,
            )


if __name__ == "__main__":
    raise SystemExit(main())
