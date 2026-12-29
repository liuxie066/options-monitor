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
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.strategy_query import get_portfolio_spec

    build_group_subparser(subparsers, get_portfolio_spec())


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
