from __future__ import annotations

import argparse
import json
import sys

from domain.domain.portfolio_assignment_scenario import ASSIGNMENT_SCENARIOS
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.portfolio_assignment_scenario import (
    AssignmentScenarioInputError,
    query_portfolio_assignment_scenario,
    render_assignment_scenario_text,
)
from src.application.portfolio_greeks_stress import (
    PortfolioGreeksStressInputError,
    SOURCE_MODES as GREEKS_STRESS_SOURCE_MODES,
    query_portfolio_greeks_stress,
    render_portfolio_greeks_stress_text,
)
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_portfolio_commands(subparsers) -> None:
    parser = subparsers.add_parser(
        "portfolio",
        help="read-only cross-product portfolio analysis",
    )
    commands = parser.add_subparsers(dest="portfolio_command", required=True)
    ctx = commands.add_parser(
        "context",
        help="load account portfolio context (cash, holdings, collateral) with local cache update",
    )
    ctx.add_argument("--account", required=True)
    ctx.add_argument("--config-key", choices=("us", "hk"), default=None)
    ctx.add_argument("--config-path", "--config", dest="config_path", default=None)
    ctx.add_argument("--data-config", default=None)
    ctx.add_argument("--broker", default=None)
    ctx.add_argument("--timeout-sec", type=int, default=None)
    ctx.add_argument("--format", choices=("text", "json"), default="json")
    scenario = commands.add_parser(
        "assignment-scenario",
        help="project selected open short options as assigned",
    )
    scenario.add_argument(
        "--accounts",
        nargs="+",
        required=True,
        help="OM account labels, for example: --accounts lx sy",
    )
    scenario.add_argument(
        "--scenario", choices=ASSIGNMENT_SCENARIOS, default="all_short",
        help="assignment assumption (default: all_short)",
    )
    scenario.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: text)",
    )
    risk_grid = commands.add_parser(
        "risk-grid",
        help="read-only account-level portfolio Greeks (1σ) and 2D stress grid",
    )
    risk_grid.add_argument("--account", required=True, help="OM account label (e.g. lx)")
    risk_grid.add_argument("--config-key", choices=("us", "hk"), default="us", help="market config key")
    risk_grid.add_argument(
        "--source-mode",
        choices=GREEKS_STRESS_SOURCE_MODES,
        default="live_read",
        help="evidence source mode: live_read or frozen_run",
    )
    risk_grid.add_argument("--run-id", default=None, help="sealed run_id for frozen_run mode")
    risk_grid.add_argument(
        "--allow-closed-market-reference",
        action="store_true",
        help="mark live_read query as closed_market_reference",
    )
    risk_grid.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: text)",
    )


def handle_portfolio_command(args: argparse.Namespace) -> int:
    if args.portfolio_command == "context":
        from src.application.agent_tools.materialization import (
            _get_portfolio_context_tool,
            _validate_explicit_account,
        )

        payload: dict[str, object] = {"account": args.account}
        for key in ("config_key", "config_path", "data_config", "broker", "timeout_sec"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        _validate_explicit_account(payload)
        data, warnings, meta = _get_portfolio_context_tool(payload)
        envelope = build_response(
            tool_name="portfolio.context",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or is_json_mode():
            return emit_json(envelope)
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return 0
    if args.portfolio_command == "assignment-scenario":
        try:
            result = query_portfolio_assignment_scenario(args.accounts, scenario=args.scenario)
        except AssignmentScenarioInputError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        if args.format == "json" or is_json_mode():
            return emit_json(result)
        sys.stdout.write(render_assignment_scenario_text(result))
        return 0
    if args.portfolio_command == "risk-grid":
        try:
            result = query_portfolio_greeks_stress(
                account=args.account,
                config_key=args.config_key,
                source_mode=args.source_mode,
                run_id=args.run_id,
                allow_closed_market_reference=bool(args.allow_closed_market_reference),
            )
        except PortfolioGreeksStressInputError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        if args.format == "json" or is_json_mode():
            return emit_json(result)
        sys.stdout.write(render_portfolio_greeks_stress_text(result))
        return 0
    raise AgentToolError(
        code="INPUT_ERROR",
        message=f"unsupported portfolio command: {args.portfolio_command}",
    )


__all__ = ["add_portfolio_commands", "handle_portfolio_command"]
