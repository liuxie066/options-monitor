"""Human CLI for the authoritative YAML monitored-symbol list."""

from __future__ import annotations

import argparse
import json
from typing import Any

from src.application.agent_tool_config import repo_base
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.config_primitives import normalize_config_market
from src.application.config_yaml import load_yaml_config_file, resolve_yaml_config_path, resolve_yaml_runtime_config
from src.application.config_yaml_symbols import mutate_yaml_symbol_config, symbol_strategy_override
from src.application.symbol_calibration import calibrate_symbol
from src.interfaces.cli.cli_runtime import (
    apply_json_mode_to_namespace,
    attach_global_flags_to_parser,
    capture_argparse_stderr,
    emit_error_json,
    emit_json,
    ensure_write_contract_fields,
    is_json_mode,
    resolve_effective_rebuild_runtime_root,
)


def parse_value(raw: str) -> Any:
    text = raw.strip()
    if text.startswith(("[", "{")):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=f"invalid JSON value for --set: {text}") from exc
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    if text.lower() in {"null", "none"}:
        return None
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return text


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="om symbols", description="Manage monitored symbols in config.yaml")
    scope = argparse.ArgumentParser(add_help=False)
    scope.add_argument("--market", choices=("us", "hk"),
                       help="optional for recognizable symbols or a single configured market")
    scope.add_argument("--config-yaml", "--config", dest="config_yaml", default=None,
                       help="authoritative config.yaml; defaults to the active runtime root")
    scope.add_argument("--format", choices=("text", "json"), default="text")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", parents=[scope], help="list this market's monitored symbols")

    resolve_cmd = commands.add_parser("resolve", help="resolve symbol alias or code to canonical identity")
    resolve_cmd.add_argument("symbol")
    resolve_cmd.add_argument("--config-key", choices=("us", "hk"), default=None)
    resolve_cmd.add_argument("--config-path", "--config", dest="config_path", default=None)
    resolve_cmd.add_argument("--config-yaml", default=None)
    resolve_cmd.add_argument("--format", choices=("text", "json"), default="json")

    show_cmd = commands.add_parser("show", help="read effective strategy configuration for one monitored symbol")
    show_cmd.add_argument("symbol")
    show_cmd.add_argument("--config-key", "--market", dest="config_key", choices=("us", "hk"), default=None)
    show_cmd.add_argument("--config-path", "--config", dest="config_path", default=None)
    show_cmd.add_argument("--config-yaml", default=None)
    show_cmd.add_argument("--strategy", default=None)
    show_cmd.add_argument("--field", default=None)
    show_cmd.add_argument("--format", choices=("text", "json"), default="json")

    for name in ("add", "rm", "edit"):
        command = commands.add_parser(name, parents=[scope], help=f"preview or apply a YAML symbol {name}")
        command.add_argument("symbol")
        if name == "add":
            command.add_argument("--strategy", choices=("csp", "cc", "both"),
                                 help="required: enable CSP, CC, or both")
            command.add_argument("--csp-min-strike", type=float, help="optional CSP lower strike bound")
            command.add_argument("--csp-max-strike", type=float, help="required when CSP is enabled")
            command.add_argument("--cc-min-strike", type=float, help="required when CC is enabled")
            command.add_argument("--cc-max-strike", type=float, help="optional CC upper strike bound")
        if name in {"add", "edit"}:
            command.add_argument("--limit-expirations", type=int, default=None)
            command.add_argument("--use", action="append", default=None, help="template profile name; repeatable")
            command.add_argument("--accounts", nargs="+", default=None)
            command.add_argument("--broker", default=None)
            command.add_argument("--sell-put-min-dte", type=int, default=None)
            command.add_argument("--sell-put-max-dte", type=int, default=None)
            command.add_argument("--sell-call-min-dte", type=int, default=None)
            command.add_argument("--sell-call-max-dte", type=int, default=None)
        if name == "edit":
            command.add_argument("--upsert", action="store_true")
            command.add_argument("--ensure-use", action="append", default=None, metavar="TEMPLATE",
                                 help="ensure template name is present in use list; repeatable")
        command.add_argument("--expected-source-sha256", default=None, help="source revision from the preview")
        command.add_argument("--rebuild-runtime-root", default=None,
                             help="generated snapshot directory; defaults to the YAML directory")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="preview only (the default)")
        mode.add_argument("--apply", action="store_true", help="publish YAML and generated snapshots")
        if name == "edit":
            command.add_argument("--set", action="append", default=[], metavar="PATH=VALUE",
                                 help="set one YAML strategy override; repeat as needed")
    return parser


def _edit_values(values: list[str]) -> dict[str, Any]:
    if not values:
        raise AgentToolError(code="INPUT_ERROR", message="edit requires at least one --set PATH=VALUE")
    result: dict[str, Any] = {}
    for item in values:
        if "=" not in item or not item.split("=", 1)[0].strip():
            raise AgentToolError(code="INPUT_ERROR", message=f"invalid --set: {item}; expected PATH=VALUE")
        path, value = item.split("=", 1)
        result[path.strip()] = parse_value(value)
    return result


def _add_values(args: argparse.Namespace) -> dict[str, Any]:
    override = symbol_strategy_override(
        strategy=args.strategy,
        csp_min_strike=args.csp_min_strike,
        csp_max_strike=args.csp_max_strike,
        cc_min_strike=args.cc_min_strike,
        cc_max_strike=args.cc_max_strike,
    )
    return {f"{side}.{key}": value for side, fields in override.items() for key, value in fields.items()}


def _advanced_strategy_sets(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if getattr(args, "sell_put_min_dte", None) is not None:
        out["sell_put.min_dte"] = int(args.sell_put_min_dte)
    if getattr(args, "sell_put_max_dte", None) is not None:
        out["sell_put.max_dte"] = int(args.sell_put_max_dte)
    if getattr(args, "sell_call_min_dte", None) is not None:
        out["sell_call.min_dte"] = int(args.sell_call_min_dte)
    if getattr(args, "sell_call_max_dte", None) is not None:
        out["sell_call.max_dte"] = int(args.sell_call_max_dte)
    return out


def _handle_resolve(args: argparse.Namespace, *, json_flag: bool) -> int:
    from src.application.agent_tools.config import _symbol_resolve_tool

    yaml_path = getattr(args, "config_yaml", None)
    cfg_path = getattr(args, "config_path", None)
    if not yaml_path and cfg_path and str(cfg_path).lower().endswith((".yaml", ".yml")):
        yaml_path = cfg_path
        cfg_path = None
    if yaml_path:
        source = resolve_yaml_config_path(yaml_path, repo_root=repo_base())
        doc = load_yaml_config_file(source)
        calibration = calibrate_symbol(args.symbol, config=doc)
        data = {
            "schema_version": "symbol_resolve.v1",
            "symbol": args.symbol,
            "resolved": calibration.status == "ok" and bool(calibration.canonical_symbol),
            **calibration.public_payload(),
            "config_yaml_path": str(source),
        }
        warnings = [] if data["resolved"] else ["symbol_unresolved"]
        meta = {"config_yaml_path": str(source)}
    else:
        payload: dict[str, Any] = {"symbol": args.symbol}
        if args.config_key:
            payload["config_key"] = args.config_key
        if cfg_path:
            payload["config_path"] = cfg_path
        data, warnings, meta = _symbol_resolve_tool(payload)
    envelope = build_response(tool_name="symbols.resolve", ok=True, data=data, warnings=warnings, meta=meta)
    if args.format == "json" or json_flag:
        return emit_json(envelope)
    print(f"{data.get('symbol')} -> {data.get('canonical_symbol') or '-'} ({data.get('market') or '-'}) [{data.get('status')}]")
    return 0


def _handle_show(args: argparse.Namespace, *, json_flag: bool) -> int:
    from src.application.agent_tools.config import (
        _normalize_strategy_and_field,
        _public_symbol_config,
        _read_nested_field,
        _symbol_config_read_tool,
        _symbol_strategy_configs,
    )
    from src.application.agent_tools.symbols_impl import find_symbol_entry
    from src.application.config_sections import resolve_watchlist_config

    yaml_path = getattr(args, "config_yaml", None)
    cfg_path = getattr(args, "config_path", None)
    if not yaml_path and cfg_path and str(cfg_path).lower().endswith((".yaml", ".yml")):
        yaml_path = cfg_path
        cfg_path = None
    if yaml_path:
        source = resolve_yaml_config_path(yaml_path, repo_root=repo_base())
        doc = load_yaml_config_file(source)
        calibration = calibrate_symbol(args.symbol, config=doc)
        if calibration.status != "ok" or not calibration.canonical_symbol:
            raise AgentToolError(code="NEEDS_CLARIFICATION", message=calibration.message)
        market = normalize_config_market(args.config_key or calibration.market or "us")
        runtime_cfg, _meta = resolve_yaml_runtime_config(repo_root=repo_base(), market=market, config_path=source)
        canonical = str(calibration.canonical_symbol)
        _idx, entry = find_symbol_entry(runtime_cfg, canonical, resolve_watchlist_config=resolve_watchlist_config)
        data: dict[str, Any] = {
            "schema_version": "symbol_config_read.v1",
            "symbol": args.symbol,
            "canonical_symbol": canonical,
            "calibration": calibration.public_payload(),
            "config_yaml_path": str(source),
            "found": entry is not None,
        }
        if entry is None:
            data["missing_reason"] = "symbol_not_configured"
        else:
            strategies = _symbol_strategy_configs(entry)
            strategy, field = _normalize_strategy_and_field(args.strategy, args.field)
            data["symbol_config"] = _public_symbol_config(entry)
            data["strategies"] = strategies
            if strategy:
                strategy_cfg = strategies.get(strategy)
                data["strategy"] = strategy
                data["strategy_config"] = dict(strategy_cfg or {})
                if field and strategy_cfg is not None:
                    exists, value = _read_nested_field(strategy_cfg, field)
                    data["field"] = field
                    data["path"] = f"{strategy}.{field}"
                    if exists:
                        data["value"] = value
                    else:
                        data["found"] = False
                        data["missing_reason"] = "field_not_configured"
        warnings: list[str] = []
        meta = {"config_yaml_path": str(source)}
    else:
        payload: dict[str, Any] = {"symbol": args.symbol}
        for key in ("config_key", "strategy", "field"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if cfg_path:
            payload["config_path"] = cfg_path
        data, warnings, meta = _symbol_config_read_tool(payload)
    envelope = build_response(tool_name="symbols.show", ok=True, data=data, warnings=warnings, meta=meta)
    if args.format == "json" or json_flag:
        return emit_json(envelope)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    attach_global_flags_to_parser(parser)
    raw_argv = list(argv) if argv is not None else None
    json_flag = is_json_mode() or bool(raw_argv and "--json" in raw_argv)
    if json_flag:
        with capture_argparse_stderr() as err_buf:
            try:
                args = parser.parse_args(raw_argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
                if code == 0:
                    return 0
                return emit_error_json(
                    AgentToolError(code="INPUT_ERROR", message=err_buf.getvalue().strip() or "invalid symbols arguments"),
                    tool_name="om.symbols",
                    exit_code=2,
                )
        args.format = "json"
    else:
        args = apply_json_mode_to_namespace(parser.parse_args(raw_argv))
    try:
        if args.command == "resolve":
            return _handle_resolve(args, json_flag=json_flag)
        if args.command == "show":
            return _handle_show(args, json_flag=json_flag)
        add_values = _add_values(args) if args.command == "add" else None
        source = resolve_yaml_config_path(args.config_yaml, repo_root=repo_base())
        if source.suffix.lower() not in {".yaml", ".yml"}:
            raise AgentToolError(code="INPUT_ERROR", message="symbols requires a config.yaml authoring source, not generated JSON")
        document = load_yaml_config_file(source)
        markets = document.get("markets")
        configured = [name for name in ("us", "hk") if isinstance(markets, dict) and name in markets]
        if args.command == "list":
            if not configured:
                raise AgentToolError(code="CONFIG_ERROR", message="config.yaml has no configured markets")
            if not args.market and len(configured) > 1:
                raise AgentToolError(code="INPUT_ERROR", message="list requires --market when multiple markets are configured")
            market = normalize_config_market(args.market or configured[0])
            market_doc = markets.get(market) if isinstance(markets, dict) else None
            if not isinstance(market_doc, dict) or not isinstance(market_doc.get("symbols"), list):
                raise AgentToolError(code="CONFIG_ERROR", message=f"config.yaml missing markets.{market}.symbols")
            runtime, _ = resolve_yaml_runtime_config(repo_root=repo_base(), market=market, config_path=source)
            payload = {
                "market": market, "config_yaml_path": str(source),
                "symbols": market_doc["symbols"], "effective": runtime["symbols"],
            }
            if args.format == "json" or json_flag:
                return emit_json(payload)
            print(f"{market.upper()} 监控标的（{source}）")
            for entry in payload["effective"]:
                put = bool((entry.get("sell_put") or {}).get("enabled"))
                call = bool((entry.get("sell_call") or {}).get("enabled"))
                print(f"  {entry['symbol']}: CSP={'on' if put else 'off'} CC={'on' if call else 'off'}")
            return 0

        calibration = calibrate_symbol(args.symbol, config=document)
        if calibration.status != "ok" or not calibration.market:
            raise AgentToolError(code="INPUT_ERROR", message=calibration.message)
        inferred_market = calibration.market.lower()
        market = normalize_config_market(args.market or inferred_market)
        if market != inferred_market:
            raise AgentToolError(code="INPUT_ERROR", message=f"{args.symbol} belongs to {inferred_market}, not {market}")
        action = {"rm": "remove"}.get(args.command, args.command)
        mutation: dict[str, Any] = {"action": action, "symbol": args.symbol}
        extra_sets = _advanced_strategy_sets(args) if action in {"add", "edit"} else {}
        if action == "add":
            mutation["inherit_defaults"] = True
            mutation["set"] = {**(add_values or {}), **extra_sets}
        if action == "edit":
            if args.set:
                mutation["set"] = {**_edit_values(args.set), **extra_sets}
            elif extra_sets:
                mutation["set"] = extra_sets
            elif not any(
                getattr(args, attr, None) is not None
                for attr in ("limit_expirations", "use", "accounts", "broker", "ensure_use")
            ):
                _edit_values(args.set)
        if action in {"add", "edit"}:
            if getattr(args, "limit_expirations", None) is not None:
                mutation["limit_expirations"] = int(args.limit_expirations)
            if getattr(args, "use", None):
                mutation["use"] = list(args.use) if len(args.use) > 1 else args.use[0]
            if getattr(args, "accounts", None):
                mutation["accounts"] = list(args.accounts)
            if getattr(args, "broker", None):
                mutation["broker"] = args.broker
        if action == "edit":
            if getattr(args, "upsert", False):
                mutation["upsert"] = True
            if getattr(args, "ensure_use", None):
                mutation["ensure_use"] = list(args.ensure_use)
        result = mutate_yaml_symbol_config(
            repo_root=repo_base(), market=market, payload=mutation,
            config_path=source,
            rebuild_runtime_root=resolve_effective_rebuild_runtime_root(args.rebuild_runtime_root),
            apply=bool(args.apply),
            expected_source_sha256=args.expected_source_sha256,
            require_expected_source_sha256=json_flag,
        )
        if json_flag:
            summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
            result = ensure_write_contract_fields(
                result,
                before_summary=summary.get("before_effective"),
                after_summary=summary.get("after_effective"),
            )
            return emit_json(result)
        if args.format == "json":
            return emit_json(result)
        summary = result["summary"]
        state = "已写入 YAML 并重建快照" if result["write_applied"] else "预览，未写入"
        print(f"{state}：{summary['action']} {summary['canonical_symbol']} · {source}")
        print("共享账户：" + ", ".join(summary["affected_accounts"]))
        if action != "remove":
            entry = summary["after_effective"]
            for label, key in (("CSP", "sell_put"), ("CC", "sell_call")):
                setting = entry[key]
                bounds = " ".join(
                    f"{bound}_strike={setting[bound + '_strike']}"
                    for bound in ("min", "max") if bound + "_strike" in setting
                )
                print(f"  {label}: {'on' if setting['enabled'] else 'off'}{(' · ' + bounds) if bounds else ''}")
        if not result["write_applied"]:
            print("源版本：" + result["source_revision"]["before_sha256"])
            print("确认后追加 --apply --expected-source-sha256 " + result["source_revision"]["before_sha256"])
        elif result.get("backup_path"):
            print(f"配置备份：{result['backup_path']}")
        return 0
    except AgentToolError as exc:
        if json_flag:
            return emit_error_json(exc, tool_name="om.symbols", exit_code=2)
        raise SystemExit(f"{exc.code}: {exc.message}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
