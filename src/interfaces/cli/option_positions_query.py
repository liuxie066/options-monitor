"""Query & readback handlers for `om option-positions`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast

from domain.domain.ledger.position_fields import (
    normalize_account,
    normalize_broker,
)
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.config_loader import resolve_data_config_path
from src.application.ledger.api import (
    format_position_cash_secured,
    inspect_ledger_stores,
    list_combo_pair_inferences,
    list_position_rows,
)
from src.application.positions.inspection import (
    build_lot_event_history,
    inspect_projection_state,
)
from src.application.trade_time_format import add_trade_time_beijing
from src.interfaces.cli.cli_runtime import emit_error_json, emit_json


def store_inspect_data_config(
    args: argparse.Namespace,
    *,
    base: Path,
    deps: Any,
) -> tuple[Path, Path | None]:
    config_ref = str(getattr(args, "store_config", "") or "").strip()
    explicit_data_config = str(
        getattr(args, "store_data_config", "") or getattr(args, "data_config", "") or ""
    ).strip()
    if not config_ref:
        return resolve_data_config_path(base=base, data_config=(explicit_data_config or None)), None

    config_path = deps._resolve_path_under(config_ref, base=base)
    if explicit_data_config:
        return deps._resolve_path_under(explicit_data_config, base=base), config_path

    cfg = deps._load_json_object(config_path)
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}
    data_ref = str(portfolio_cfg.get("data_config") or "").strip() if isinstance(portfolio_cfg, dict) else ""
    if data_ref:
        data_path = Path(data_ref).expanduser()
        if not data_path.is_absolute():
            data_path = (config_path.parent / data_path).resolve()
        return data_path, config_path
    return (config_path.parent / "portfolio.runtime.json").resolve(), config_path


def print_store_inspect_text(payload: dict[str, object]) -> None:
    active_raw = payload.get("active")
    summary_raw = payload.get("summary")
    active = cast(dict[str, object], active_raw) if isinstance(active_raw, dict) else {}
    summary = cast(dict[str, object], summary_raw) if isinstance(summary_raw, dict) else {}
    print("# option_positions store")
    print(f"active: {active.get('sqlite_path')}")
    print(f"runtime_root: {active.get('runtime_root')} ({active.get('runtime_root_source')})")
    print(
        "active_counts: "
        f"trade_events={active.get('trade_event_count')} "
        f"position_lots={active.get('position_lot_count')} "
        f"exists={active.get('db_exists')}"
    )
    print(
        "summary: "
        f"existing={summary.get('existing_candidate_count')} "
        f"populated={summary.get('populated_candidate_count')} "
        f"multiple_populated={summary.get('multiple_populated')}"
    )
    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        print("# candidates")
        for item in candidates:
            if not isinstance(item, dict):
                continue
            item_map = cast(dict[str, object], item)
            roles_raw = item_map.get("roles")
            roles = ",".join(str(role) for role in roles_raw) if isinstance(roles_raw, list) else ""
            print(
                f"- {roles or '-'} | exists={item_map.get('exists')} "
                f"trade_events={item_map.get('trade_event_count')} "
                f"position_lots={item_map.get('position_lot_count')} | {item_map.get('path')}"
            )
    warnings = payload.get("warnings")
    if isinstance(warnings, list) and warnings:
        print("# warnings")
        for warning in warnings:
            print(f"- {warning}")


def handle_pre_repo_query(
    args: argparse.Namespace,
    *,
    base: Path,
    json_flag: bool,
    deps: Any,
) -> int | None:
    """Handle query subcommands that resolve their own read runtime (or return None to continue)."""
    if args.cmd == "store":
        data_config_path, config_path = store_inspect_data_config(args, base=base, deps=deps)
        payload = inspect_ledger_stores(
            data_config_path,
            runtime_root=getattr(args, "runtime_root", None),
            config_path=config_path,
        )
        if args.format == "json" or json_flag:
            return emit_json(payload)
        print_store_inspect_text(payload)
        return 0

    if args.cmd == "assigned-stock":
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload: dict[str, Any] = {"action": "assigned-stock"}
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "stock_lot_id",
            "assignment_year",
            "assignment_month",
            "assignment_start_date",
            "assignment_end_date",
            "opend_host",
            "opend_port",
            "as_of_ms",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "refresh_quotes", False):
            payload["refresh_quotes"] = True
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.assigned-stock", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.assigned-stock",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "attribution":
        from src.application.trades.attribution import trade_attribution_read

        payload = {"account": args.account}
        for key in ("config_key", "config_path", "execution_key", "symbol", "status", "cursor", "limit"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        runtime_root = deps._runtime_root_arg(args)
        if runtime_root is not None:
            payload["runtime_root"] = runtime_root
        if getattr(args, "prepare_confirmation", False):
            payload["prepare_confirmation"] = True
        try:
            data, warnings, meta = trade_attribution_read(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.attribution", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.attribution",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "events" and getattr(args, "paged", False):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "events"}
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "option_type",
            "strike",
            "exp",
            "position_effect",
            "cursor",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "include_total", False):
            payload["include_total"] = True
        if args.limit is not None:
            payload["limit"] = int(args.limit)
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.events", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.events",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "events" and not getattr(args, "paged", False):
        paged_only = [
            flag
            for flag, present in (
                ("--config-key", getattr(args, "config_key", None) is not None),
                ("--config-path/--config", getattr(args, "config_path", None) is not None),
                ("--symbol", getattr(args, "symbol", None) is not None),
                ("--option-type", getattr(args, "option_type", None) is not None),
                ("--strike", getattr(args, "strike", None) is not None),
                ("--exp", getattr(args, "exp", None) is not None),
                ("--cursor", getattr(args, "cursor", None) is not None),
                ("--include-total", bool(getattr(args, "include_total", False))),
                ("--position-effect", getattr(args, "position_effect", None) is not None),
            )
            if present
        ]
        if paged_only:
            err = AgentToolError(
                code="INPUT_ERROR",
                message=f"events requires --paged when using: {', '.join(paged_only)}",
                hint="Add --paged to enter config-scoped cursor-paged envelope mode.",
            )
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.events", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}")
        return None

    if args.cmd == "history" and any(getattr(args, key, None) is not None for key in ("config_key", "config_path")):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "history", "record_id": args.record_id}
        for key in ("config_key", "config_path", "data_config", "account"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.history", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.history",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "inspect" and any(getattr(args, key, None) is not None for key in ("config_key", "config_path")):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "inspect"}
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "record_id",
            "account",
            "symbol",
            "option_type",
            "strike",
            "exp",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.inspect", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.inspect",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        return emit_json(envelope)

    if args.cmd == "list" and any(
        getattr(args, key, None) is not None
        for key in (
            "config_key",
            "config_path",
            "query",
            "symbol",
            "option_type",
            "side",
            "strike",
            "exp",
            "expiration_month",
            "expiration_start",
            "expiration_end",
        )
    ):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "list", "status": args.status, "limit": args.limit}
        raw_query = getattr(args, "query", None)
        if raw_query is not None:
            try:
                parsed_query = json.loads(str(raw_query))
            except json.JSONDecodeError as exc:
                err = AgentToolError(code="INPUT_ERROR", message=f"--query must be a valid JSON object: {exc}")
                if json_flag or args.format == "json":
                    return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
                raise SystemExit(f"{err.code}: {err.message}") from exc
            if not isinstance(parsed_query, dict):
                err = AgentToolError(code="INPUT_ERROR", message="--query must be a JSON object")
                if json_flag or args.format == "json":
                    return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
                raise SystemExit(f"{err.code}: {err.message}")
            payload["query"] = parsed_query
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "option_type",
            "side",
            "strike",
            "expiration_month",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "exp", None) is not None:
            payload["expiration_exact"] = args.exp
        if getattr(args, "expiration_start", None) is not None:
            payload["expiration_after"] = args.expiration_start
        if getattr(args, "expiration_end", None) is not None:
            payload["expiration_before"] = args.expiration_end
        if getattr(args, "exp_within_days", None) is not None:
            payload["expiration_within_days"] = int(args.exp_within_days)
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(
            tool_name="option-positions.list",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    return None


def handle_repo_query(
    args: argparse.Namespace,
    *,
    repo: Any,
    state_base: Path,
    ledger_store: dict[str, object],
    json_flag: bool,
    deps: Any,
) -> int | None:
    """Handle direct-repo query subcommands (`list`, `events`, `history`, `inspect`, `combo-inferences`)."""
    if args.cmd == "list":
        broker = normalize_broker(args.broker)
        account = normalize_account(args.account) if args.account else None
        rows = list_position_rows(
            repo,
            broker=broker,
            account=account,
            status=args.status,
            limit=args.limit,
            expiration_within_days=args.exp_within_days,
        )
        if args.format == "json" or json_flag:
            return emit_json(rows)

        if not rows:
            print("(no records)")
            return 0
        print("# position_lots")
        for r in rows:
            ccy = str(r.get("currency") or "USD").upper()
            cash_txt = format_position_cash_secured(r.get("cash_secured_amount"), ccy)
            print(
                f"- {r.get('lot_id') or r.get('record_id')} | {r.get('account')} | {r.get('symbol')} | {r.get('side')} {r.get('option_type')} | "
                f"exp {r.get('expiration_ymd') or '-'} | strike {r.get('strike') if r.get('strike') is not None else '-'} | "
                f"contracts {r.get('contracts')} open {r.get('contracts_open')} closed {r.get('contracts_closed')} | "
                f"{ccy} cash_secured {cash_txt} | status {r.get('status')}"
            )
        return 0

    if args.cmd == "events":
        broker = normalize_broker(args.broker) if args.broker else None
        account = normalize_account(args.account) if args.account else None
        events = repo.list_trade_events()
        rows: list[dict[str, object]] = []
        for event in reversed(events):
            event_broker = normalize_broker(event.get("broker"))
            event_account = normalize_account(event.get("account")) if event.get("account") else None
            if broker and event_broker != broker:
                continue
            if account and event_account != account:
                continue
            rows.append(
                add_trade_time_beijing(
                    {
                        "event_id": event.get("event_id"),
                        "trade_time_ms": event.get("trade_time_ms"),
                        "source_type": event.get("source_type"),
                        "source_name": event.get("source_name"),
                        "broker": event_broker,
                        "account": event_account,
                        "symbol": event.get("symbol"),
                        "option_type": event.get("option_type"),
                        "side": event.get("side"),
                        "position_effect": event.get("position_effect"),
                        "contracts": event.get("contracts"),
                        "price": event.get("price"),
                        "strike": event.get("strike"),
                        "expiration_ymd": event.get("expiration_ymd"),
                        "currency": event.get("currency"),
                    }
                )
            )
            if len(rows) >= max(args.limit if args.limit is not None else 50, 1):
                break
        if args.format == "json" or json_flag:
            return emit_json(rows)
        if not rows:
            print("(no events)")
            return 0
        print("# trade_events")
        for row in rows:
            print(
                f"- {row.get('event_id')} | {row.get('account')} | {row.get('symbol')} | "
                f"{row.get('side')} {row.get('option_type')} {row.get('position_effect')} | "
                f"contracts {row.get('contracts')} | time {row.get('trade_time_beijing') or '-'} | "
                f"source {row.get('source_type')}:{row.get('source_name')}"
            )
        return 0

    if args.cmd == "history":
        try:
            history = build_lot_event_history(repo, base=state_base, lot_id=args.record_id)
        except ValueError as e:
            raise SystemExit(str(e))
        requested_account = str(getattr(args, "account", None) or "").strip().lower()
        if requested_account and any(
            str(row.get("account") or "").strip().lower() != requested_account
            for row in history
        ):
            err = AgentToolError(
                code="PERMISSION_DENIED",
                message="Lot history is outside the requested account scope",
            )
            if args.format == "json" or json_flag:
                return emit_error_json(err, tool_name="option-positions.history", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}")
        if args.format == "json" or json_flag:
            return emit_json(history)
        if not history:
            print("(no related events)")
            return 0
        print(f"# lot_history {args.record_id}")
        for row in history:
            extra = []
            if row.get("void_target_event_id"):
                extra.append(f"void_target={row.get('void_target_event_id')}")
            if row.get("adjust_target_source_event_id"):
                extra.append(f"adjust_target={row.get('adjust_target_source_event_id')}")
            if row.get("close_target_source_event_id"):
                extra.append(f"close_target_src={row.get('close_target_source_event_id')}")
            print(
                f"- {row.get('event_id')} | {row.get('side')} {row.get('option_type')} {row.get('position_effect')} | "
                f"contracts {row.get('contracts')} | time {row.get('trade_time_beijing') or '-'} | "
                f"source {row.get('source_type')}:{row.get('source_name')}"
                + (f" | {' '.join(extra)}" if extra else "")
            )
        return 0

    if args.cmd == "inspect":
        if (
            not any(
                value is not None and str(value).strip()
                for value in (args.record_id, args.account, args.symbol, args.option_type, args.exp)
            )
            and args.strike is None
        ):
            if json_flag:
                return emit_error_json(
                    AgentToolError(code="INPUT_ERROR", message="inspect requires at least one selector"),
                    tool_name="option-positions.inspect",
                    exit_code=2,
                )
            raise SystemExit("inspect requires at least one selector")
        payload = inspect_projection_state(
            repo,
            base=state_base,
            lot_id=args.record_id,
            account=args.account,
            symbol=args.symbol,
            option_type=args.option_type,
            strike=args.strike,
            expiration_ymd=((args.exp or "").strip() or None),
        )
        payload["ledger_store"] = ledger_store
        return emit_json(payload)

    if args.cmd == "combo-inferences":
        rows = list_combo_pair_inferences(
            repo=repo,
            account=normalize_account(args.account),
            status=args.status,
        )
        payload = {
            "ok": True,
            "count": len(rows),
            "inferences": rows,
            "ledger_store": ledger_store,
        }
        if deps._json_or_text_format(args) == "json":
            emit_json(payload)
        else:
            for item in rows:
                print(
                    f"{item.get('status')} {item.get('inference_id')} "
                    f"{item.get('put_record_id')} + {item.get('call_record_id')} "
                    f"evidence={item.get('evidence_grade')} "
                    f"hash={item.get('input_snapshot_hash')}"
                )
        return 0

    return None


__all__ = [
    "handle_pre_repo_query",
    "handle_repo_query",
    "print_store_inspect_text",
    "store_inspect_data_config",
]
