"""Human CLI for the authoritative YAML monitored-symbol list."""

from __future__ import annotations

import argparse
from importlib import import_module
import json
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.config_primitives import normalize_config_market
from src.application.runtime_paths import repo_base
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
from src.interfaces.cli.command_spec import build_standalone_parser
from src.interfaces.cli.specs.symbols import get_spec as get_symbols_spec

_LAZY_SYMBOL_OWNERS: dict[str, str] = {
    "load_yaml_config_file": "src.application.config_yaml",
    "resolve_yaml_config_path": "src.application.config_yaml",
    "resolve_yaml_runtime_config": "src.application.config_yaml",
    "mutate_yaml_symbol_config": "src.application.config_yaml_symbols",
    "symbol_strategy_override": "src.application.config_yaml_symbols",
    "calibrate_symbol": "src.application.symbol_calibration",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_SYMBOL_OWNERS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def _lazy_symbol(name: str) -> Any:
    if name in globals():
        return globals()[name]
    return __getattr__(name)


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


def _parser(*, selected_action: str | None = None) -> argparse.ArgumentParser:
    return build_standalone_parser(
        get_symbols_spec(),
        prog="om symbols",
        description="Manage monitored symbols in config.yaml",
        selected_action=selected_action,
    )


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
    override = _lazy_symbol("symbol_strategy_override")(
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
        source = _lazy_symbol("resolve_yaml_config_path")(yaml_path, repo_root=repo_base())
        doc = _lazy_symbol("load_yaml_config_file")(source)
        calibration = _lazy_symbol("calibrate_symbol")(args.symbol, config=doc)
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
        source = _lazy_symbol("resolve_yaml_config_path")(yaml_path, repo_root=repo_base())
        doc = _lazy_symbol("load_yaml_config_file")(source)
        calibration = _lazy_symbol("calibrate_symbol")(args.symbol, config=doc)
        if calibration.status != "ok" or not calibration.canonical_symbol:
            raise AgentToolError(code="NEEDS_CLARIFICATION", message=calibration.message)
        market = normalize_config_market(args.config_key or calibration.market or "us")
        runtime_cfg, _meta = _lazy_symbol("resolve_yaml_runtime_config")(repo_root=repo_base(), market=market, config_path=source)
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
    raw_argv = list(argv) if argv is not None else None
    selected_action: str | None = None
    if raw_argv and not any(tok in {"-h", "--help"} for tok in raw_argv):
        first = raw_argv[0]
        if first in {"list", "resolve", "show", "add", "edit", "rm"}:
            selected_action = first
    parser = _parser(selected_action=selected_action)
    attach_global_flags_to_parser(parser)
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
        source = _lazy_symbol("resolve_yaml_config_path")(args.config_yaml, repo_root=repo_base())
        if source.suffix.lower() not in {".yaml", ".yml"}:
            raise AgentToolError(code="INPUT_ERROR", message="symbols requires a config.yaml authoring source, not generated JSON")
        document = _lazy_symbol("load_yaml_config_file")(source)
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
            runtime, _ = _lazy_symbol("resolve_yaml_runtime_config")(repo_root=repo_base(), market=market, config_path=source)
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

        calibration = _lazy_symbol("calibrate_symbol")(args.symbol, config=document)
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
        result = _lazy_symbol("mutate_yaml_symbol_config")(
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
