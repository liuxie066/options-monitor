from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, cast
from zoneinfo import ZoneInfo

from domain.domain.close_advice import V4_CLOSE_POLICY_VERSION
from domain.domain.money import quantize_money, to_decimal
from domain.domain.trade_contract_identity import contract_share_quantity

from src.application.bot.control.capability_catalog import command_help_text
from src.application.bot.control.contracts import ControlCommand
from src.application.payload_helpers import as_dict as _dict


HELP_TEXT = command_help_text()
SMALL_TALK_TEXT = "你好。我可以处理 /help 中列出的 OM 能力。发送“你能做什么”或 /help 查看完整菜单。"


def render_canonical_tool_result(*, renderer_key: str, data: dict[str, Any], tool_result: dict[str, Any]) -> str:
    key = str(renderer_key or "").strip()
    renderer = _CANONICAL_RENDERERS.get(key)
    return renderer(data, tool_result) if renderer is not None else ""


def render_inbound_text(*, intent: ControlCommand | None, tool_result: dict[str, Any] | None, error: dict[str, Any] | None = None) -> str:
    if error:
        message = str(error.get("message") or "").strip()
        hint = str(error.get("hint") or "").strip()
        if not hint:
            return message
        if "\n" in hint:
            return f"{message}\n{hint}".strip()
        return f"{message} {hint}".strip()
    if intent and intent.intent_name == "help":
        return HELP_TEXT
    if intent and intent.intent_name == "small_talk":
        return str(intent.arguments.get("response_text") or SMALL_TALK_TEXT).strip() or SMALL_TALK_TEXT
    if not tool_result:
        return "没有执行结果。"
    if not bool(tool_result.get("ok", False)):
        err_raw = tool_result.get("error")
        err = cast(dict[str, Any], err_raw) if isinstance(err_raw, dict) else {}
        message = str(err.get("message") or "查询失败")
        hint = str(err.get("hint") or "").strip()
        if "\n" in hint:
            return f"{message}\n{hint}".strip()
        return f"{message}{(' ' + hint) if hint else ''}".strip()
    name = intent.intent_name if intent else str(tool_result.get("tool_name") or "")
    data_raw = tool_result.get("data")
    data = cast(dict[str, Any], data_raw) if isinstance(data_raw, dict) else {}
    renderer_key = {
        "option_performance_report": "option_performance",
        "position_query": "position_rows",
        "assigned_stock_position_query": "assigned_stock_lifecycle",
        "position_exit_analysis": "position_exit_analysis",
        "runtime_runs": "runtime_runs",
        "runtime_logs": "runtime_logs",
        "runtime_status": "runtime_status",
        "healthcheck": "healthcheck",
        "config_validate": "config_validate",
        "symbol_config_query": "symbol_config",
        "symbol_resolve": "symbol_resolve",
        "candidate_filter_explain": "candidate_filter_explain",
        "cash_headroom_query": "cash_headroom",
    }.get(name)
    if renderer_key:
        rendered = render_canonical_tool_result(renderer_key=renderer_key, data=data, tool_result=tool_result)
        if rendered:
            return rendered
    return "查询完成。"


def render_attribution_preview(operation: dict[str, Any]) -> str:
    preview = operation["preview"]
    lines = [f"归属预览｜{operation['payload']['account']}"]
    for index, fact in enumerate(preview["members"], 1):
        target = preview["targets"][fact["lot_id"]]
        contract = fact["contract_key"]
        ref = fact["broker_account_ref"]
        side = "卖出开仓" if fact["position_side"] == "short" else "买入开仓"
        relations = []
        if fact.get("wheel_branch_id"):
            relations.append(f"Wheel 批次 {fact['wheel_branch_id']}：{fact['contracts']} 张")
        relations.extend(f"Wheel 分支 {row['wheel_branch_id']}：{row['contracts']} 张（股票批次 {row['stock_lot_id']}）"
                         for row in fact.get("wheel_call_allocations") or [])
        if fact.get("strategy_group_id"):
            relations.append(f"Combo Yield {fact['strategy_group_id']}")
        current = "；".join(relations) or {"pending": "待归属", "ordinary": "普通单腿", "conflict": "归属冲突"}.get(
            fact["status"], fact.get("strategy") or "待核实")
        try:
            gross = quantize_money(to_decimal(fact["price"], field_name="price") * contract_share_quantity(fact["contracts"], fact["multiplier"]))
            amount = f"{fact['currency']} {gross:.2f}"
        except (TypeError, ValueError, ArithmeticError):
            amount = "待核实"
        lines.extend([
            f"第 {index} 腿｜{contract['underlying_symbol']} {contract['expiration_ymd']} {contract['strike']} {contract['option_type'].title()}",
            f"成交｜{side} {fact['contracts']} 张，单价 {fact['currency']} {fact['price']}，乘数 {fact['multiplier']}",
            f"权利金毛{'流入' if fact['position_side'] == 'short' else '流出'}｜{amount}（未含费用）",
            f"成交身份｜{fact['execution_key']}；开仓事件 {fact['open_event_id']}",
            f"券商账户｜{ref['broker_id']} / {ref['environment']} / {ref['external_account_id']}",
            f"归属｜{current} → {target}",
        ])
        if fact.get("reason_codes"):
            lines.append("当前提示｜" + "、".join(fact["reason_codes"]))
    lines.extend(["将解除的冲突｜" + ("、".join(preview["conflict_event_ids"]) or "无"),
                  "仍保留的冲突｜" + ("、".join(preview["remaining_conflict_event_ids"]) or "无")])
    lines.extend(["本次只调整归属，成交金额和数量不变；覆盖和风险提示仍单独核对。",
        "本次归属准入已通过，确认时将重新核对。",
        f"确认：/confirm attribution {operation['operation_id']}",
        f"取消：/cancel attribution {operation['operation_id']}", f"有效期至：{operation['expires_at']}"])
    if operation["payload"].get("wheel_branch_ids"):
        lines.insert(-3, "此批次日后若部分平仓或指派，分支占用会保持阻断，待逐张核对结算。")
    return "\n".join(lines)


def render_pending_operations(operations: list[dict[str, Any]]) -> str:
    if not operations:
        return "当前对话没有待确认操作。"
    lines = [f"当前待确认：{len(operations)} 条"]
    for idx, operation in enumerate(operations[:10], start=1):
        operation_id = str(operation.get("operation_id") or "").strip()
        operation_type = str(operation.get("operation_type") or "").strip()
        summary = str(operation.get("summary") or operation_type or "-").strip()
        label = _pending_operation_label(operation_type)
        lines.append(f"{idx}. {operation_id} | {label} | {summary}")
        if operation_type.startswith("model_"):
            lines.append("   状态：已退役（历史预览只读，不再允许确认写入模型配置）")
        elif operation_id:
            confirm, cancel = _pending_operation_commands(operation_type)
            lines.append(f"   确认：{confirm} {operation_id}")
            lines.append(f"   取消：{cancel} {operation_id}")
        expires_at = str(operation.get("expires_at") or "").strip()
        if expires_at:
            lines.append(f"   过期：{expires_at}")
    if len(operations) > 10:
        lines.append(f"... 还有 {len(operations) - 10} 条未展示。")
    return "\n".join(lines)


def _pending_operation_commands(operation_type: str) -> tuple[str, str]:
    if operation_type == "trade_attribution":
        return "/confirm attribution", "/cancel attribution"
    if operation_type == "assignment_reserve":
        return "/confirm assignment-reserve", "/cancel assignment-reserve"
    if operation_type.startswith("symbol_"):
        return "/confirm symbol", "/cancel symbol"
    if operation_type.startswith("upgrade_"):
        return "/confirm upgrade", "/cancel upgrade"
    if operation_type.startswith("monitor_run"):
        return "/confirm monitor-run", "/cancel monitor-run"
    return "/confirm trade", "/cancel trade"


def _pending_operation_label(operation_type: str) -> str:
    return {
        "trade_attribution": "成交策略归属",
        "assignment_reserve": "指派扣款预留",
        "manual_open": "交易开仓",
        "manual_close": "交易平仓",
        "manual_expiry": "期权到期失效",
        "symbol_add": "监控新增",
        "symbol_edit": "监控修改",
        "symbol_remove": "监控删除",
        "upgrade_now": "立即升级",
        "model_use": "模型切换",
        "monitor_run_now": "监控执行",
    }.get(operation_type, operation_type or "待确认操作")


def _render_symbol_config(data: dict[str, Any]) -> str:
    symbol = _value(data.get("canonical_symbol") or data.get("symbol"))
    if data.get("missing_reason") or data.get("found") is False:
        message = str(data.get("message") or "").strip()
        if message:
            return message
        reason = _value(data.get("missing_reason"))
        return f"{symbol or '该标的'} 当前配置不可确认：{reason}。"

    path = _value(data.get("path"))
    if path and "value" in data:
        return f"{symbol} {path} = {_format_config_value(data.get('value'))}。"

    strategy = _value(data.get("strategy"))
    strategy_config = data.get("strategy_config")
    if strategy and isinstance(strategy_config, dict):
        return f"{symbol} {strategy} 当前配置：{_format_config_mapping(strategy_config)}。"

    strategies = data.get("strategies")
    if isinstance(strategies, dict) and strategies:
        lines = [f"{symbol} 当前策略配置："]
        for name, cfg in strategies.items():
            if isinstance(cfg, dict):
                lines.append(f"- {name}: {_format_config_mapping(cfg)}")
        return "\n".join(lines)

    return f"{symbol} 当前没有可展示的策略配置。"


def _render_symbol_resolve(data: dict[str, Any]) -> str:
    raw = _value(data.get("raw_input") or data.get("symbol"))
    canonical = _value(data.get("canonical_symbol"))
    if not bool(data.get("resolved")) or canonical == "-":
        message = str(data.get("message") or "").strip()
        return message or f"无法识别标的：{raw}。"
    market = _value(data.get("market"))
    currency = _value(data.get("currency"))
    futu_code = _value(data.get("futu_code"))
    details = "，".join(item for item in (market, currency, futu_code) if item != "-")
    suffix = f"（{details}）" if details else ""
    if raw != "-" and raw != canonical:
        return f"{raw} -> {canonical}{suffix}。"
    return f"{canonical}{suffix}。"


def _render_candidate_filter_explain(data: dict[str, Any]) -> str:
    symbol = _value(data.get("canonical_symbol") or data.get("symbol"))
    raw = _value(data.get("raw_symbol"))
    trace_count = data.get("trace_count")
    try:
        count = int(trace_count)
    except Exception:
        count = 0

    lines: list[str] = []
    title_symbol = symbol if symbol != "-" else raw
    if count <= 0:
        lines.append(f"没有找到 {title_symbol} 的开仓候选快照记录，不能判断确定原因。")
    else:
        lines.append(f"{title_symbol} 开仓候选诊断：{count} 条快照记录。")
    if raw != "-" and symbol != "-" and raw != symbol:
        lines.append(f"输入已解析：{raw} -> {symbol}。")

    scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
    account = _value(scope.get("account") or data.get("account"))
    if account != "-":
        lines.append(f"扫描范围：account={account}；这里的 account 只表示扫描/运行范围，不是标的身份字段。")

    functions = [item for item in data.get("functions") or [] if isinstance(item, dict)]
    observed = [item for item in functions if str(item.get("status") or "") != "not_observed"]
    for item in observed[:8]:
        function_name = _value(item.get("function"))
        status = _value(item.get("status"))
        rejection_reasons = [reason for reason in item.get("rejection_reasons") or [] if isinstance(reason, dict)]
        reason_counts = item.get("rejection_reason_counts") if isinstance(item.get("rejection_reason_counts"), dict) else {}
        if not reason_counts:
            reason_counts = item.get("reason_counts") if isinstance(item.get("reason_counts"), dict) else {}
        labels = item.get("reason_labels") if isinstance(item.get("reason_labels"), dict) else {}
        reason_text = _format_rejection_reasons(rejection_reasons) or _format_reason_counts(reason_counts, labels=labels)
        line = f"- {function_name}: {status}"
        if reason_text:
            line += f"；拒绝原因 {reason_text}"
        event = _first_candidate_event(item)
        if event:
            line += f"；{event}"
        lines.append(line)
    if count > 0 and not observed:
        lines.append("已读取开仓候选快照，但没有观察到匹配的策略记录。")

    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    if (scope.get("function") in {"wheel_call", "wheel_put"}
            and source.get("authority") == "terminal_manifest_bound_wheel_candidate_snapshot"):
        lines.append("数据来源：OM Wheel 候选快照")
    else:
        lines.append("数据来源：OM sealed opening candidate snapshot")
    return "\n".join(lines)


def _format_rejection_reasons(reasons: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for reason in reasons:
        label = _value(reason.get("label") or reason.get("rule"))
        if label == "-":
            continue
        try:
            count = int(reason.get("count"))
        except Exception:
            count = 1
        parts.append(f"{label} x{count}")
    return "，".join(parts)


def _format_reason_counts(reason_counts: dict[str, Any], *, labels: dict[str, Any] | None = None) -> str:
    parts: list[str] = []
    for key, value in reason_counts.items():
        rule = _value(key)
        if rule == "-":
            continue
        label = _value((labels or {}).get(rule)) if labels else "-"
        if label == "-":
            label = rule
        try:
            count = int(value)
        except Exception:
            count = 1
        parts.append(f"{label} x{count}")
    return "，".join(parts)


def _first_candidate_event(item: dict[str, Any]) -> str:
    events = [event for event in item.get("events") or [] if isinstance(event, dict)]
    if not events:
        return ""
    event = events[0]
    metric = _value(event.get("metric_value"))
    threshold = _value(event.get("threshold"))
    message = _value(event.get("message"))
    rule_label = _value(event.get("rule_label"))
    details: list[str] = []
    if rule_label != "-":
        details.append(rule_label)
    if metric != "-" or threshold != "-":
        details.append(f"metric={metric}, threshold={threshold}")
    if message != "-":
        details.append(message)
    return "；".join(details)


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except Exception:
        return None


_BOT_COLLATERAL_UNAVAILABLE_LABELS = {
    "short_put_cash_secured_basis_missing": "担保计算依据缺失",
    "short_put_cash_secured_currency_missing": "担保币种缺失",
    "option_close_settlement_pending": "期权平仓待结算确认",
    "cash_secured_pending_exceeds_total": "待交收预留数据待核实",
    "duplicate_pending_lot_conflict": "待交收记录冲突",
}
_BOT_PENDING_REASON_LABELS = {
    "close_reason_pending": "平仓待结算确认",
    "awaiting_settlement_evidence": "平仓待结算确认",
    "option_close_settlement_pending": "平仓待结算确认",
    "settlement_evidence_deadline_elapsed": "已过复核门槛，待确认",
    "lifecycle_timing_policy_unavailable": "已过复核门槛，待确认",
    "terminal_evidence_partial": "部分交割证据待补齐",
}
_BOT_ORIGIN_MARKET_LABELS = {"US": "美股", "HK": "港股", "CN": "A股"}
_BOT_TIMEZONE_LABELS = {"America/New_York": "美东", "Asia/Hong_Kong": "香港", "Asia/Shanghai": "北京"}


def _bot_collateral_reason_cn(reason: Any) -> str:
    code = str(reason or "").strip().lower()
    if code.startswith("short_put_cash_secured_currency_unsupported:"):
        return "担保币种暂不支持"
    return _BOT_COLLATERAL_UNAVAILABLE_LABELS.get(code, "担保依据待核实")


def _bot_format_next_check(item: dict[str, Any]) -> str:
    if item.get("deadline_elapsed"):
        return "已过复核门槛，仍保守保留至确认"
    local_raw = item.get("next_check_at_local")
    if isinstance(local_raw, str) and local_raw.strip():
        try:
            dt_local = datetime.fromisoformat(local_raw.strip())
            tz_label = _BOT_TIMEZONE_LABELS.get(str(item.get("origin_market_timezone") or "").strip(), "")
            prefix = f"{tz_label} " if tz_label else ""
            return f"下次核查 {prefix}{dt_local.strftime('%m-%d %H:%M')}"
        except ValueError:
            pass
    return "待原市场交收确认"


def _bot_occupancy_lines(
    occupancy_by_ccy: dict[str, Any],
    pending_reservations: list[Any],
    *,
    include_unavailable: bool = True,
) -> list[str]:
    lines: list[str] = []
    for ccy, entry in sorted(occupancy_by_ccy.items()):
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "available":
            cash_v = _float_or_none(entry.get("cash_available"))
            confirmed_v = _float_or_none(entry.get("confirmed"))
            pending_v = _float_or_none(entry.get("pending_reserved_cap"))
            conservative_v = _float_or_none(entry.get("conservative_available"))
            lines.append(
                f"- {ccy}：现金 {_money(cash_v, ccy)}｜已确定占用 {_money(confirmed_v, ccy)}"
                f"｜待交收预留上限 {_money(pending_v, ccy)}｜保守可用下限 {_money(conservative_v, ccy)}"
            )
        elif include_unavailable:
            unavail_syms = entry.get("unavailable_symbols")
            if isinstance(unavail_syms, dict) and unavail_syms:
                detail = "、".join(
                    f"{sym}（{_bot_collateral_reason_cn(reason)}）"
                    for sym, reason in sorted(unavail_syms.items())
                )
            else:
                detail = _bot_collateral_reason_cn(entry.get("unavailable_reason"))
            lines.append(f"- {ccy}：暂不可评估（{detail}）")
    for raw in pending_reservations:
        if not isinstance(raw, dict):
            continue
        ccy = str(raw.get("currency") or "")
        sym = str(raw.get("symbol") or "相关标的")
        market_label = _BOT_ORIGIN_MARKET_LABELS.get(str(raw.get("origin_market") or "").upper(), "原市场")
        cap = _float_or_none(raw.get("reserved_cap"))
        if raw.get("deadline_elapsed"):
            lines.append(
                f"- 待交收预留：{sym}（{market_label}/{ccy}）上限 {_money(cap, ccy)}｜已过复核门槛，仍保守保留至确认"
            )
        else:
            reason_cn = _BOT_PENDING_REASON_LABELS.get(
                str(raw.get("reason") or "").strip().lower(), "交割归属待核实"
            )
            check_text = _bot_format_next_check(raw)
            lines.append(
                f"- 待交收预留：{sym}（{market_label}/{ccy}）上限 {_money(cap, ccy)}｜{reason_cn} · {check_text}"
            )
    return lines


def _render_cash_headroom(data: dict[str, Any], _tool_result: dict[str, Any]) -> str:
    account = _value(data.get("account"))
    account_prefix = "" if account == "-" else f"{account} 账户 "
    scope_status = str(data.get("cash_occupancy_scope_status") or "").strip().lower()
    occupancy_by_ccy = data.get("cash_occupancy_by_currency")
    occupancy_map = occupancy_by_ccy if isinstance(occupancy_by_ccy, dict) else {}
    pending_raw = data.get("pending_reservations")
    pending_list = pending_raw if isinstance(pending_raw, list) else []

    if scope_status == "partial" and occupancy_map:
        lines = [f"{account_prefix}部分币种资金占用与保守可用可核对，受影响币种暂不可评估。".strip()]
        lines.extend(_bot_occupancy_lines(occupancy_map, pending_list, include_unavailable=True))
        source = str(data.get("cash_source") or "").strip()
        if source:
            lines.append(f"- 现金口径：{source}")
        lines.append("按 OM 资金记录计算。")
        return "\n".join(lines)

    unavailable_reason = str(data.get("cash_secured_unavailable_reason") or "").strip()
    if data.get("cash_secured_usage_reliable") is False:
        reason = f"：{unavailable_reason}" if unavailable_reason else "。"
        return f"{account_prefix}CSP 担保金是否超过现金加货基暂时不能确认{reason}\n按 OM 资金记录计算。".strip()

    used = _float_or_none(data.get("cash_secured_used_cny"))
    available = _float_or_none(data.get("cash_available_total_cny"))
    if used is None or available is None:
        has_available_ccy = any(
            isinstance(entry, dict) and entry.get("status") == "available"
            for entry in occupancy_map.values()
        )
        if scope_status == "available" and has_available_ccy:
            lines = [f"{account_prefix}CNY 全币种折算暂不可用，以下按原币展示资金占用与保守可用下限。".strip()]
            lines.extend(_bot_occupancy_lines(occupancy_map, pending_list, include_unavailable=False))
            source = str(data.get("cash_source") or "").strip()
            if source:
                lines.append(f"- 现金口径：{source}")
            lines.append("按 OM 资金记录计算。")
            return "\n".join(lines)
        return (
            f"{account_prefix}CSP 担保金是否超过现金加货基暂时不能确认：缺少 CNY 折算后的担保金或现金类资产。\n"
            "按 OM 资金记录计算。"
        ).strip()

    free = _float_or_none(data.get("cash_free_total_cny"))
    if free is None:
        free = available - used
    exceeds = used > available
    conclusion = "已经超过" if exceeds else "没有超过"
    gap_label = "缺口" if exceeds else "余量"
    gap_value = abs(free)
    lines = [f"{account_prefix}CSP 担保金{conclusion}账户现有现金加货基。".strip()]
    lines.append(f"- CSP 已占用担保金：{_money(used, 'CNY')}")
    lines.append(f"- 现金加货基（全币种折算）：{_money(available, 'CNY')}")
    lines.append(f"- {gap_label}：{_money(gap_value, 'CNY')}")
    by_ccy = data.get("cash_secured_total_by_ccy")
    if isinstance(by_ccy, dict) and by_ccy:
        lines.append(f"- 担保金原币合计：{_format_ccy_amounts(by_ccy)}")
    if pending_list and occupancy_map:
        lines.extend(_bot_occupancy_lines(occupancy_map, pending_list, include_unavailable=False))
    source = str(data.get("cash_source") or "").strip()
    if source:
        lines.append(f"- 现金口径：{source}")
    lines.append("按 OM 资金记录计算。")
    return "\n".join(lines)


def _format_config_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _format_config_mapping(value: dict[str, Any]) -> str:
    if not value:
        return "{}"
    parts = [f"{key}={_format_config_value(item)}" for key, item in value.items() if isinstance(item, (str, int, float, bool)) or item is None]
    if not parts:
        return "{...}"
    return ", ".join(parts)


def _evaluation_metric(value: dict, fmt: str = "+,.6f") -> str:
    if value.get("value") is None:
        reasons = value.get("missing_reasons") or [value.get("reason_code") or value.get("status", "-")]
        return " / ".join(str(code) for code in reasons)
    rendered = format(to_decimal(value["value"]), fmt)
    return rendered.rstrip("0").rstrip(".") if fmt.endswith("6f") else rendered


def _evaluation_earnings(row: dict) -> str:
    if row["net_pnl"]["value"] is not None:
        return "策略净损益 " + _evaluation_metric(row["net_pnl"])
    parts = ["已核小计 " + _evaluation_metric(row["verified_subtotal"])]
    if row["pending_amount"]["value"] is not None:
        parts.append("待核 " + _evaluation_metric(row["pending_amount"]))
    parts.append("策略净损益 " + _evaluation_metric(row["net_pnl"]))
    return " · ".join(parts)


_BEHAVIOR_NAMES = {"sell_put": "卖 Put", "sell_call": "卖 Call", "buy_put": "买 Put", "buy_call": "买 Call"}
_COLLATERAL_NAMES = {"sufficient": "足额", "insufficient_observed": "观测不足", "unknown": "未知", "not_applicable": "不适用"}


def _behavior_line(row, title):
    complete = row.get("net_pnl", {}).get("value") is not None
    amount = row["net_pnl"] if complete else row["known_subtotal"]
    result = _evaluation_metric(amount) if amount.get("value") is not None else "缺证"
    label = "期间损益" if complete else "已知小计"
    remaining = "待核" if row["open_contracts"] is None else f"{row['open_contracts']} 张"
    line = f"{title} · {row['lots']} 批 {row['contracts']} 张 · 未平 {remaining} · {label} {result}"
    if row["missing_lots"]:
        line += f" · 缺项 {row['missing_lots']} 批"
    if row.get("missing_sources"):
        line += f" · 缺金额 {row['missing_sources']}/{row['sources']} 条"
    if row.get("unverified_execution_lots"):
        line += f" · 成交分配待核 {row['unverified_execution_lots']} 批"
    return line


def _opening_labels(period):
    current_year = period.get("kind") == "ytd" and "snapshot_status" in period
    return {"overall": "今年整体表现" if current_year else "本期整体表现",
            "new": "今年新开交易" if current_year else "本期新开交易",
            "carry_in": "往年带入交易" if current_year else "期前带入交易", "unlinked": "无法挂接"}


def _opening_lines(row, period):
    labels = _opening_labels(period)
    lines = []
    for group, part in row.get("by_opening", {}).items():
        if group == "unlinked":
            withheld = part["withheld_amount"]
            amount = " " + _evaluation_metric(withheld) if withheld.get("value") is not None else ""
            lines.append(f"无法挂接 · {part['sources']} 条{amount} · 未计入")
        elif not part["sources"] and not part.get("lots"):
            lines.append(f"{labels[group]} · 无相关记录")
        else:
            lines.append(_behavior_line(part, labels[group]))
    return lines


def _observed_range(row):
    if row.get("first_observed_at_ms") is None:
        return ""
    start, end = (datetime.fromtimestamp(row[k] / 1000, ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
                  for k in ("first_observed_at_ms", "last_observed_at_ms"))
    return " · 观测 " + (start if start == end else f"{start} 至 {end}")


def _quality_lines(quality):
    counts = (f"完整周期 {quality['closed_n']} · 未结束 {quality['open_n']} · 待核 {quality['pending_n']} 个周期")
    if "completed_win_rate" not in quality:
        return [counts]

    def ratio(key):
        item = quality[key]
        wins, count = item["numerator"], item["denominator"]
        value = format(to_decimal(wins) / count, ".2%") if count else "不可算"
        return f"{value}（{wins}/{count}）"

    scope = "已核 CSP/CC" + (" · 仅可核样本" if quality["sample_only"] else "")
    if quality["pending_attribution_lots"]:
        scope += f" · 归属待核 {quality['pending_attribution_lots']} 批"
    if quality["historical_unresolved_n"]:
        scope += f" · 历史待核 {quality['historical_unresolved_n']} 个周期"
    change = quality["open_impact_pp"]
    delta = _evaluation_metric(change, "+.2f") + " 个百分点" if change["value"] is not None else "不可算"
    impact = "未平仓影响 " + delta
    uncertain = quality.get("holding_pending_n", 0)
    if quality["open_pending_n"] or uncertain:
        impact = f"未平仓影响待核（可核样本差 {delta}）"
    if uncertain:
        scope += f" · 持仓状态待核 {uncertain}"
    return [scope, f"已完成交易胜率 {ratio('completed_win_rate')} · 已完成打平 {quality['breakeven_n']}",
            f"当前盈利交易占比 {ratio('current_profit_share')}", impact,
            f"未平仓 · 盈利 {quality['open_wins']} · 亏损 {quality['open_losses']} · "
            f"打平 {quality['open_breakeven_n']} · 待核 {quality['open_pending_n']}", counts]


_LEG_NAMES = {"csp": "CSP", "cc": "CC", "long_call": "Long Call", "long_put": "Long Put"}


def _strategy_amount(name, item):
    if item.get("net_pnl", {}).get("value") is not None:
        return name + " " + _evaluation_metric(item["net_pnl"])
    if item["verified_subtotal"]["value"] is not None:
        return name + " 已核小计 " + _evaluation_metric(item["verified_subtotal"])
    return name + " 缺证"


def _leg_amounts(item):
    return " · ".join(_strategy_amount(_LEG_NAMES[leg["leg"]], leg) for leg in item.get("legs", ()))


_POOL_GAPS = {
    "pool_history_missing": "缺划拨记录", "pool_account_coverage_missing": "划拨账户范围未覆盖",
    "pool_physical_account_unverified": "实物账户未核实", "pool_history_scope_mismatch": "划拨范围不符",
    "pool_history_conflict": "划拨来源冲突", "pool_history_withdrawn_or_unverified": "划拨凭证未核实或已撤回",
    "pool_balance_at_cutoff_missing": "缺切点余额", "pool_active_price_missing": "缺主动股切点估值",
    "pool_active_inventory_conflict": "主动持股份额不符", "pool_monitor_history_missing": "缺监控生效记录",
    "pool_cash_basis_unverified": "现金与冻结范围待核", "pool_cash_components_conflict": "现金分项不符",
    "pool_stock_payment_missing": "缺买卖实收实付", "pool_delivery_allocation_unverified": "交付批次待核",
    "pool_equity_bridge_mismatch": "划拨净权益与策略损益未对上", "pool_nonpositive_principal": "分段本金非正",
    "strategy_ownership_pending": "策略归属待核", "strategy_daily_calendar_unproven": "缺日界凭证",
    "stock_inventory_baseline_missing": "缺库存凭证", "pool_deliverable_basis_unverified": "可交付数量待核",
    "pool_evidence_invalid": "划拨凭证待核", "pool_revision_unverified": "划拨修订待核",
    "pool_source_conflict": "资金来源重复或冲突", "pool_source_unverified": "缺原始资金凭证",
    "pool_allocation_unverified": "划拨范围待核", "pool_strategy_scope_unverified": "资金与策略范围不符",
    "pool_strategy_exclusion_conflict": "策略排除证明与划拨冲突", "pool_strategy_sources_mismatch": "分段与期间损益来源不符",
    "pool_strategy_ledger_coverage_missing": "缺策略交易覆盖证明", "pool_strategy_pnl_incomplete": "策略净损益缺证",
    "pool_cash_coverage_missing": "缺划拨现金覆盖证明", "pool_cash_unverified": "划拨现金待核",
    "pool_frozen_unverified": "冻结金额待核", "pool_allocated_equity_conflict": "划拨净权益分项不符",
    "pool_movements_coverage_missing": "缺资金进出覆盖证明", "pool_movement_unverified": "资金进出待核",
    "pool_balances_unverified": "缺划拨余额凭证", "pool_balance_conflict": "切点余额冲突",
    "pool_balance_time_unverified": "余额时点待核", "pool_future_balance_unusable": "缺请求截止前的可靠余额",
    "pool_unsettled_overlap_unverified": "未结项可能与现金或持仓重叠", "pool_unsettled_unverified": "未结项净额待核",
    "pool_flow_time_unverified": "划拨时点待核", "pool_flow_outside_window": "划拨不在本期",
    "pool_simultaneous_flow_order_unverified": "同刻划拨与交易先后待核", "pool_simultaneous_flow_unverified": "同刻划拨批次待核",
    "pool_simultaneous_membership_unverified": "同刻监控与持股变化先后待核", "pool_transfer_source_unverified": "缺外部划拨来源",
    "pool_cash_movement_unverified": "进出池金额待核", "pool_cash_movement_mismatch": "进出池金额与实收实付不符",
    "pool_cash_time_outside_window": "收付时点在本期外", "pool_income_time_missing": "缺收支时点",
    "pool_monitoring_coverage_missing": "缺监控历史覆盖证明", "pool_monitor_history_unverified": "监控生效时间待核",
    "pool_monitor_allocation_unverified": "监控变化涉及份额待核", "pool_monitored_shares_incomplete": "监控标的未全量划拨",
    "pool_stock_positions_coverage_missing": "缺库存覆盖证明", "pool_active_inventory_missing": "缺主动股库存",
    "pool_active_origin_unverified": "主动股来源待核", "pool_stock_identity_unverified": "股票标的待核",
    "pool_stock_source_unverified": "主动交易来源待核", "pool_stock_allocation_unverified": "主动交易份额待核",
    "pool_inventory_overlap": "主动股与接股重叠", "pool_custody_inventory_conflict": "持仓快照与批次股数不符",
    "pool_inventory_projection_missing": "缺接股批次", "pool_cutoff_position_conflict": "切点持仓衔接不符",
    "pool_actual_stock_fee_missing": "缺主动交易实费", "pool_split_fee_unverified": "分批费用待核",
    "pool_stock_price_conflict": "股票估值冲突", "pool_daily_calendar_conflict": "日界不一致",
    "pool_delivery_overlap": "交付与股票成交重叠", "pool_delivery_cash_unverified": "交付收付待核",
    "pool_delivery_time_unverified": "交付时点待核", "pool_call_release_unverified": "备兑释放时点待核",
    "pool_dedicated_lock_unverified": "缺专属锁量证明", "pool_coverage_evidence_invalid": "备兑凭证待核",
    "pool_coverage_stock_mismatch": "备兑批次与持仓不符", "pool_coverage_terms_conflict": "备兑交付条款冲突",
    "book_mark_at_cutoff_missing": "缺切点估值", "stock_dividend_completeness_unproven": "缺股息覆盖证明",
}


def _allocation_metric(value, fmt=".2%"):
    return " / ".join(_POOL_GAPS.get(reason, reason) for reason in _evaluation_metric(value, fmt).split(" / "))


def _capital_line(row):
    def stamp(key):
        return datetime.fromtimestamp(row[key] / 1000, ZoneInfo("Asia/Shanghai")).isoformat(timespec="milliseconds")

    def amount(key, fmt="+,.6f"):
        return _evaluation_metric({"value": row[key]}, fmt)

    kind = row["kind"]
    if kind == "allocation":
        text = "划拨资金收益率 " + _allocation_metric(row["allocated_return"])
        if row["allocated_return"]["value"] is not None:
            text += (f" · {row['accounts_n']} 户 · 期初 {amount('opening_equity', ',.6f')} · 期末 {amount('closing_equity', ',.6f')}"
                     f" · 净划拨 {amount('net_flow')} · 剔除主动股 {amount('excluded_active_pnl')}"
                     f" · 策略净损益 {amount('strategy_pnl')} · {row['segments']} 段"
                     f" · 可核日数 {_allocation_metric(row['derived_days'], ',.6f')}")
        return text
    if kind == "balance":
        return (f"{stamp('at_ms')} · 划拨现金 {amount('allocated_cash')} · 期权 {amount('option_value')}"
                f" · 接股 {amount('assigned_value')} · 主动股 {amount('active_value')}"
                f" · 在途 {amount('net_unsettled')} · 划拨净权益 {amount('allocated_equity')}")
    if kind == "movement":
        label = {"active_buy": "主动买入", "active_sell": "主动卖出", "transfer": "现金划拨",
                 "monitor_on": "开启监控", "monitor_off": "关闭监控"}[row["movement"]]
        return (f"{stamp('at_ms')} · {label} · 净划拨 {amount('net_flow')} · 池内收付 {amount('internal_cash')}")
    if kind == "shares":
        enabled = {True: "开启", False: "关闭", None: "待核"}[row["monitor_enabled"]]
        available = "可新增备兑股数" if row["monitor_enabled"] else "未锁可交付股数"
        return (f"监控{enabled} · 主动股已划拨 {row['allocated_active_shares']}/{row['active_shares']}"
                f" · 接股 {row['assigned_shares']} · 已锁 {_allocation_metric(row['locked_shares'], ',.6f')}"
                f" · {available} {_allocation_metric(row['unlocked_deliverable_shares'], ',.6f')}")
    span = f"{stamp('start_at_ms')} 至 {stamp('end_at_ms')}"
    if kind == "day":
        return f"{span} · 策略净损益 {amount('strategy_pnl')} · 划拨日收益率 {amount('daily_return', '+.4%')}"
    return (f"{span} · 本金 {amount('principal', ',.6f')} · 策略净损益 {amount('strategy_pnl')}"
            f" · 分段收益率 {amount('segment_return', '+.4%')}")


def _render_evaluation(data: dict[str, Any]) -> str:
    period = data["period"]
    view = data["detail"]["view"]
    dates = (f"{period['requested_start_date']} 至 {period['requested_end_date']}"
             if period.get("requested_start_date") else
             f"{period['start_at_ms']}–{period['end_at_ms']} {period['event_inclusion']}")
    scope_hint = "、".join(data.get("scope", {}).get("accounts") or ())
    lines = [f"期权表现 · {period['kind'].upper()} · {dates}" + (f" · {scope_hint}" if scope_hint else "")]
    unavailable = period.get("snapshot_status") == "unavailable"
    cutoff = period.get("requested_end_at_ms" if unavailable else "valuation_end_at_ms")
    if cutoff is not None:
        at = datetime.fromtimestamp(cutoff / 1000, ZoneInfo("Asia/Shanghai"))
        timestamp = at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        boundary = "事件后" if period.get("balance_boundary") == "after_events" else "事件前"
        label = "持仓估值截至" if period.get("snapshot_status") == "matched" else "估值端点"
        lines.append(f"请求截至 {timestamp} 北京时间" if unavailable else f"{label} {timestamp} 北京时间 · {boundary}")
    if unavailable:
        lines.append("缺少可靠的共同持仓快照，按请求区间列示可核项")
    if view != "overview":
        rows = data.get("rows", data["detail"].get("rows", []))
        lines.append(f"{view} · {len(rows)}/{data['detail']['count']}")
        for gap in data["detail"].get("metric_gaps", []):
            lines.append(f"{gap['currency']} {gap['indicator']} · {' / '.join(gap['reasons'])}")
        for row in rows:
            scope = " ".join(str(row[k]) for k in ("currency", "account", "broker", "symbol") if row.get(k))
            strategy = str(row.get("group_strategy") or row.get("strategy") or "").upper()
            if row.get("leg") in _LEG_NAMES:
                strategy += " " + _LEG_NAMES[row["leg"]]
            elif row.get("strategy") in _LEG_NAMES:
                strategy = _LEG_NAMES[row["strategy"]]
            part = data.get("row_page")
            if view == "behavior":
                lines.append(_behavior_line(row, scope + " " + _BEHAVIOR_NAMES.get(row["behavior"], "待核行为")))
                lines.extend(_opening_lines(row, period))
                names = {"option": "期权", "stock": "接股", "dividend": "股息", "other_net_income": "其他"}
                lines.append(" · ".join(names[k] + " " + (_evaluation_metric(v["known_subtotal"])
                    if v["known_subtotal"]["value"] is not None else "缺证") for k, v in row["components"].items()))
                continue
            if view == "capital":
                lines.append(f"{scope} · " + _capital_line(row))
                continue
            if view == "collateral":
                name = _BEHAVIOR_NAMES.get(row["behavior"], "待核行为")
                lines.append(f"{scope} {name} · 开仓 {_COLLATERAL_NAMES[row['opening']]} · "
                             f"存续 {_COLLATERAL_NAMES[row['lifetime']]}" + _observed_range(row))
                continue
            span = f"{part['field']} {part['offset'] + 1}–{part['end_exclusive']}/{part['total']}" if part else ""
            if part and "value" not in row and "closed_cycle_pnl" not in row:
                amount = span
            elif "earnings" in row:
                amount = _evaluation_earnings(row["earnings"])
                if row.get("legs"):
                    amount += "（" + _leg_amounts(row) + "）"
            elif "closed_cycle_pnl" in row:
                amount = row["status"]
                if amount == "open" and "current_cycle_pnl" in row:
                    amount += " " + _evaluation_metric(row["current_cycle_pnl"])
                elif amount != "open":
                    amount += " " + _evaluation_metric(row["closed_cycle_pnl"])
                if span:
                    amount += " · " + span
            else:
                amount = " ".join((str(row.get("source_kind", "")), row["attribution"], _evaluation_metric(row["value"])))
                amount += " " + " / ".join(row.get("attribution_reasons", []))
            label = _BEHAVIOR_NAMES.get(row.get("behavior"))
            if row.get("opening_group"):
                amount += " · " + _opening_labels(period)[row["opening_group"]]
            for endpoint in row.get("missing_price_at", ()):
                amount += " · " + ("缺期初价" if endpoint == "opening" else "缺期末价")
            lines.append(f"{scope} {strategy} · " + (f"{label} · " if label else "") + amount)
            if row.get("trade_quality"):
                lines.extend(_quality_lines(row["trade_quality"]))
        return "\n".join(lines)
    if data.get("pagination"):
        lines.append(f"{len(data['homepage'])}/{data['pagination']['matched_count']}")
    if not data["homepage"] and not data.get("pagination"):
        lines.append(_evaluation_metric(data["quality"]["strategy_coverage"]))
    for row in data["homepage"]:
        behavior = row["behavior"]
        lines.append(_behavior_line(behavior, row["currency"] + " · " + _opening_labels(period)["overall"] + " · 交易行为"))
        lines.extend(_opening_lines(behavior, period))
        for item in behavior["by_behavior"]:
            lines.append(_behavior_line(item, _BEHAVIOR_NAMES.get(item["behavior"], "待核行为")))
        if behavior.get("estimated_stock_sale_fees"):
            lines.append("卖股估费 " + _evaluation_metric(behavior["estimated_stock_sale_fees"], ",.6f") + " · 未计入")
        collateral = row["risk"]["collateral"]
        lines.append("担保批数 · 原币现款或可交付股票" + _observed_range(collateral))
        for phase, key in (("开仓", "opening"), ("存续", "lifetime")):
            lines.append(phase + " · " + " · ".join(f"{label} {collateral[key][code]}" for code, label in _COLLATERAL_NAMES.items()))
        lines.append("策略归属 · 与行为不累加")
        lines.append(f"开仓方向 {behavior['classified_lots']} 批 {behavior['classified_contracts']} 张 · "
                     f"原凭证 {behavior['documented_lots']} 批 {behavior['documented_contracts']} 张 · "
                     f"配对待核 {behavior['disputed_pair_lots']} 批")
        earnings = row["earnings"]
        lines.append(f"{row['currency']} · {_evaluation_earnings(earnings)}")
        if row["currency"] != "CNY" and earnings["net_pnl_cny"]["value"] is not None:
            lines.append("CNY · " + _evaluation_metric(earnings["net_pnl_cny"]))
        parts = []
        for item in sorted(row["by_strategy"], key=lambda r: r["strategy"] != "csp"):
            part = _strategy_amount(_LEG_NAMES.get(item["strategy"], item["strategy"].upper()), item)
            parts.append(part)
        if parts:
            lines.append(" · ".join(parts))
        for group in row.get("by_group", ()):
            lines.append("组合 · 不累加 · " + _strategy_amount(group["strategy"].upper(), group)
                         + "（" + _leg_amounts(group) + "）")
        capital = row["capital_efficiency"]
        for label, prefix in (("全区间", "full"), ("持仓期", "holding")):
            avg = capital[prefix + "_period_average"]
            line = label + "平均占用 " + _evaluation_metric(avg, ",.6f")
            if avg["value"] is not None:
                line += " · 收益率 " + _evaluation_metric(capital[prefix + "_period_return"], ".2%")
            if prefix == "holding" and capital.get("holding_days") is not None:
                line += f"（{capital['holding_days']}/{capital['elapsed_days']} 天）"
            lines.append(line)
        if "allocated_return" in capital:
            lines.append("划拨资金收益率 " + _allocation_metric(capital["allocated_return"]))
        ratio = row["risk"]["sharpe"]
        sharpe = "策略夏普 " + _evaluation_metric(ratio, ".3f")
        if ratio.get("series_source") == "derived_strategy_pool":
            sharpe += " · 按划拨日收益"
        if ratio.get("return_method"):
            sharpe += f" · {ratio['return_method']} · n={ratio['sample_n']}"
        if ratio.get("return_method") and ratio.get("annualization_trading_days"):
            sharpe += f" · 按 {ratio['annualization_trading_days']} 交易日年化"
        lines.append(sharpe)
        lines.extend(_quality_lines(row["trade_quality"]))
    return "\n".join(lines)


def _render_v5_money_aggregate(value: Any) -> str:
    block = _dict(value)
    if not block:
        return "暂不可用"
    by_currency = _dict(block.get("by_currency"))
    parts: list[str] = []
    for ccy, raw in sorted(by_currency.items()):
        cell = _dict(raw)
        amount = _float_or_none(cell.get("amount"))
        if amount is not None and cell.get("status") != "incomplete":
            parts.append(f"{str(ccy).upper()} {amount:,.2f}")
        else:
            parts.append(f"{str(ccy).upper()} -（证据不完整）")
    cny = _dict(block.get("cny_total"))
    if cny:
        cny_amt = _float_or_none(cny.get("amount"))
        if cny_amt is not None and cny.get("status") != "incomplete":
            parts.append(f"折合 CNY ¥{cny_amt:,.2f}")
        elif cny.get("status") == "incomplete":
            parts.append("折合 CNY -（证据不完整）")
    return "；".join(parts) if parts else "-"


def _render_v5_opening_cohort(data: dict[str, Any]) -> str:
    meta = _dict(data.get("metadata"))
    lifecycle = _dict(data.get("lifecycle"))
    cashflow = _dict(data.get("cohort_cashflow"))
    income = _dict(data.get("cohort_income"))
    quality = _dict(data.get("quality"))
    accounts = [str(item).strip() for item in _list(meta.get("accounts")) if str(item).strip()]
    scope_label = "、".join(accounts) if accounts else "全部账户"
    opening_range = f"{meta.get('opening_start') or '-'} 至 {meta.get('opening_end') or '-'}"
    obs_date = str(meta.get("observation_date") or "-")
    completion = _float_or_none(lifecycle.get("completion_rate"))
    completion_text = f"{completion * 100:.1f}%" if completion is not None else "-"
    lines = [
        f"开仓批次绩效（{scope_label}，开仓区间 {opening_range}，观察截止 {obs_date}）：",
        f"- 批次完成率：{completion_text}（{lifecycle.get('lifecycle_status') or '-'}，已终结 {lifecycle.get('terminated_contracts', 0)}/{lifecycle.get('opened_contracts', 0)} 张）",
        f"- 累计净现金流：{_render_v5_money_aggregate(cashflow.get('cumulative_net_cashflow'))}",
        f"- 已实现净收益：{_render_v5_money_aggregate(income.get('realized_net_income'))}",
        f"- 未终结净现金流：{_render_v5_money_aggregate(income.get('remaining_net_cashflow'))}",
        f"- 最终净收益：{_render_v5_money_aggregate(income.get('final_net_income')) if income.get('final_net_income') is not None else '暂不可用'}",
    ]
    missing = [str(item) for item in _list(quality.get("missing")) if str(item)]
    if missing:
        lines.append("证据缺口：" + "；".join(missing[:6]))
    lines.append("口径：开仓批次绩效仅统计期权部分，不含接股本金、股票卖出款、股息及接股后股票损益。")
    return "\n".join(lines)


def _render_option_performance(data: dict[str, Any]) -> str:
    if data.get("basis") == "evaluation":
        return _render_evaluation(data)
    if data.get("schema_version") == "option_performance.report.v5" and data.get("basis") == "opening_cohort":
        return _render_v5_opening_cohort(data)
    period = _dict(data.get("period"))
    scope = _dict(data.get("scope"))
    quality = _dict(data.get("quality"))
    accounts = [str(item).strip() for item in _list(scope.get("accounts")) if str(item).strip()]
    brokers = [str(item).strip() for item in _list(scope.get("brokers")) if str(item).strip()]
    scope_label = "、".join(accounts) if accounts else "全部账户"
    if brokers:
        scope_label += f"；broker {'、'.join(brokers)}"
    period_kind = str(period.get("kind") or "-").strip()
    period_kind_label = {"mtd": "MTD", "ytd": "YTD"}.get(period_kind, period_kind)
    period_label = f"{period.get('start_date') or '-'} 至 {period.get('as_of_date') or '-'}"
    basis = data.get("basis", "opening_cohort")
    lines = [f"期权收益统计完成（{scope_label}，{period_kind_label}，{period_label}）："]
    if basis == "cashflow":
        lines.append(f"- 期间期权净现金流：{_canonical_cashflow_text(data.get('period_option_net_cashflow'), period=True)}")
    elif basis == "terminated":
        label = {"mtd": "本月", "ytd": "本年"}.get(period_kind, "所选期间") + "已终结期权净收益"
        lines.append(f"- {label}：{_canonical_cashflow_text(data.get('terminated_option_net_income'), income=True)}")
    else:
        if "basis" not in data:
            lines.append(f"- 期间期权净现金流：{_canonical_cashflow_text(data.get('period_option_net_cashflow'), period=True)}")
        lines.append(f"- 开仓批次期权现金结果：{_canonical_cashflow_text(data.get('option_net_cashflow'))}")
    if basis != "cashflow":
        lines.extend([
            f"- 卖方胜率：{_canonical_win_rate_text(data.get('sell_option_win_rate'))}",
            *_canonical_cash_distribution_lines(
                data.get("sell_option_cash_distribution"),
                label="卖方期权现金盈亏分布",
            ),
            f"- 买方胜率：{_canonical_win_rate_text(data.get('buy_option_win_rate'))}",
            *_canonical_cash_distribution_lines(
                data.get("buy_option_cash_distribution"),
                label="买方期权现金盈亏分布",
            ),
            f"- 期权收益率：{_canonical_option_return_text(data.get('option_return'))}",
            f"- 日均占用：{_canonical_daily_capital_text(data.get('daily_occupied_capital'))}",
        ])
    statistical_cutoff = _dict(data.get("freshness")).get("as_of")
    if statistical_cutoff:
        lines.insert(1, f"统计截止：{statistical_cutoff}（非手续费同步时间）")
    missing = [str(item) for item in _list(quality.get("missing")) if str(item)]
    if missing:
        lines.append("缺失证据：" + "；".join(missing[:6]))
    if basis == "terminated":
        lines.append("口径：按期间内实际平仓、到期、指派或行权的份额统计，计入对应开仓收支和实际期权费用；不含股票交割及后续股票盈亏。")
        lines.append("收益率计时：按开仓至实际终结时间，至少计 1 天。")
    elif basis == "cashflow":
        lines.append("对账口径：按期间内现金事件有效时间统计；包含跨期持仓的收付，不代表已终结收益。")
    else:
        lines.append("收益率计时：已终止部分按开仓至实际终止时间，未平仓部分按开仓至到期日结束，均至少计 1 天；未平仓收益率按持有至到期估算。")
        lines.append("口径：期间现金按现金事件有效时间统计，成交附带费用沿用成交时间；费用更正追溯原期间。开仓批次现金结果、胜率和收益率保留原口径，与期间现金不可相加；不提供 option PnL。")
    if basis != "cashflow":
        lines.append("日均占用：按统计期内实际未了结时间加权，含跨期持仓、不计未来时间；不是收益率分母。")
    return "\n".join(lines)


def _canonical_cash_distribution_lines(value: Any, *, label: str) -> list[str]:
    dist = _dict(value)
    if not dist:
        return []
    status = str(dist.get("status") or "").strip().lower()
    if status == "not_applicable":
        return []
    by_ccy = _dict(dist.get("by_currency"))
    if not by_ccy:
        return []
    parts: list[str] = []
    for ccy in sorted(by_ccy):
        item = _dict(by_ccy[ccy])
        item_status = str(item.get("status") or "").strip().lower()
        if item_status == "not_applicable":
            continue
        lot_count = item.get("lot_count", 0)
        avg_win = item.get("avg_win_per_contract")
        avg_loss = item.get("avg_loss_per_contract")
        payoff = item.get("payoff_ratio")
        max_loss = item.get("max_single_loss")
        seg = [f"{ccy}({lot_count}笔)"]
        if payoff is not None:
            seg.append(f"盈亏比 {payoff}")
        if avg_win is not None:
            seg.append(f"均盈 {avg_win}/张")
        if avg_loss is not None:
            seg.append(f"均亏 {avg_loss}/张")
        if max_loss is not None:
            seg.append(f"最大单笔亏损 {max_loss}")
        elif item_status == "partial":
            seg.append("亏损证据不完整（partial）")
        elif item.get("zero_losses_confirmed") is True:
            seg.append("样本期已确认零现金亏损")
        parts.append(" · ".join(seg))
    if not parts:
        return []
    disclaimer = str(dist.get("disclaimer") or "以上为期权现金盈亏分布，不含指派后正股持有损益")
    return [f"- {label}：{'；'.join(parts)}（{disclaimer}）"]


def _canonical_cashflow_text(value: Any, *, period: bool = False, income: bool = False) -> str:
    cashflow = _dict(value)
    if period and not cashflow:
        return "不可用（服务未提供期间现金指标）"
    by_currency = _dict(cashflow.get("by_currency"))
    parts: list[str] = []
    for currency, raw in sorted(by_currency.items()):
        components = _dict(raw)
        if income:
            components = {"total": components}
        component_text = []
        labels = (("total", "合计"), ("gross", "成交现金"), ("fees", "费用现金")) if period else (
            ("total", "合计"), ("open", "未终止"), ("terminated", "已终止"))
        if income:
            labels = (("total", "合计"),)
        for key, label in labels:
            metric = _dict(components.get(key))
            amount = _float_or_none(metric.get("amount"))
            text = f"{label} {amount:,.2f}" if amount is not None else f"{label} -"
            if (period or income) and metric.get("status") == "partial":
                text = f"{label} -（证据不完整）"
            if amount is None and metric.get("status") == "partial" and any(
                reason in {"actual_fee_missing", "fee_estimated", "fee_missing", "exercise_fee_missing"}
                for reason in _list(metric.get("missing"))
            ):
                text = f"{label} -（实际手续费尚未确认，原因待核）"
            component_text.append(text)
        parts.append(f"{str(currency).upper()} " + "，".join(component_text))
    cny_total = _dict(cashflow.get("cny_total"))
    if cny_total:
        amount = _float_or_none(cny_total.get("amount"))
        status = str(cny_total.get("status") or "").strip()
        if period and status == "partial":
            parts.append("折合 CNY 合计 -（证据不完整）")
        elif amount is not None:
            parts.append(f"折合 CNY 合计 ¥{amount:,.2f}")
        elif status == "partial":
            parts.append("折合 CNY 合计 -（证据不完整）")
    if period and (cashflow.get("fee_mode") == "simulated" or cashflow.get("status") == "estimated"):
        parts.append("模拟费用口径，非实际费用结果")
    if period and cashflow.get("missing"):
        parts.append("缺失证据：" + "；".join(str(item) for item in _list(cashflow["missing"])[:6]))
    return "；".join(parts) if parts else "-"


def _canonical_daily_capital_text(value: Any) -> str:
    by_currency = _dict(_dict(value).get("by_currency"))
    parts: list[str] = []
    for currency, raw in sorted(by_currency.items()):
        metric = _dict(raw)
        amount = _float_or_none(metric.get("amount"))
        if metric.get("status") == "partial":
            text = "-（证据不完整）"
        else:
            text = f"{amount:,.2f}" if amount is not None else "-"
        parts.append(f"{str(currency).upper()} {text}")
    return "；".join(parts) if parts else "-"


def _canonical_win_rate_text(value: Any) -> str:
    metric = _dict(value)
    rate = _float_or_none(metric.get("rate"))
    winning = metric.get("winning_contracts", 0)
    eligible = metric.get("eligible_contracts", 0)
    status = str(metric.get("status") or "").strip()
    rate_text = f"{rate * 100:.2f}%" if rate is not None else "-"
    suffix = "（不适用）" if status == "not_applicable" else ("（证据不完整）" if status == "partial" else "")
    return f"{rate_text}（{winning}/{eligible} 张）{suffix}"


def _canonical_option_return_text(value: Any) -> str:
    by_currency = _dict(_dict(value).get("by_currency"))
    parts: list[str] = []
    for currency, raw in sorted(by_currency.items()):
        metric = _dict(raw)
        rate = _float_or_none(metric.get("rate"))
        annualized_rate = _float_or_none(metric.get("annualized_rate"))
        status = str(metric.get("status") or "").strip()
        period_text = f"{rate * 100:.2f}%" if rate is not None else "-"
        annualized_text = f"{annualized_rate * 100:.2f}%" if annualized_rate is not None else "-"
        text = f"期间 {period_text}，年化 {annualized_text}"
        if status == "partial":
            text += "（证据不完整）"
        elif status == "not_applicable":
            text += "（不适用）"
        parts.append(f"{str(currency).upper()} {text}")
    return " / ".join(parts) if parts else "-"


def _format_ccy_amounts(values: dict[str, Any]) -> str:
    parts: list[str] = []
    for currency, amount in sorted(values.items()):
        try:
            parts.append(f"{str(currency).upper()} {float(amount):,.0f}")
        except Exception:
            continue
    return " + ".join(parts) if parts else "-"


def _pct(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value) * 100:.2f}%"
    except Exception:
        return "-"


def _render_positions(data: dict[str, Any]) -> str:
    rows = data.get("rows")
    if not isinstance(rows, list):
        rows = data.get("positions")
    if not isinstance(rows, list):
        return "持仓查询完成。"
    filters = _dict(data.get("filters"))
    query = _dict(filters.get("query"))
    account = _value(query.get("account") if query else filters.get("account"))
    account_label = "全部账户" if account == "-" else account
    status = _value(query.get("status") if query else filters.get("status") or "open")
    scope = _position_scope_text(account_label=account_label, status=status, query=query, filters=filters)
    if not rows:
        return f"{scope}：0 条。\n按 OM 账本计算。"

    lines = [f"{scope}：{len(rows)} 条"]
    for row_raw in rows:
        row = _dict(row_raw)
        lines.append(
            "- "
            f"{_value(row.get('symbol'))} "
            f"{_value(row.get('side'))} {_value(row.get('option_type'))} "
            f"{_num(row.get('strike'))} "
            f"exp {(_value(row.get('expiration_ymd') or row.get('expiration')))} "
            f"open {_num(row.get('contracts_open') if row.get('contracts_open') is not None else row.get('contracts'))}"
        )
    bootstrap = _dict(data.get("bootstrap"))
    bootstrap_status = str(bootstrap.get("status") or "").strip()
    if bootstrap_status.startswith("degraded"):
        lines.append("账本提示：" + _value(bootstrap.get("message") or bootstrap_status))
    lines.append("按 OM 账本计算。")
    return "\n".join(lines)


def _render_assignment_period(data: dict[str, Any]) -> str:
    """Render owner totals verbatim; never sum a possibly truncated detail page."""
    query = _dict(data.get("query"))
    summary = _dict(data.get("summary"))
    coverage = _dict(data.get("coverage"))
    lines = ["Put 指派批次当前盈亏（账本口径）"]
    if query:
        period = query.get("assignment_period") or query.get("period") or query
        lines.append(f"指派期间（Asia/Shanghai）：{period}")
    lines.append(f"数据覆盖：{_display_status(coverage.get('status'))}；未核实部分仅为账本估算。")

    def metric_text(metric: Any) -> str:
        if isinstance(metric, dict):
            amount = metric.get("value")
            state = metric.get("coverage") or metric.get("status")
            return f"{amount if amount is not None else '待核实/不可用'}（{_display_status(state)}）"
        return str(metric) if metric is not None else "待核实/不可用"

    currencies = summary.get("by_currency") or {}
    items = currencies.items() if isinstance(currencies, dict) else (
        (item.get("currency"), item) for item in currencies if isinstance(item, dict)
    )
    for currency, raw in items:
        row = _dict(raw)
        stock = row.get("stock_unrealized_pnl")
        realized = row.get("stock_realized_pnl")
        lines.append(f"{currency}：剩余正股浮盈亏 {metric_text(stock)}；正股已实现盈亏 {metric_text(realized)}")
    cny = _dict(summary.get("cny_estimate"))
    cny_metrics = _dict(cny.get("metrics")) or cny
    if cny:
        lines.append(f"人民币估算：剩余正股浮盈亏 {metric_text(cny_metrics.get('stock_unrealized_pnl'))}；正股已实现盈亏 {metric_text(cny_metrics.get('stock_realized_pnl'))}")
    rows = _list(data.get("rows"))
    lines.append(f"以上为全部批次合计，下方展示其中 {len(rows)} 个批次。")
    for raw in rows:
        row = _dict(raw)
        lines.append(
            f"{_value(row.get('account'))} {_value(row.get('symbol'))} {_value(row.get('stock_lot_id'))}："
            f"接货 {_value(row.get('shares_opened'))}股，账本已售 {_value(row.get('book_shares_sold'))}股，"
            f"账本剩余 {_value(row.get('book_shares_remaining'))}股；"
            f"数量状态 {_display_status(row.get('quantity_status'))}；"
            f"剩余正股浮盈亏 {metric_text(row.get('stock_unrealized_pnl'))}，"
            f"正股已实现盈亏 {metric_text(row.get('stock_realized_pnl'))}；"
            + ("部分记录尚未核实，相关收益以可用数据为准" if row.get("reasons") else "")
        )
    if data.get("scope_reviews") or data.get("unresolved_stock_sales"):
        lines.append("存在未归属/来源缺口，受影响指标以空值及覆盖说明为准。")
    return "\n".join(lines)


def _render_assigned_stock_lifecycle(data: dict[str, Any]) -> str:
    if isinstance(data.get("summary"), dict) and isinstance(data.get("query"), dict):
        return _render_assignment_period(data)
    rows = _list(data.get("rows") or data.get("assigned_stock_lots"))
    filters = _dict(data.get("filters"))
    source_label = str(data.get("source_label") or "OM 本地 SQLite assigned_stock_events + trade_events").strip()
    account = _value(filters.get("account") or "all")
    status = _value(filters.get("status") or "open")
    symbol = _value(filters.get("symbol"))
    scope_parts = [account if account != "-" else "全部账户", status, "指派正股"]
    if symbol != "-":
        scope_parts.append(symbol)
    scope = " · ".join(scope_parts)
    quote_refresh = _dict(data.get("quote_refresh"))
    if not rows:
        lines = [f"{scope}：0 条。"]
        refresh_status = str(quote_refresh.get("status") or "").strip()
        if refresh_status:
            lines.append(f"报价刷新：{refresh_status}")
        lines.append(f"数据源：{source_label}")
        return "\n".join(lines)

    lines = [f"{scope}：{len(rows)} 条"]
    summary_lines = _assigned_stock_summary_lines(rows)
    if summary_lines:
        lines.append("汇总（按币种）：")
        lines.extend(summary_lines)
    lines.append("明细：")
    show_account = _assigned_stock_should_show_account(rows, account)
    for idx, row_raw in enumerate(rows, start=1):
        lines.append(_assigned_stock_detail_line(idx, row_raw, show_account=show_account))
    review_notes: list[str] = []
    for item in _list(data.get("assigned_stock_review_rows"))[:5]:
        row = _dict(item)
        note = f"{_value(row.get('symbol'))} {_value(row.get('status'))}: {_value(row.get('message'))}"
        if note.strip():
            review_notes.append(note)
    if review_notes:
        lines.append("检查提示：")
        lines.extend(f"- {note}" for note in review_notes)
    refresh_status = str(quote_refresh.get("status") or "").strip()
    if refresh_status:
        source = _value(quote_refresh.get("quote_source"))
        lines.append(f"报价刷新：{refresh_status} source={source}")
    unusable_quote_symbols = _assigned_stock_unusable_quote_symbols(data=data, rows=rows)
    if unusable_quote_symbols:
        lines.append(
            f"缺口：缺少实时行情：{'、'.join(unusable_quote_symbols)}，不能计算当前正股浮盈亏和生命周期PnL。"
        )
    warnings = [str(item).strip() for item in _list(data.get("warnings")) if str(item).strip()]
    if warnings:
        lines.append("提示：" + "；".join(warnings[:3]))
    lines.append("口径：正股成本按真实交割价记录，不扣除 CSP 权利金；生命周期PnL 才包含权利金归因。")
    lines.append(f"数据源：{source_label}")
    return "\n".join(lines)


_ASSIGNED_STOCK_UNUSABLE_QUOTE_STATUSES = frozenset(
    {"missing", "missing_quote", "stale", "expired", "unknown", "error", "failed"}
)


def _assigned_stock_unusable_quote_symbols(*, data: dict[str, Any], rows: list[Any]) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()

    def append_symbol(raw: Any) -> None:
        symbol = _value(raw)
        if symbol == "-" or symbol in seen:
            return
        symbols.append(symbol)
        seen.add(symbol)

    quote_refresh = _dict(data.get("quote_refresh"))
    for symbol in _list(quote_refresh.get("missing_symbols")):
        append_symbol(symbol)

    for row_raw in rows:
        row = _dict(row_raw)
        status = str(row.get("quote_status") or "").strip().lower()
        if status in _ASSIGNED_STOCK_UNUSABLE_QUOTE_STATUSES:
            append_symbol(row.get("symbol"))

    for item in _list(data.get("assigned_stock_review_rows")):
        row = _dict(item)
        status = str(row.get("status") or "").strip().lower()
        if status in _ASSIGNED_STOCK_UNUSABLE_QUOTE_STATUSES:
            append_symbol(row.get("symbol"))

    return symbols


def _assigned_stock_should_show_account(rows: list[Any], account_filter: str) -> bool:
    normalized_filter = str(account_filter or "").strip().lower()
    if normalized_filter in {"", "-", "all", "全部账户"}:
        return True
    accounts: set[str] = set()
    for row_raw in rows:
        account = _value(_dict(row_raw).get("account"))
        if account != "-":
            accounts.add(account)
    return len(accounts) > 1


def _assigned_stock_detail_line(idx: int, row_raw: Any, *, show_account: bool) -> str:
    row = _dict(row_raw)
    currency = _value(row.get("currency"))
    symbol = _value(row.get("symbol"))
    account = _value(row.get("account"))
    label = f"{account} {symbol}" if show_account and account != "-" else symbol
    row_status = _value(row.get("status"))
    shares_remaining = _num(row.get("shares_remaining"))
    shares_sold = _num(row.get("shares_sold"))
    cost = _money(row.get("stock_cost_per_share"), currency)
    spot = _money(row.get("spot"), currency)
    unrealized = _money(row.get("assigned_stock_unrealized_pnl"), currency)
    realized = _money(row.get("assigned_stock_realized_pnl"), currency)
    premium = _money(row.get("option_premium_attribution"), currency)
    lifecycle = _money(row.get("assignment_lifecycle_pnl"), currency)

    holding = f"剩余 {shares_remaining} 股"
    if shares_sold not in {"-", "0"}:
        holding += f"，已卖 {shares_sold} 股"

    parts = [
        f"{idx}. {label}",
        row_status,
        holding,
        f"成本 {cost}/股",
        f"spot {spot}",
    ]
    quote_status = _value(row.get("quote_status"))
    if _assigned_stock_should_show_quote_status(row=row, spot_text=spot, quote_status=quote_status):
        parts.append(f"quote={quote_status}")
    parts.append(f"正股浮盈亏 {unrealized}")
    if not _is_zero_number(row.get("assigned_stock_realized_pnl")):
        parts.append(f"正股已实现 {realized}")
    if not _is_zero_number(row.get("option_premium_attribution")):
        parts.append(f"权利金归因 {premium}")
    parts.append(f"生命周期PnL {lifecycle}")
    return " · ".join(parts)


def _assigned_stock_should_show_quote_status(*, row: dict[str, Any], spot_text: str, quote_status: str) -> bool:
    normalized = quote_status.strip().lower()
    if normalized not in {"", "-", "fresh", "not_required"}:
        return True
    row_status = _value(row.get("status")).lower()
    return spot_text == "-" and row_status in {"open", "partially_sold"}


def _assigned_stock_summary_lines(rows: list[Any]) -> list[str]:
    if len(rows) <= 1:
        return []
    grouped: dict[str, dict[str, float]] = {}
    counts: dict[str, int] = {}
    fields = {
        "remaining_stock_cost_basis": "剩余成本",
        "remaining_market_value": "市值",
        "assigned_stock_unrealized_pnl": "正股浮盈亏",
        "assigned_stock_realized_pnl": "正股已实现",
        "option_premium_attribution": "权利金归因",
        "assignment_lifecycle_pnl": "生命周期PnL",
    }
    for row_raw in rows:
        row = _dict(row_raw)
        currency = _value(row.get("currency"))
        if currency == "-":
            currency = ""
        bucket = grouped.setdefault(currency, {})
        counts[currency] = counts.get(currency, 0) + 1
        for field in fields:
            value = row.get(field)
            if value is None:
                continue
            try:
                amount = float(value)
            except Exception:
                continue
            bucket[field] = bucket.get(field, 0.0) + amount
    lines: list[str] = []
    for currency in sorted(grouped):
        bucket = grouped[currency]
        if not bucket:
            continue
        parts = [
            f"{fields[field]} {_money(bucket[field], currency)}"
            for field in fields
            if field in bucket
        ]
        if not parts:
            continue
        prefix = _value(currency) if currency else "未标币种"
        lines.append(f"- {prefix} · {counts.get(currency, 0)} 条：" + "，".join(parts))
    return lines


def _is_zero_number(value: Any) -> bool:
    if value is None:
        return True
    try:
        return abs(float(value)) < 1e-9
    except Exception:
        return False


def _render_position_exit_analysis(data: dict[str, Any]) -> str:
    rows = _list(data.get("rows"))
    query = _dict(data.get("query"))
    source = _dict(data.get("source"))
    scope = _position_exit_scope_text(query)
    source_text = _close_advice_source_text(source)
    if not rows:
        matched = int(data.get("matched_count") or 0)
        if matched <= 0:
            return f"平仓建议分析：没有找到匹配的 open 持仓。\n范围：{scope}\n数据源：{source_text}"
        return f"平仓建议分析：匹配 {matched} 条，但本次没有返回明细。\n范围：{scope}\n数据源：{source_text}"

    lines = [
        f"平仓建议分析（基于最近一次 Close Advice 报告）：{len(rows)} 条",
        f"范围：{scope}",
    ]
    for row_raw in rows:
        row = _dict(row_raw)
        lines.append(
            "- "
            f"{_value(row.get('account'))} "
            f"{_value(row.get('symbol'))} "
            f"{_value(row.get('side'))} {_value(row.get('option_type'))} "
            f"{_value(row.get('expiration') or row.get('expiration_ymd'))} "
            f"{_num(row.get('strike'))}"
        )
        conclusion = _close_advice_conclusion(row)
        if conclusion != "-":
            lines.append(f"  结论：{conclusion}")
        status = _value(row.get("evaluation_status") or row.get("quote_status"))
        if status != "-":
            lines.append(f"  状态：{status}")
        reason = _close_advice_reason(row)
        if reason != "-":
            lines.append(f"  原因：{reason}")
        metrics = _close_advice_metric_text(row)
        if metrics:
            lines.append(f"  指标：{metrics}")
    lines.append(f"数据源：{source_text}")
    return "\n".join(lines)


def _position_exit_scope_text(query: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("account", "symbol", "side", "option_type"):
        value = _value(query.get(key))
        if value != "-":
            parts.append(value)
    if query.get("strike") is not None:
        parts.append(f"strike {_num(query.get('strike'))}")
    expiration = _dict(query.get("expiration"))
    expiration_text = _position_expiration_scope(expiration, filters={})
    if expiration_text:
        parts.append(expiration_text)
    return " · ".join(parts) if parts else "全部 open 期权持仓"


def _close_advice_source_text(source: dict[str, Any]) -> str:
    run_id = _value(source.get("run_id"))
    paths = _list(source.get("paths"))
    if run_id != "-":
        return f"run {run_id}"
    if paths:
        return _value(paths[0])
    return "-"


def _close_advice_conclusion(row: dict[str, Any]) -> str:
    recommendation = str(row.get("recommendation_state") or "").strip().lower()
    if recommendation == "hold" and row.get("reason") == "观察":
        return "观察"
    return {
        "close": "建议平仓",
        "hold": "继续持有",
        "not_evaluable": "暂无法评估",
    }.get(recommendation, "-")


def _close_advice_reason(row: dict[str, Any]) -> str:
    return _value(row.get("reason"))


def _close_advice_metric_text(row: dict[str, Any]) -> str:
    parts: list[str] = []
    capture = row.get("net_capture_ratio")
    if capture is not None:
        parts.append(f"净捕获 {_pct(capture)}")
    opening_credit = row.get("opening_net_credit")
    if opening_credit is not None:
        parts.append(f"开仓净权利金 {_money(opening_credit, row.get('currency'))}")
    close_cost = row.get("all_in_close_cost")
    if close_cost is not None:
        parts.append(f"全成本买回 {_money(close_cost, row.get('currency'))}")
    if row.get("unlock_cost_rate") is not None and row.get("policy_version") == V4_CLOSE_POLICY_VERSION:
        parts.append(f"解锁成本率 {_pct(row['unlock_cost_rate'])}")
    remaining = row.get("remaining_max_annualized_return")
    if remaining is not None:
        parts.append(f"剩余最高年化 {_pct(remaining)}")
    capital_basis = row.get("capital_basis")
    if capital_basis is not None:
        basis_label = "Put 担保资金代理" if str(row.get("option_type") or "").lower() == "put" else "Call 标的市值代理"
        parts.append(f"{basis_label} {_money(capital_basis, row.get('currency'))}")
    spread = row.get("spread_ratio")
    if spread is not None:
        parts.append(f"价差 {_pct(spread)}")
    if row.get("dte") is not None:
        parts.append(f"DTE {_num(row.get('dte'))}")
    if isinstance(row.get("is_otm"), bool):
        parts.append(f"价外 {'是' if row['is_otm'] else '否'}")
    return "，".join(parts)


def _position_scope_text(*, account_label: str, status: str, query: dict[str, Any], filters: dict[str, Any]) -> str:
    parts = [account_label, status]
    symbol = _value(query.get("symbol") if query else filters.get("symbol"))
    option_type = _value(query.get("option_type") if query else filters.get("option_type"))
    side = _value(query.get("side") if query else filters.get("side"))
    strike = query.get("strike") if query else filters.get("strike")
    expiration = _dict(query.get("expiration") if query else filters.get("expiration"))
    if symbol != "-":
        parts.append(symbol)
    if side != "-":
        parts.append(side)
    if option_type != "-":
        parts.append(option_type)
    if strike is not None:
        parts.append(f"strike {_num(strike)}")
    expiration_text = _position_expiration_scope(expiration, filters=filters)
    if expiration_text:
        parts.append(expiration_text)
    parts.append("期权持仓")
    return " · ".join(parts)


def _position_expiration_scope(expiration: dict[str, Any], *, filters: dict[str, Any]) -> str:
    if expiration.get("exact"):
        return f"{_value(expiration.get('exact'))} 到期"
    if expiration.get("month"):
        return f"{_value(expiration.get('month'))} 到期"
    if expiration.get("before"):
        return f"{_value(expiration.get('before'))} 前到期"
    if expiration.get("after"):
        return f"{_value(expiration.get('after'))} 后到期"
    within_days = expiration.get("within_days")
    if within_days is None:
        within_days = filters.get("expiration_within_days")
    if within_days is not None:
        return f"{_num(within_days)} 天内到期"
    return ""


def _render_runs(data: dict[str, Any]) -> str:
    selected = _dict(data.get("selected_run"))
    if selected:
        scheduler = _dict(selected.get("scheduler"))
        lines = [
            f"运行 {selected.get('run_id') or '-'}：{_display_status(selected.get('status'))}",
            f"时间：{_value(selected.get('mtime_utc'))}",
            f"扫描：{_display_bool(selected.get('ran_scan'))}，通知：{_display_bool(selected.get('sent'))}",
            f"账户：{_csv(selected.get('accounts'))}",
        ]
        if scheduler:
            lines.append(
                "调度："
                f"计划扫描：{_display_bool(scheduler.get('should_run_scan'))} "
                f"通知时段：{_display_bool(scheduler.get('should_notify'))} "
            )
        return "\n".join(lines)

    runs = data.get("runs")
    if not isinstance(runs, list):
        return "最近运行查询完成。"
    summary = _dict(data.get("summary"))
    total = summary.get("total_count")
    returned = summary.get("returned_count")
    if not runs:
        return "最近运行：没有找到运行记录。"
    lines = [f"最近运行：{_value(returned if returned is not None else len(runs))}/{_value(total if total is not None else len(runs))} 条"]
    for row_raw in runs[:8]:
        row = _dict(row_raw)
        lines.append(
            "- "
            f"{_value(row.get('run_id'))} "
            f"{_display_status(row.get('status'))} "
            f"{_value(row.get('mtime_utc'))} "
            f"扫描执行：{_display_bool(row.get('ran_scan'))} "
            f"通知发送：{_display_bool(row.get('sent'))} "
            f"账户：{_csv(row.get('accounts'))} "
        )
    if len(runs) > 8:
        lines.append(f"... 还有 {len(runs) - 8} 条未展示。")
    return "\n".join(lines)


def _render_logs(data: dict[str, Any]) -> str:
    files = data.get("files")
    if not isinstance(files, list):
        return "日志查询完成。"
    summary = _dict(data.get("summary"))
    run = _dict(data.get("selected_run"))
    header = (
        f"日志查询：{int(summary.get('existing_file_count') or 0)}/{len(files)} 个文件"
        f"，kind={_value(summary.get('kind'))}，lines={_value(summary.get('lines'))}"
    )
    lines = [header]
    if run:
        lines.append(f"run：{_value(run.get('run_id'))}")
    if not files:
        lines.append("没有找到日志文件。")
        return "\n".join(lines)
    for file_raw in files[:3]:
        entry = _dict(file_raw)
        lines.append(
            "- "
            f"{_value(entry.get('kind') or 'log')} "
            f"exists={_display_bool(entry.get('exists'))} "
            f"tail={_value(entry.get('tail_line_count'))}"
        )
        error = str(entry.get("error_code") or "").strip()
        if error:
            lines.append(f"  错误代码：{error}")
    if len(files) > 3:
        lines.append(f"... 还有 {len(files) - 3} 个文件未展示。")
    return "\n".join(lines)


def _render_runtime_status(data: dict[str, Any], tool_result: dict[str, Any]) -> str:
    summary = _dict(data.get("summary"))
    warnings = tool_result.get("warnings")
    has_warnings = bool(warnings) if isinstance(warnings, list) else bool(summary.get("warning_count"))
    if tool_result.get("ok") is False or summary.get("ok") is False or has_warnings:
        status = "degraded"
    elif tool_result.get("ok") is True or summary.get("ok") is True:
        status = "ok"
    else:
        status = _value(summary.get("latest_status") or "unknown")
    lines = [f"OM 状态：{_display_status(status)}"]

    latest_status = summary.get("latest_status")
    if latest_status:
        lines.append(f"最新状态：{_display_status(latest_status)}")

    latest_run = _dict(data.get("latest_run"))
    if latest_run:
        run_id = _run_id_from_path(latest_run.get("path"))
        tick_metrics = _json_file_payload(_dict(_dict(latest_run.get("state")).get("tick_metrics")))
        if tick_metrics:
            lines.append(
                "最新运行："
                f"{_value(run_id)} "
                f"扫描执行：{_display_bool(tick_metrics.get('ran_scan'))} "
                f"通知确认/尝试：{_runtime_notify_text(tick_metrics)}"
            )

    shared_last_run = _json_file_payload(_dict(_dict(data.get("shared")).get("last_run")))
    if shared_last_run and not any(line.startswith("最新运行：") for line in lines):
        lines.append(
            "最新通知："
            f"扫描执行：{_display_bool(_shared_last_run_ran_scan(shared_last_run))} "
            f"通知确认/尝试：{_runtime_notify_text(shared_last_run)}"
        )
    elif latest_run and not any(line.startswith("最新运行：") for line in lines):
        lines.append(f"最新运行：{_value(_run_id_from_path(latest_run.get('path')))} 扫描执行：- 通知确认/尝试：-")

    latest_scanned = _dict(data.get("latest_scanned_run"))
    if latest_scanned and latest_scanned is not latest_run:
        lines.append(f"最近扫描：{_value(_run_id_from_path(latest_scanned.get('path')))}")

    ledger_status = summary.get("ledger_status")
    if ledger_status is not None:
        lines.append(
            "账本："
            f"{_display_status(ledger_status)} "
            f"持仓批次：{_value(summary.get('ledger_position_lot_count'))} "
            f"交易记录：{_value(summary.get('ledger_trade_event_count'))}"
        )

    projection_ok = summary.get("projection_verify_ok")
    if projection_ok is not None:
        lines.append(f"持仓核对：{'通过' if projection_ok is True else '未通过'}")

    if summary.get("service_upgrade_runtime_failed"):
        lines.extend(_runtime_service_upgrade_lines(data))

    trade_intake = _dict(data.get("trade_intake"))
    intake_summary = _dict(trade_intake.get("summary"))
    if intake_summary:
        lines.append(f"交易监听：{_display_status(intake_summary.get('listener_status'))}")

    auto_close_lines = _runtime_auto_close_lines(data)
    lines.extend(auto_close_lines[:2])

    if isinstance(warnings, list) and warnings:
        lines.append(f"异常：{len(warnings)} 项，请查询健康检查了解详情。")
    elif summary.get("warning_count"):
        lines.append(f"异常：{summary.get('warning_count')} 项，详情用 健康检查 或 最近运行。")
    else:
        lines.append("异常：无")
    return "\n".join(lines)


def _runtime_service_upgrade_lines(data: dict[str, Any]) -> list[str]:
    summary = _dict(data.get("summary"))
    service_upgrade = _dict(data.get("service_upgrade"))
    evaluation = _dict(service_upgrade.get("evaluation"))
    status = summary.get("service_upgrade_status") or evaluation.get("status")
    target = summary.get("service_upgrade_target_version") or evaluation.get("target_version")
    current = summary.get("service_upgrade_current_version") or evaluation.get("current_version")
    reason = summary.get("service_upgrade_reason") or evaluation.get("reason")
    lines = [f"升级状态：{_value(status)} target={_value(target)} current={_value(current)} reason={_value(reason)}"]
    failed_services = summary.get("service_upgrade_failed_services") or evaluation.get("failed_services")
    failed = [str(item).strip() for item in _list(failed_services) if str(item).strip()]
    if failed:
        lines.append("失败服务：" + ", ".join(failed))
    remediation = summary.get("service_upgrade_remediation") or evaluation.get("remediation")
    hints = [str(item).strip() for item in _list(remediation) if str(item).strip()]
    if hints:
        lines.append("修复提示：" + "；".join(hints[:2]))
    return lines


def _render_healthcheck(data: dict[str, Any], tool_result: dict[str, Any]) -> str:
    summary = _dict(data.get("summary"))
    ok = summary.get("ok")
    status = "ok" if ok is True else "degraded" if ok is False else ("ok" if tool_result.get("ok") else "error")
    critical_count = int(summary.get("critical_count") or 0)
    warning_count = int(summary.get("warning_count") or 0)
    lines = [f"健康检查：{status}", f"失败：{critical_count}，警告：{warning_count}"]
    checks = [_dict(item) for item in _list(data.get("checks"))]
    issues = [item for item in checks if str(item.get("status") or "").lower() in {"error", "warn"}]
    for item in issues[:5]:
        lines.append(f"- {_value(item.get('status'))} {_value(item.get('name'))}: {_value(item.get('message'))}")
    if not issues:
        lines.append("关键检查通过。")
    warnings = tool_result.get("warnings")
    if isinstance(warnings, list) and warnings:
        lines.append("提示：" + "；".join(str(item) for item in warnings[:3]))
    return "\n".join(lines)


def _render_config_validate(data: dict[str, Any], tool_result: dict[str, Any]) -> str:
    warnings = data.get("warnings")
    warning_items = warnings if isinstance(warnings, list) else []
    ok = bool(tool_result.get("ok", False)) and not warning_items
    lines = [
        f"配置检查：{'通过' if ok else '有警告'}",
        f"config：{_value(data.get('config_path') or data.get('config_key'))}",
        f"账户：{_csv(data.get('accounts'))}（{_value(data.get('account_count'))} 个）",
        f"监控标的：{_value(data.get('symbol_count'))} 个",
    ]
    if warning_items:
        lines.append("警告：" + "；".join(str(item) for item in warning_items[:5]))
    return "\n".join(lines)


def _runtime_auto_close_lines(data: dict[str, Any]) -> list[str]:
    latest_run = _dict(data.get("latest_run"))
    accounts = _dict(latest_run.get("accounts"))
    out: list[str] = []
    for account, payload in accounts.items():
        info = _dict(payload)
        receipt = _dict(info.get("auto_close_receipt"))
        maintenance = _json_file_payload(_dict(info.get("expired_position_maintenance")))
        errors = maintenance.get("errors")
        has_errors = isinstance(errors, list) and bool(errors)
        mode = str(maintenance.get("mode") or "").strip().lower()
        if mode in {"error", "failed"} or has_errors:
            applied = maintenance.get("applied_closed")
            parts = ["失败"]
            if receipt.get("status"):
                parts.append(f"回执：{_display_status(receipt.get('status'))}")
            if applied is not None:
                parts.append(f"已处理 {applied} 笔")
            parts.append("请查询健康检查了解原因")
            out.append(f"持仓维护 {account}：" + "，".join(parts))
            continue
        status = receipt.get("status") or maintenance.get("mode")
        if status:
            applied = maintenance.get("applied_closed")
            suffix = f"，已处理 {applied} 笔" if applied is not None else ""
            out.append(f"持仓维护 {account}：{_display_status(status)}{suffix}")
    return out


def _runtime_notify_text(payload: dict[str, Any]) -> str:
    notify = _dict(payload.get("notify_summary"))
    if not notify and not payload:
        return "-"
    confirmed = _as_int(notify.get("send_confirmed_count") or payload.get("send_confirmed_count"))
    attempted = _as_int(
        notify.get("send_attempted_count")
        or payload.get("send_attempted_count")
        or notify.get("account_messages_count")
        or payload.get("account_messages_count")
    )
    if confirmed == 0 and attempted == 0 and not notify:
        return "-"
    return f"{confirmed}/{attempted}"


def _shared_last_run_ran_scan(payload: dict[str, Any]) -> bool | None:
    if isinstance(payload.get("ran_scan"), bool):
        return bool(payload.get("ran_scan"))
    results = payload.get("results")
    if not isinstance(results, list):
        return None
    saw_false = False
    for item in results:
        if not isinstance(item, dict):
            continue
        if item.get("ran_scan") is True:
            return True
        if item.get("ran_scan") is False:
            saw_false = True
    return False if saw_false else None


def _json_file_payload(file_info: dict[str, Any]) -> dict[str, Any]:
    return _dict(file_info.get("json"))


def _run_id_from_path(path: Any) -> str | None:
    text = str(path or "").strip()
    if not text:
        return None
    return text.rstrip("/").split("/")[-1] or text


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _value(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).strip()
    return text if text else "-"


def _csv(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(item) for item in value) or "-"
    if isinstance(value, tuple):
        return ", ".join(str(item) for item in value) or "-"
    return _value(value)


def _display_bool(value: Any) -> str:
    return "是" if value is True else "否" if value is False else "待确认"


def _display_status(value: Any) -> str:
    return {
        "ok": "正常", "ready": "可用", "healthy": "正常", "trusted": "已核实",
        "degraded": "部分功能异常", "error": "异常", "failed": "失败",
        "complete": "完整", "completed": "已完成", "partial": "不完整",
        "confirmed": "已确认", "ledger_only": "仅账本记录，尚未核实",
        "pending": "待确认", "unknown": "待确认", "unavailable": "不可用",
        "running": "运行中", "listening": "监听中", "blocked": "已阻塞",
        "stopped": "已停止", "disabled": "未启用",
        "skipped": "未执行", "success": "已完成", "warn": "需核查",
        "sent": "已发送", "applied": "已完成", "dry_run": "预览", "noop": "无变更",
    }.get(str(value or ""), "待核实")


def _yes_no(value: Any) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "-"


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except Exception:
        return 0


def _num(value: Any) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except Exception:
        return _value(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def _money(value: Any, currency: Any) -> str:
    if value is None:
        return "-"
    ccy = _value(currency)
    if ccy == "-":
        ccy = ""
    try:
        amount = float(value)
    except Exception:
        return _value(value)
    text = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"{ccy} {text}" if ccy else text


_CanonicalRenderer = Callable[[dict[str, Any], dict[str, Any]], str]

_CANONICAL_RENDERERS: dict[str, _CanonicalRenderer] = {
    "option_performance": lambda data, _tool_result: _render_option_performance(data),
    "position_rows": lambda data, _tool_result: _render_positions(data),
    "assigned_stock_lifecycle": lambda data, _tool_result: _render_assigned_stock_lifecycle(data),
    "position_exit_analysis": lambda data, _tool_result: _render_position_exit_analysis(data),
    "runtime_runs": lambda data, _tool_result: _render_runs(data),
    "runtime_logs": lambda data, _tool_result: _render_logs(data),
    "runtime_status": _render_runtime_status,
    "healthcheck": _render_healthcheck,
    "config_validate": _render_config_validate,
    "symbol_config": lambda data, _tool_result: _render_symbol_config(data),
    "symbol_resolve": lambda data, _tool_result: _render_symbol_resolve(data),
    "candidate_filter_explain": lambda data, _tool_result: _render_candidate_filter_explain(data),
    "cash_headroom": _render_cash_headroom,
}
