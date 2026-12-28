from __future__ import annotations

import re
import shlex
from datetime import date
from typing import Callable

from src.application.account_config import normalize_accounts
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control.capability_catalog import commands_by_intent, operation_target_intents
from src.application.bot.control.contracts import ControlCommand
from src.application.bot.control.position_query import parse_position_query_text, position_query_intent_arguments
from src.application.performance.query_contracts import EVALUATION_STRATEGIES
from src.application.trades.attribution import (
    parse_attribution_batch_json,
    validate_attribution_batch as validate_attribution_batch,
)


_MONTH_RE = re.compile(r"^(20\d{2})[-/.](0[1-9]|1[0-2])$")
_YEAR_RE = re.compile(r"^(20\d{2})年?$")
_YEAR_MONTH_CN_RE = re.compile(r"^(20\d{2})年(1[0-2]|0?[1-9])月$")
_MONTH_CN_RE = re.compile(r"^(1[0-2]|0?[1-9])月$")
_OPERATION_ID_RE = re.compile(r"^in_[A-Za-z0-9_.:-]+$")
_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9_.-]+)?)$")
_DEFAULT_COMMAND_ACCOUNTS = ("lx", "sy")
_COMMANDS = commands_by_intent()
_KNOWN_SLASH_COMMANDS = frozenset(
    cmd.lower()
    for intent in (
        "help",
        "runtime_status",
        "healthcheck",
        "config_validate",
        "position_query",
        "assigned_stock_position_query",
        "option_performance_report",
        "runtime_runs",
        "runtime_logs",
        "symbol_list",
        "symbol_add",
        "pending_operations",
        "attribution_preview",
        "assignment_reserve_list",
        "assignment_reserve_preview",
        "manual_trade_open",
        "manual_trade_close",
        "manual_expiry",
        "manual_trade_update",
        "manual_trade_confirm",
        "manual_trade_cancel",
        "upgrade_now",
        "monitor_run_now",
    )
    for cmd in _COMMANDS.get(intent, ())
)
_CONFIRM_TARGETS = operation_target_intents("confirm")
_CANCEL_TARGETS = operation_target_intents("cancel")

# /assigned-stock status vocabulary: every accepted token and the status it selects.
_ASSIGNED_STOCK_STATUS_TOKENS: dict[str, str] = {
    "all": "all",
    "全部": "all",
    "open": "open",
    "持仓": "open",
    "未卖出": "open",
    "partially_sold": "partially_sold",
    "partial": "partially_sold",
    "partially-sold": "partially_sold",
    "部分卖出": "partially_sold",
    "closed": "closed",
    "close": "closed",
    "已卖出": "closed",
    "已关闭": "closed",
}

# /income period aliases that select a period without a month/year selector.
_INCOME_PERIOD_TOKENS: dict[str, str] = {
    "mtd": "mtd",
    "本月": "mtd",
    "this-month": "mtd",
    "ytd": "ytd",
    "今年": "ytd",
    "年初至今": "ytd",
    "year-to-date": "ytd",
}


def parse_bot_control_command(
    text: str,
    *,
    now_fn: Callable[[], date] | None = None,
    accounts: list[str] | tuple[str, ...] | None = None,
) -> ControlCommand | None:
    raw = str(text or "").strip()
    if not raw.startswith("/"):
        return None
    head = raw.split(maxsplit=1)[0].lower()
    if is_model_command(head):
        return parse_model_command(head, [])
    if head not in _KNOWN_SLASH_COMMANDS:
        try:
            parts = _split_command(raw)
        except AgentToolError:
            raise AgentToolError(
                code="NEEDS_CLARIFICATION",
                message=f"未知 command：{head}",
                hint="使用 /help 查看支持的 command。",
                details={"command": head, "unknown_command": True},
            )
    else:
        parts = _split_command(raw)
    command = parts[0].lower()
    args = parts[1:]
    today = now_fn() if now_fn is not None else date.today()
    account_values = normalize_accounts(accounts, fallback=_DEFAULT_COMMAND_ACCOUNTS)
    account_set = frozenset(account_values)

    if command in _COMMANDS["help"]:
        return _intent("help")
    if command in _COMMANDS["runtime_status"]:
        _reject_extra(command, args)
        return _intent("runtime_status")
    if command in _COMMANDS["healthcheck"]:
        _reject_extra(command, args)
        return _intent("healthcheck")
    if command in _COMMANDS["config_validate"]:
        _reject_extra(command, args)
        return _intent("config_validate")
    if command in _COMMANDS["position_query"]:
        return _parse_positions(command, args, today=today, accounts=account_values)
    if command in _COMMANDS["assigned_stock_position_query"]:
        return _parse_assigned_stock(command, args, accounts=account_set)
    if command in _COMMANDS["option_performance_report"]:
        return _parse_income(command, args, today=today, accounts=account_set)
    if command in _COMMANDS["runtime_runs"]:
        return _parse_runs(command, args)
    if command in _COMMANDS["runtime_logs"]:
        return _parse_logs(command, args)
    if command in _COMMANDS["symbol_list"] or command in _COMMANDS["symbol_add"]:
        return _parse_symbol_command(command, args)
    if command in _COMMANDS["pending_operations"]:
        _reject_extra(command, args)
        return _intent("pending_operations")
    if is_model_command(command):
        return parse_model_command(command, args)
    if command in _COMMANDS["attribution_preview"]:
        if len(args) == 3 and args[0] in account_set and args[1] == "batch":
            try:
                batch = parse_attribution_batch_json(args[2])
            except (ValueError, TypeError, RecursionError) as exc:
                raise AgentToolError(code="INPUT_ERROR", message=f"批量归属输入无效：{exc}") from exc
            return _intent("attribution_preview", {"account": args[0], **batch})
        if len(args) not in {3, 4} or args[0] not in account_set or args[2] not in {"ordinary", "wheel"}:
            raise AgentToolError(code="INPUT_ERROR", message="格式：/attribute <账户> <execution_key> <ordinary|wheel> [target_id]；多分支 Wheel 用逗号列出每张合约的分支 ID。")
        return _intent("attribution_preview", {"account": args[0], "execution_key": args[1], "action": args[2],
                                               **({"target_id": args[3]} if len(args) == 4 else {})})
    if command in _COMMANDS["assignment_reserve_list"]:
        if len(args) == 2 and args[0] in account_set and args[1] == "list":
            return _intent("assignment_reserve_list", {"account": args[0]})
        if len(args) in {4, 5} and args[0] in account_set and args[1] == "preview-resolve-delivery":
            resolution_map = {"confirm-sent": "confirm_sent", "mark-failed": "mark_failed"}
            res_val = resolution_map.get(args[3].strip().lower())
            if res_val == "confirm_sent":
                msg_id = args[4].strip() if len(args) == 5 else ""
                if not msg_id:
                    raise AgentToolError(
                        code="INPUT_ERROR",
                        message="confirm-sent 必须提供飞书 message_id：/assignment-reserve <账户> preview-resolve-delivery <delivery_id> confirm-sent <message_id>",
                    )
                return _intent(
                    "assignment_reserve_preview",
                    {
                        "account": args[0],
                        "action": "resolve_delivery",
                        "delivery_id": args[2].strip(),
                        "resolution": res_val,
                        "provider_message_id": msg_id,
                    },
                )
            if res_val == "mark_failed":
                if len(args) != 4:
                    raise AgentToolError(
                        code="INPUT_ERROR",
                        message="mark-failed 不接受额外参数：/assignment-reserve <账户> preview-resolve-delivery <delivery_id> mark-failed",
                    )
                return _intent(
                    "assignment_reserve_preview",
                    {
                        "account": args[0],
                        "action": "resolve_delivery",
                        "delivery_id": args[2].strip(),
                        "resolution": res_val,
                    },
                )
        action_map = {
            "preview-confirm": "confirm",
            "preview-undo": "undo",
            "preview-recover": "recover_to_pending",
            "preview-restore-exempt": "restore_exempt",
        }
        if len(args) >= 3 and args[0] in account_set and args[1] in action_map:
            event_ids = [item.strip() for token in args[2:] for item in token.split(",") if item.strip()]
            if event_ids:
                return _intent(
                    "assignment_reserve_preview",
                    {"account": args[0], "action": action_map[args[1]], "event_ids": event_ids},
                )
        raise AgentToolError(
            code="INPUT_ERROR",
            message=(
                "格式：/assignment-reserve <账户> "
                "<list|preview-confirm|preview-undo|preview-recover|preview-resolve-delivery> [参数...]"
            ),
        )
    if command in _COMMANDS["manual_trade_open"]:
        return _parse_manual_trade_preview_command(
            command,
            args,
            intent_name="manual_trade_open",
            action_prefix="记录开仓",
            hint="格式：/record-open [账户] <标的> <short|long> <put|call> strike <行权价> exp <YYYY-MM-DD> <张数>张 premium <权利金> multiplier <乘数>。",
        )
    if command in _COMMANDS["manual_trade_close"]:
        return _parse_manual_trade_preview_command(
            command,
            args,
            intent_name="manual_trade_close",
            action_prefix="记录平仓",
            hint="格式：/record-close record_id=<record_id> <张数>张 close <平仓价>。",
        )
    if command in _COMMANDS["manual_expiry"]:
        return _parse_manual_trade_preview_command(
            command,
            args,
            intent_name="manual_expiry",
            action_prefix="记录到期失效",
            hint="格式：/record-expiry <富途期权到期失效通知>。",
        )
    if command in _COMMANDS["manual_trade_update"]:
        return _parse_manual_trade_update_command(command, args)
    if command in _COMMANDS["manual_trade_confirm"]:
        return _parse_operation_command(command, args, target_map=_CONFIRM_TARGETS, action_label="确认")
    if command in _COMMANDS["manual_trade_cancel"]:
        return _parse_operation_command(command, args, target_map=_CANCEL_TARGETS, action_label="取消")
    if command in _COMMANDS["upgrade_now"]:
        return _parse_upgrade_command(command, args)
    if command in _COMMANDS["monitor_run_now"]:
        return _parse_monitor_run_command(command, args, accounts=account_set)

    raise AgentToolError(
        code="NEEDS_CLARIFICATION",
        message=f"未知 command：{command}",
        hint="使用 /help 查看支持的 command。",
        details={"command": command, "unknown_command": True},
    )


parse_agent_command = parse_bot_control_command


def _intent(name: str, arguments: dict[str, object] | None = None) -> ControlCommand:
    return ControlCommand(intent_name=name, arguments=dict(arguments or {}), source="command", confidence=1.0)


def _split_command(raw: str) -> list[str]:
    try:
        parts = shlex.split(raw)
    except ValueError as exc:
        raise AgentToolError(code="NEEDS_CLARIFICATION", message="command 格式不完整。", hint=str(exc)) from exc
    if not parts:
        raise AgentToolError(code="NEEDS_CLARIFICATION", message="请输入 command，例如 /help。")
    return parts


def _parse_positions(command: str, args: list[str], *, today: date, accounts: list[str]) -> ControlCommand:
    raw = "持仓" if not args else f"持仓 {' '.join(args)}"
    query = parse_position_query_text(raw, today=today, accounts=accounts)
    return _intent("position_query", position_query_intent_arguments(query))


def _parse_assigned_stock(command: str, args: list[str], *, accounts: frozenset[str]) -> ControlCommand:
    account: str | None = None
    status: str = "open"
    symbol: str | None = None
    lot_id: str | None = None
    refresh_quotes = True
    period: dict[str, object] = {}
    explicit_status = False
    for arg in args:
        normalized = arg.lower()
        if any(normalized.startswith(prefix) for prefix in ("year=", "month=", "from=", "to=")):
            key, value = arg.split("=", 1)
            field = {"year": "assignment_year", "month": "assignment_month", "from": "assignment_start_date", "to": "assignment_end_date"}[key.lower()]
            if field in period:
                raise _bad_arg(command, arg, "期间参数不能重复。")
            if field == "assignment_year":
                if not value.isdigit():
                    raise _bad_arg(command, arg, "year 必须为年份整数。")
                period[field] = int(value)
            else:
                period[field] = value
        elif normalized in accounts:
            if account is not None and account != normalized:
                raise _bad_arg(command, arg, "只能指定一个已配置账户。")
            account = normalized
        elif normalized in _ASSIGNED_STOCK_STATUS_TOKENS:
            status = _ASSIGNED_STOCK_STATUS_TOKENS[normalized]
            explicit_status = True
        elif normalized in {"no-refresh", "no_refresh", "offline"}:
            refresh_quotes = False
        elif normalized.startswith("stock_lot_id="):
            lot_id = arg.split("=", 1)[1].strip() or None
        elif symbol is None:
            symbol = arg.upper()
        else:
            raise _bad_arg(
                command,
                arg,
                "支持：/assigned-stock [账户|all] [symbol] [open|partially_sold|closed|all] [no-refresh] [year=YYYY|month=YYYY-MM|from=YYYY-MM-DD to=YYYY-MM-DD]。",
            )
    if period:
        if explicit_status and status != "all":
            raise _bad_arg(command, status, "期间查询包含全部状态，请使用 all。")
        status = "all"
    payload: dict[str, object] = {
        "assigned_stock_status": status,
        "refresh_quotes": refresh_quotes,
        **period,
    }
    if account:
        payload["account"] = account
    if symbol:
        payload["symbol"] = symbol
    if lot_id:
        payload["stock_lot_id"] = lot_id
    return _intent("assigned_stock_position_query", payload)


def _parse_manual_trade_preview_command(
    command: str,
    args: list[str],
    *,
    intent_name: str,
    action_prefix: str,
    hint: str,
) -> ControlCommand:
    if not args:
        raise _bad_arg(command, "", hint)
    raw_text = f"{action_prefix} {' '.join(args)}"
    return _intent(intent_name, {"raw_text": raw_text})


def _parse_symbol_command(command: str, args: list[str]) -> ControlCommand:
    if not args:
        return _intent("symbol_list")
    action = args[0].lower()
    if action in {"list", "ls", "show"}:
        if len(args) != 1:
            raise _bad_arg(command, " ".join(args[1:]), "支持：/symbols、/symbol add <symbol>、/symbol edit <symbol> <field>=<value>、/symbol remove <symbol>。")
        return _intent("symbol_list")
    if action in {"add", "new"}:
        if len(args) < 2:
            raise _bad_arg(command, "", "格式：/symbol add <symbol> put sell_put.max_strike=<price> 或 call sell_call.min_strike=<price>；可同时选择 put call，并补充 min/max_strike、use、limit_exp。")
        return _intent("symbol_add", _symbol_add_args(args[1:]))
    if action in {"edit", "set"}:
        if len(args) < 3:
            raise _bad_arg(command, "", "格式：/symbol edit <symbol> <field>=<value> [field=value ...]。")
        return _intent("symbol_edit", _symbol_edit_args(args[1:]))
    if action in {"remove", "rm", "delete", "del"}:
        if len(args) != 2:
            raise _bad_arg(command, " ".join(args[1:]), "格式：/symbol remove <symbol>。")
        return _intent("symbol_remove", {"symbol": args[1]})
    raise _bad_arg(command, args[0], "支持：/symbols、/symbol add、/symbol edit、/symbol remove。")


def _symbol_add_args(args: list[str]) -> dict[str, object]:
    symbol = args[0]
    out: dict[str, object] = {
        "symbol": symbol,
        "sell_put_enabled": False,
        "sell_call_enabled": False,
    }
    accounts: list[str] = []
    for raw in args[1:]:
        normalized = raw.lower()
        if normalized in {"put", "sell_put"}:
            out["sell_put_enabled"] = True
        elif normalized in {"call", "sell_call", "covered_call"}:
            out["sell_call_enabled"] = True
        elif "=" in raw:
            key, value = _split_key_value(raw)
            if key == "use":
                out["use"] = value
            elif key in {"limit_exp", "limit_expirations"}:
                out["limit_expirations"] = _positive_int(value, key)
            elif key == "accounts":
                accounts.extend(item.strip() for item in value.split(",") if item.strip())
            elif key in {f"{side}.{bound}_strike" for side in ("sell_put", "sell_call", "covered_call") for bound in ("min", "max")}:
                field = key.replace("covered_call.", "sell_call.").replace(".", "_")
                if field in out:
                    raise AgentToolError(code="NEEDS_CLARIFICATION", message=f"重复的 symbol add 参数：{key}")
                out[field] = value  # Numeric/range validation belongs to the symbol authoring owner.
            else:
                raise AgentToolError(code="NEEDS_CLARIFICATION", message=f"无法识别 symbol add 参数：{raw}", hint="格式：/symbol add <symbol> put sell_put.max_strike=<price> 或 call sell_call.min_strike=<price>；可同时选择 put call，并补充 min/max_strike、use、limit_exp。")
        else:
            raise AgentToolError(code="NEEDS_CLARIFICATION", message=f"无法识别 symbol add 参数：{raw}", hint="格式：/symbol add <symbol> put sell_put.max_strike=<price> 或 call sell_call.min_strike=<price>；可同时选择 put call，并补充 min/max_strike、use、limit_exp。")
    if accounts:
        out["accounts"] = accounts
    return out


def _symbol_edit_args(args: list[str]) -> dict[str, object]:
    symbol = args[0]
    values: dict[str, object] = {}
    ensure_use: list[str] = []
    for raw in args[1:]:
        key, value = _split_key_value(raw)
        if key == "ensure_use":
            ensure_use.extend(item.strip() for item in value.split(",") if item.strip())
            continue
        values[key] = _parse_scalar(value)
    out: dict[str, object] = {"symbol": symbol, "set": values}
    if ensure_use:
        out["ensure_use"] = ensure_use
    return out


def _parse_upgrade_command(command: str, args: list[str]) -> ControlCommand:
    if len(args) > 2:
        raise _bad_arg(command, " ".join(args), "支持：/upgrade 或 /upgrade v<version>。")
    tokens = [arg for arg in args if arg.lower() not in {"now", "check"}]
    if len(tokens) > 1:
        raise _bad_arg(command, " ".join(args), "支持：/upgrade 或 /upgrade v<version>。")
    payload: dict[str, object] = {}
    if tokens:
        match = _VERSION_RE.match(tokens[0])
        if not match:
            raise _bad_arg(command, tokens[0], "target version 必须类似 v1.2.345。")
        payload["target_version"] = match.group(1)
    return _intent("upgrade_now", payload)


def _parse_monitor_run_command(command: str, args: list[str], *, accounts: frozenset[str]) -> ControlCommand:
    if not args:
        raise _bad_arg(command, "", "格式：/monitor-run hk [accounts=账户1,账户2] [timeout=600]。")
    market: str | None = None
    selected_accounts: list[str] = []
    timeout_seconds: int | None = None
    for raw in args:
        normalized = raw.lower()
        if normalized in {"hk", "港股", "香港"}:
            if market is not None and market != "hk":
                raise _bad_arg(command, raw, "只能指定一个市场：hk 或 us。")
            market = "hk"
        elif normalized in {"us", "usa", "美股", "美国"}:
            if market is not None and market != "us":
                raise _bad_arg(command, raw, "只能指定一个市场：hk 或 us。")
            market = "us"
        elif normalized in accounts:
            selected_accounts.append(normalized)
        elif "=" in raw:
            key, value = _split_key_value(raw)
            if key == "accounts":
                selected_accounts.extend(item.strip().lower() for item in re.split(r"[\s,，]+", value) if item.strip())
            elif key in {"timeout", "timeout_seconds"}:
                timeout_seconds = _positive_int(value, key)
            else:
                raise _bad_arg(command, raw, "支持：/monitor-run hk [accounts=账户1,账户2] [timeout=600]。")
        else:
            raise _bad_arg(command, raw, "支持：/monitor-run hk [accounts=账户1,账户2] [timeout=600]。")
    if market is None:
        raise _bad_arg(command, "", "请明确市场：hk/港股 或 us/美股。")
    payload: dict[str, object] = {"market": market}
    if selected_accounts:
        payload["accounts"] = selected_accounts
    if timeout_seconds is not None:
        payload["timeout_seconds"] = timeout_seconds
    return _intent("monitor_run_now", payload)


def _parse_manual_trade_update_command(command: str, args: list[str]) -> ControlCommand:
    if not args:
        raise _bad_arg(command, "", "格式：/record-update <field>=<value> [operation_id]。")
    operation_id: str | None = None
    updates: dict[str, object] = {}
    for raw in args:
        if _OPERATION_ID_RE.match(raw):
            operation_id = raw
            continue
        key, value = _split_key_value(raw)
        updates[key] = _parse_scalar(value)
    if not updates:
        raise _bad_arg(command, "", "至少提供一个 field=value。")
    return _intent(
        "manual_trade_update",
        {
            "operation_id": operation_id,
            "operation_resolution": "explicit" if operation_id else "latest_pending",
            "updates": updates,
        },
    )


def _parse_income(
    command: str,
    args: list[str],
    *,
    today: date,
    accounts: frozenset[str],
) -> ControlCommand:
    account: str | None = None
    evaluation = any(arg.lower() in {"评价", "evaluation"} for arg in args)
    period = "ytd" if evaluation else "mtd"
    detail = {}
    views = {"策略": "strategy", "标的": "symbol", "周期": "cycle", "交易": "trade", "明细": "trade", "待核": "gaps",
             "行为": "behavior", "担保": "collateral", "资金": "capital", "账户": "account", "account": "account"}
    strategies = {**{name: name for name in EVALUATION_STRATEGIES}, "未归属": "unattributed", "其他": "other"}
    periods = {"今日": "day", "本周": "week", "本季": "quarter", "近30天": "rolling30",
               "近90天": "rolling90", "近1年": "rolling1y", "成立以来": "inception"}
    selector: dict[str, object] = {}
    basis: str | None = None
    for arg in args:
        normalized = arg.lower()
        if normalized in accounts:
            if account is not None and account != normalized:
                raise _bad_arg(command, arg, "只能指定一个已配置账户。")
            account = normalized
        elif normalized in {"all", "全部"}:
            continue
        elif normalized in {"评价", "evaluation"}:
            if basis and basis != "evaluation":
                raise _bad_arg(command, arg, "只能选择一种统计口径。")
            basis = "evaluation"
        elif evaluation and normalized in periods:
            period, selector = periods[normalized], {}
        elif evaluation and normalized in views:
            if "eval_view" in detail:
                raise _bad_arg(command, arg, "只能选择一个评价视图。")
            detail["eval_view"] = views[normalized]
        elif evaluation and normalized in strategies:
            if "eval_strategy" in detail:
                raise _bad_arg(command, arg, "只能选择一个评价策略。")
            detail["eval_strategy"] = strategies[normalized]
        elif evaluation and normalized.startswith("symbol=") and len(normalized) > 7:
            if "eval_symbol" in detail:
                raise _bad_arg(command, arg, "只能指定一个标的。")
            detail["eval_symbol"] = normalized[7:].upper()
        elif normalized in {"对账", "cashflow", "opening_cohort", "开仓批次"}:
            selected_basis = "cashflow" if normalized in {"对账", "cashflow"} else "opening_cohort"
            if basis is not None and basis != selected_basis:
                raise _bad_arg(command, arg, "只能选择一种统计口径。")
            basis = selected_basis
        elif normalized in _INCOME_PERIOD_TOKENS:
            period = _INCOME_PERIOD_TOKENS[normalized]
            selector = {}
        elif normalized in {"上月", "last-month"}:
            period = "month"
            selector = {"month": _previous_month(today)}
        elif match := _MONTH_RE.match(normalized):
            period = "month"
            selector = {"month": f"{int(match.group(1)):04d}-{int(match.group(2)):02d}"}
        elif match := _YEAR_MONTH_CN_RE.match(normalized):
            period = "month"
            selector = {"month": f"{int(match.group(1)):04d}-{int(match.group(2)):02d}"}
        elif match := _MONTH_CN_RE.match(normalized):
            month = int(match.group(1))
            year = today.year - (month > today.month)
            period = "month"
            selector = {"month": f"{year:04d}-{month:02d}"}
        elif match := _YEAR_RE.match(normalized):
            period = "year"
            selector = {"year": int(match.group(1))}
        else:
            raise _bad_arg(
                command,
                arg,
                "支持：/income [账户] mtd|ytd|上月|YYYY-MM|YYYY [对账|开仓批次]。",
            )
    payload: dict[str, object] = {"period": period, **selector, **detail}
    if basis:
        payload["basis"] = basis
    if account:
        payload["account"] = account
    return _intent("option_performance_report", payload)


def _previous_month(today: date) -> str:
    return f"{today.year - (today.month == 1):04d}-{12 if today.month == 1 else today.month - 1:02d}"


def _parse_runs(command: str, args: list[str]) -> ControlCommand:
    if not args:
        return _intent("runtime_runs", {"limit": 10})
    if len(args) != 1:
        raise _bad_arg(command, " ".join(args), "支持：/runs 或 /runs 20。")
    try:
        limit = int(args[0])
    except ValueError as exc:
        raise _bad_arg(command, args[0], "limit 必须是整数。") from exc
    return _intent("runtime_runs", {"limit": max(1, min(limit, 50))})


def _parse_logs(command: str, args: list[str]) -> ControlCommand:
    if len(args) != 1:
        raise _bad_arg(command, " ".join(args), "支持：/logs <run_id>。")
    return _intent("runtime_logs", {"run_id": args[0], "kind": "all", "lines": 50})


def is_model_command(command: str) -> bool:
    return command in {"/model", "/models"}


def parse_model_command(command: str, args: list[str]) -> ControlCommand:
    del args
    raise AgentToolError(
        code="UNSUPPORTED_OPERATION",
        message="/model 命令已退役，不再支持通过聊天查询或切换模型。",
        hint="使用 /help 查看支持的命令。",
        details={"command": command, "retired": True},
    )


_parse_model_command = parse_model_command


def _parse_operation_command(
    command: str,
    args: list[str],
    *,
    target_map: dict[str, str],
    action_label: str,
) -> ControlCommand:
    if not args:
        raise AgentToolError(
            code="NEEDS_CLARIFICATION",
            message=f"请指定要{action_label}的操作类型。",
            hint=f"示例：{command} trade in_xxx、{command} symbol in_xxx、{command} upgrade in_xxx、{command} monitor-run in_xxx。",
        )
    target = args[0].lower()
    if target in {"model", "models", "模型"}:
        raise AgentToolError(
            code="UNSUPPORTED_OPERATION",
            message="模型切换确认入口已退役，历史模型切换预览只读，禁止写入模型配置。",
            hint="使用 /help 查看支持的命令。",
            details={"target": target, "retired": True},
        )
    if _OPERATION_ID_RE.match(args[0]):
        raise AgentToolError(
            code="NEEDS_CLARIFICATION",
            message=f"请指定这个 operation_id 属于哪类操作后再{action_label}。",
            hint=f"示例：{command} trade {args[0]}、{command} symbol {args[0]}、{command} upgrade {args[0]}、{command} monitor-run {args[0]}。",
        )
    intent_name = target_map.get(target)
    if not intent_name:
        raise _bad_arg(command, args[0], "操作类型只支持 attribution、trade、symbol、upgrade、monitor-run。")
    if len(args) > 2:
        raise _bad_arg(command, " ".join(args[2:]), f"支持：{command} {args[0]} 或 {command} {args[0]} in_xxx。")
    operation_id = args[1] if len(args) == 2 else None
    if operation_id and not _OPERATION_ID_RE.match(operation_id):
        raise _bad_arg(command, operation_id, "operation_id 应形如 in_xxx。")
    return _intent(
        intent_name,
        {
            "operation_id": operation_id,
            "operation_resolution": "explicit" if operation_id else "latest_pending",
        },
    )


def _split_key_value(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise AgentToolError(code="NEEDS_CLARIFICATION", message=f"参数需要使用 key=value：{raw}")
    key, value = raw.split("=", 1)
    key = key.strip()
    value = value.strip()
    if not key or not value:
        raise AgentToolError(code="NEEDS_CLARIFICATION", message=f"参数需要使用 key=value：{raw}")
    return key, value


def _parse_scalar(value: str) -> object:
    lower = value.lower()
    if lower in {"true", "yes", "on", "1"}:
        return True
    if lower in {"false", "no", "off", "0"}:
        return False
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value


def _positive_int(value: str, name: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=f"{name} must be an integer") from exc
    if parsed <= 0:
        raise AgentToolError(code="INPUT_ERROR", message=f"{name} must be positive")
    return parsed


def _reject_extra(command: str, args: list[str]) -> None:
    if args:
        raise _bad_arg(command, " ".join(args), f"{command} 不接受额外参数。")


def _bad_arg(command: str, arg: str, hint: str) -> AgentToolError:
    return AgentToolError(
        code="NEEDS_CLARIFICATION",
        message=f"{command} 参数无法识别：{arg}",
        hint=hint,
    )
