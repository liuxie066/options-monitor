#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from pathlib import Path
from typing import Any

repo_base = Path(__file__).resolve().parents[2]
if str(repo_base) not in sys.path:
    sys.path.insert(0, str(repo_base))

import pandas as pd
from pandas.errors import EmptyDataError

from domain.domain.alert_rules import (
    SELL_CALL_NOTIFICATION_HIGH,
    SELL_CALL_NOTIFICATION_LOW,
    SELL_CALL_NOTIFICATION_MEDIUM,
    SELL_PUT_NOTIFICATION_HIGH,
    SELL_PUT_NOTIFICATION_LOW,
    SELL_PUT_NOTIFICATION_MEDIUM,
)
from domain.domain.alert_policy import DEFAULT_ALERT_POLICY, load_alert_policy, resolve_alert_policy
from domain.domain.strategy_vocab import (
    STRATEGY_COVERED_CALL,
    STRATEGY_SELL_PUT,
    canonical_strategy_id,
)
from domain.domain.symbol_identity import looks_like_option_contract_label
from src.application.report_formatting import num, pct, strike_text


def _valid_symbol_display_name(name: str) -> bool:
    n = str(name or '').strip()
    return bool(n) and not looks_like_option_contract_label(n)


def _load_symbol_display_map(base: Path, *, state_dir: Path | None = None) -> dict[str, str]:
    """Best-effort load display name mapping.

    Priority:
    1) portfolio_context.json: stocks_by_symbol[*].name
    2) config.us.json/config.hk.json:intake.symbol_aliases (name -> code inverted)

    Returns: {"0700.HK": "腾讯", ...}
    """
    m: dict[str, str] = {}

    # 1) from portfolio context
    if state_dir is not None:
        port_path = (state_dir / 'portfolio_context.json').resolve()
        if port_path.exists() and port_path.stat().st_size > 0:
            try:
                ctx = json.loads(port_path.read_text(encoding='utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                ctx = None
            stocks = ctx.get('stocks_by_symbol') if isinstance(ctx, dict) else None
            if isinstance(stocks, dict):
                for sym, info in stocks.items():
                    if not sym or not isinstance(info, dict):
                        continue
                    name = str(info.get('name') or '').strip()
                    code = str(sym).strip().upper()
                    if code and _valid_symbol_display_name(name):
                        m[code] = name

    # 2) from runtime config aliases (fallback)
    for cfg_name in ('config.us.json', 'config.hk.json'):
        cfg_path = base / cfg_name
        if not cfg_path.exists():
            continue
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        intake = cfg.get('intake') if isinstance(cfg, dict) else None
        aliases = intake.get('symbol_aliases') if isinstance(intake, dict) else None
        if not isinstance(aliases, dict):
            continue
        for name, code in aliases.items():
            n = str(name or '').strip()
            c = str(code or '').strip().upper()
            if not c or not _valid_symbol_display_name(n):
                continue
            prev = m.get(c)
            if (prev is None) or (len(n) < len(prev)):
                m[c] = n

    return m


def _disp_symbol(symbol: str, mp: dict[str, str]) -> str:
    s = str(symbol or '').strip().upper()
    display = str(mp.get(s) or '').strip()
    if _valid_symbol_display_name(display):
        return display
    return str(symbol or '').strip()


# Alert priority policy (keep it simple):
# Layer 1 (收益率门槛) is already handled by the scanners (min_annualized_* in config).
# Layer 2 (风险/约束) is handled here:
#   - sell_put: base(CNY) cash headroom gate; then high vs medium by annualized return.
#   - sell_call: covered capacity gate; then high vs medium by annualized return.
DEFAULT_POLICY = DEFAULT_ALERT_POLICY.to_mapping()

# Initialized in main() from --policy-json (or DEFAULT_POLICY).
POLICY = DEFAULT_POLICY.copy()

_ALERT_STRATEGY_ORDER = {
    STRATEGY_SELL_PUT: 0,
    STRATEGY_COVERED_CALL: 1,
}


def safe_read_csv(path: Path) -> pd.DataFrame:
    try:
        if path.exists() and path.stat().st_size > 0:
            return pd.read_csv(path)
    except EmptyDataError:
        pass
    return pd.DataFrame()


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, (str, bool, int)):
        return False
    na = pd.isna(value)
    return bool(na) if isinstance(na, bool) else False


def _append_option_quote_parts(parts: list[str], row: pd.Series, *, prepend: bool = False) -> None:
    def _add(token: str) -> None:
        if prepend:
            parts.insert(0, token)
        else:
            parts.append(token)

    d = _row_float(row.get('delta'))
    if d is not None:
        _add(f"delta {d:.2f}")
    iv = _row_float(row.get('iv'))
    if iv is not None:
        _add(f"iv {pct(iv)}")
    ccy = row.get('option_ccy')
    if isinstance(ccy, str) and ccy.strip():
        _add(f"ccy {ccy.strip().upper()}")
    for field in ('mid', 'bid', 'ask'):
        val = _row_float(row.get(field))
        if val is not None:
            _add(f"{field} {val:.3f}")


def _truthy_row_value(value: Any) -> bool:
    if _is_missing(value):
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'y'}
    return bool(value)


def _clean_row_text(value: Any) -> str:
    if _is_missing(value):
        return ''
    return str(value or '').strip()


def _row_float(value: Any, *, default: float | None = None) -> float | None:
    if _is_missing(value):
        return default
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(parsed) else parsed


def _row_int(value: Any, *, default: int = 0) -> int:
    parsed = _row_float(value, default=None)
    if parsed is None or not math.isfinite(parsed):
        return default
    return int(parsed)


def _pct_text(value) -> str:
    parsed = _row_float(value, default=None)
    return pct(parsed) if parsed is not None else "-"


def _num_text(value) -> str:
    parsed = _row_float(value, default=None)
    return num(parsed) if parsed is not None else "-"


def _dte_text(value) -> str:
    parsed = _row_float(value, default=None)
    return "-" if parsed is None else str(int(parsed))


def _strike_text(value) -> str:
    parsed = _row_float(value, default=None)
    return strike_text(parsed) if parsed is not None else "-"


def _event_summary_token(row: pd.Series) -> str:
    if not _truthy_row_value(row.get('event_flag')):
        return ''
    event_types = _clean_row_text(row.get('event_types'))
    event_dates = _clean_row_text(row.get('event_dates'))
    if event_types and event_dates:
        return f"{event_types}@{event_dates}"
    return event_types or event_dates


def _build_sell_call_extra_parts(row: pd.Series) -> list[str]:
    shares_total = _row_int(row.get('shares_total'), default=0)
    shares_locked = _row_int(row.get('shares_locked'), default=0)
    cover_avail = _row_int(row.get('cover_avail'), default=0)
    parts: list[str] = []
    _append_option_quote_parts(parts, row)
    limit = _row_float(row.get("sell_limit"))
    if limit is not None and math.isfinite(limit) and limit > 0:
        parts.append(f"sell_limit {limit}")
    parts.append(f"cover {cover_avail}")
    parts.append(f"shares {shares_total}(-{shares_locked})")
    return parts


def _build_sell_put_extra_parts(row: pd.Series) -> list[str]:
    used_total = _row_float(row.get('cash_secured_used_cny'))
    if used_total is None or used_total == 0:
        used_total = _row_float(row.get('cash_secured_used_cny_total')) or used_total
    used_symbol = _row_float(row.get('cash_secured_used_cny_symbol'))
    req_cny = _row_float(row.get('cash_required_cny'))
    avail_cny = _row_float(row.get('cash_available_cny'))
    free_cny = _row_float(row.get('cash_free_cny'))
    free_total_cny = _row_float(row.get('cash_free_total_cny'))
    req = _row_float(row.get('cash_required_usd'))
    avail = _row_float(row.get('cash_available_usd'))
    free = _row_float(row.get('cash_free_usd'))
    avail_est = _row_float(row.get('cash_available_usd_est'))
    free_est = _row_float(row.get('cash_free_usd_est'))

    parts: list[str] = []
    if req_cny is not None and req_cny > 0:
        parts.append(f"cash_req_cny ¥{req_cny:,.0f}")
    elif req is not None and req > 0:
        parts.append(f"cash_req ${req:,.0f}")
    if used_total is not None and used_total > 0:
        parts.append(f"cash_used_total_cny ¥{used_total:,.0f}")
        if used_symbol is not None and used_symbol > 0:
            parts.append(f"cash_used_sym_cny ¥{used_symbol:,.0f}")
    if avail_cny is not None and avail_cny > 0:
        parts.append(f"cash_avail_cny ¥{avail_cny:,.0f}")
    if free_cny is not None and free_cny > 0:
        parts.append(f"cash_free_cny ¥{free_cny:,.0f}")
    elif free_total_cny is not None and free_total_cny > 0:
        parts.append(f"cash_free_total_cny ¥{free_total_cny:,.0f}")

    if not parts:
        if used_total is not None and used_total > 0:
            parts.append(f"cash_used_total ${used_total:,.0f}")
            if used_symbol is not None and used_symbol > 0:
                parts.append(f"cash_used_sym ${used_symbol:,.0f}")
        if avail is not None:
            parts.append(f"cash_avail ${avail:,.0f}")
        elif avail_est is not None:
            parts.append(f"cash_avail_eq ${avail_est:,.0f}")
        if free is not None:
            parts.append(f"cash_free ${free:,.0f}")
        elif free_est is not None:
            parts.append(f"cash_free_eq ${free_est:,.0f}")

    _append_option_quote_parts(parts, row, prepend=True)
    limit = _row_float(row.get("sell_limit"))
    if limit is not None and math.isfinite(limit) and limit > 0:
        parts.append(f"sell_limit {limit}")

    event_token = _event_summary_token(row)
    if event_token:
        parts.append(f"event {event_token}")

    linked_call_contract = _clean_row_text(row.get('linked_call_contract'))
    if linked_call_contract:
        parts.append(f"linked_call {linked_call_contract}")
        linked_ask = _row_float(row.get('linked_call_ask'))
        if linked_ask is not None:
            parts.append(f"linked_call_ask {linked_ask:.3f}")
        linked_delta = _row_float(row.get('linked_call_delta'))
        if linked_delta is not None:
            parts.append(f"linked_call_delta {linked_delta:.2f}")
        linked_credit = _row_float(row.get('linked_call_net_credit'))
        if linked_credit is not None:
            parts.append(f"linked_net_credit {num(linked_credit)}")
        linked_ann = _row_float(row.get('linked_call_annualized_net_credit_yield'))
        if linked_ann is not None:
            parts.append(f"linked_net_credit_annualized {pct(linked_ann)}")
        linked_score = _row_float(row.get('linked_call_scenario_score'))
        if linked_score is not None:
            parts.append(f"linked_scenario_score {pct(linked_score)}")
        linked_count = _row_float(row.get('linked_call_count'))
        if linked_count is not None and math.isfinite(linked_count):
            parts.append(f"linked_call_count {int(linked_count)}")
    return parts


def top_pick_line(row: pd.Series) -> str:
    extra = ''
    strategy = canonical_strategy_id(_clean_row_text(row.get('strategy')))
    if strategy == STRATEGY_COVERED_CALL:
        parts = _build_sell_call_extra_parts(row)
        extra = " | " + " | ".join(parts)
    elif strategy == STRATEGY_SELL_PUT:
        parts = _build_sell_put_extra_parts(row)
        if parts:
            extra = " | " + " | ".join(parts)

    return (
        f"{row['symbol']} | {row['strategy']} | {row['top_contract'] or '-'} | "
        f"年化 {_pct_text(row.get('annualized_return'))} | 净收入 {_num_text(row.get('net_income'))} | "
        f"DTE {_dte_text(row.get('dte'))} | "
        f"Strike {_strike_text(row.get('strike'))} | {_clean_row_text(row.get('risk_label')) or '-'}"
        f"{extra}"
    )


def classify_alert(row: pd.Series) -> tuple[str | None, str]:
    if _row_int(row.get('candidate_count'), default=0) <= 0:
        return None, ''

    annual = _row_float(row.get('annualized_return'), default=0.0) or 0.0
    strategy = canonical_strategy_id(row.get('strategy', ''))
    if strategy == STRATEGY_SELL_PUT:
        capacity = _row_float(row.get('max_new_contracts'))
        if capacity is None or not math.isfinite(capacity):
            reason = next((text for key in (
                'cash_secured_unavailable_reason', 'cash_requirement_unavailable_reason', 'cash_fx_status',
            ) if (text := _clean_row_text(row.get(key)))), '')
            return 'low', '当前可开仓容量尚无法确认，仅供观察。' + (f' 原因：{reason}' if reason else '')
        if capacity < 1:
            return 'low', '当前可开仓容量不足一手，仅供观察。'
        cash_free_cny = _row_float(row.get('cash_free_cny'))
        cash_free_total_cny = _row_float(row.get('cash_free_total_cny'))
        cash_req_cny = _row_float(row.get('cash_required_cny'))

        if cash_free_cny is not None and cash_req_cny is not None and cash_req_cny > cash_free_cny:
            return 'low', f'所需担保现金约 ¥{cash_req_cny:,.0f}，但当前 base(CNY) 现金余量约 ¥{cash_free_cny:,.0f}（扣占用后折算），可能无法再加仓。'
        if cash_free_cny is None and cash_free_total_cny is not None and cash_req_cny is not None and cash_req_cny > cash_free_total_cny:
            return 'low', f'所需担保现金约 ¥{cash_req_cny:,.0f}，但当前现金类资产扣担保后余量约 ¥{cash_free_total_cny:,.0f}，可能无法再加仓。'

        cash_free = _row_float(row.get('cash_free_usd'))
        cash_free_est = _row_float(row.get('cash_free_usd_est'))
        cash_req = _row_float(row.get('cash_required_usd'))

        if cash_free is not None and cash_req is not None and cash_req > cash_free:
            return 'low', f'所需担保现金约 ${cash_req:,.0f}，但当前账户可用担保现金约 ${cash_free:,.0f}（已扣占用），可能无法再加仓。'

        if (cash_free is None) and (cash_free_cny is None) and (cash_free_total_cny is None) and cash_free_est is not None and cash_req is not None and cash_req > cash_free_est:
            return 'low', f'所需担保现金约 ${cash_req:,.0f}，但账户可用担保现金(折算USD)约 ${cash_free_est:,.0f}（已扣占用）；可能无法再加仓，仅供观察。'

        policy = resolve_alert_policy(POLICY).sell_put
        spread = _row_float(row.get('spread_ratio'), default=None)
        spread_within_high = (
            spread is None
            or spread <= policy.high_spread_max
        )
        if annual >= policy.high_annual and spread_within_high:
            return 'high', SELL_PUT_NOTIFICATION_HIGH
        if annual >= policy.medium_annual:
            return 'medium', SELL_PUT_NOTIFICATION_MEDIUM
        return 'low', SELL_PUT_NOTIFICATION_LOW

    if strategy == STRATEGY_COVERED_CALL:
        # account-aware gating: if no covered capacity, do not promote to high/medium
        cover_avail = _row_int(row.get('cover_avail'), default=0)
        if cover_avail <= 0:
            return 'low', '当前富途可覆盖张数为 0（可能已占用或持仓不足），仅供观察。'

        policy = resolve_alert_policy(POLICY).sell_call
        total = _row_float(row.get('if_exercised_total_return'), default=0.0) or 0.0
        if annual >= policy.high_annual and total >= policy.high_total:
            return 'high', SELL_CALL_NOTIFICATION_HIGH
        if annual >= policy.medium_annual:
            return 'medium', SELL_CALL_NOTIFICATION_MEDIUM
        return 'low', SELL_CALL_NOTIFICATION_LOW

    return None, ''


def _numeric_sort_desc(value: object) -> float:
    parsed = _row_float(value)
    return -parsed if parsed is not None else float("inf")


def _alert_row_sort_key(row: dict[str, Any]) -> tuple[object, ...]:
    strategy = canonical_strategy_id(str(row.get('strategy') or ''))
    symbol = str(row.get('symbol') or '').strip().upper()
    contract = str(row.get('top_contract') or '').strip()
    return (
        _ALERT_STRATEGY_ORDER.get(strategy, 99),
        _numeric_sort_desc(row.get('annualized_return')),
        _numeric_sort_desc(row.get('net_income')),
        symbol,
        contract,
    )


def build_alert_text(summary: pd.DataFrame, *, symbol_display_map: dict[str, str] | None = None) -> str:
    lines: list[str] = ['# Symbols Alerts', '']
    mp = symbol_display_map or {}

    if summary.empty:
        lines.append('无提醒。')
        return '\n'.join(lines) + '\n'

    high_rows: list[tuple[tuple[object, ...], str]] = []
    medium_rows: list[tuple[tuple[object, ...], str]] = []
    low_rows: list[tuple[tuple[object, ...], str]] = []

    for row in summary.to_dict("records"):
        level, comment = classify_alert(row)
        if not level:
            continue
        sym_disp = _disp_symbol(row.get('symbol', ''), mp)
        sym_code = str(row.get('symbol', '')).strip()
        sym_tag = f"[{sym_disp}]({sym_code})" if sym_disp and sym_code and (sym_disp != sym_code) else sym_code

        # Reuse original line builder for all fields/extras, only replace the first field (symbol) with sym_tag.
        parts = top_pick_line(row).split(' | ')
        parts[0] = sym_tag
        line_core = ' | '.join(parts)

        line = f"- {line_core} | {comment}"
        entry = (_alert_row_sort_key(row), line)
        if level == 'high':
            high_rows.append(entry)
        elif level == 'medium':
            medium_rows.append(entry)
        else:
            low_rows.append(entry)

    if high_rows:
        lines.append('## 高优先级')
        lines.extend(line for _key, line in sorted(high_rows, key=lambda item: item[0]))
        lines.append('')

    if medium_rows:
        lines.append('## 中优先级')
        lines.extend(line for _key, line in sorted(medium_rows, key=lambda item: item[0]))
        lines.append('')

    if low_rows:
        lines.append('## 低优先级')
        lines.extend(line for _key, line in sorted(low_rows, key=lambda item: item[0]))
        lines.append('')

    if not (high_rows or medium_rows or low_rows):
        lines.append('无提醒。')
        lines.append('')

    lines.append('## 说明')
    lines.append('提醒模块不会重新做准入筛选；它只是对已通过扫描条件的候选做优先级排序。')
    return '\n'.join(lines) + '\n'


def build_changes_text(current: pd.DataFrame, previous: pd.DataFrame) -> str:
    lines: list[str] = ['# Symbols Changes', '']

    if current.empty and previous.empty:
        lines.append('无变化。')
        return '\n'.join(lines) + '\n'

    if previous.empty:
        lines.append('这是第一份快照，后续运行才会开始比较变化。')
        for row in current.sort_values(['symbol', 'strategy']).to_dict("records"):
            if _row_int(row.get('candidate_count'), default=0) > 0:
                lines.append(f"- 初始记录: {top_pick_line(row)}")
        return '\n'.join(lines) + '\n'

    cur = current.copy()
    prev = previous.copy()
    key_cols = ['symbol', 'strategy']
    merged = cur.merge(prev, on=key_cols, how='outer', suffixes=('_cur', '_prev'))

    changes: list[str] = []
    for row in merged.sort_values(key_cols).to_dict("records"):
        symbol = row['symbol']
        strategy = row['strategy']
        cur_count = _row_int(row.get('candidate_count_cur'), default=0)
        prev_count = _row_int(row.get('candidate_count_prev'), default=0)
        cur_top = _clean_row_text(row.get('top_contract_cur', ''))
        prev_top = _clean_row_text(row.get('top_contract_prev', ''))
        cur_annual = _row_float(row.get('annualized_return_cur'))
        prev_annual = _row_float(row.get('annualized_return_prev'))
        cur_risk = _clean_row_text(row.get('risk_label_cur', ''))
        prev_risk = _clean_row_text(row.get('risk_label_prev', ''))

        if prev_count == 0 and cur_count > 0:
            changes.append(f"- {symbol} {strategy}: 从无候选变为有候选，当前 Top 为 {cur_top or '-'}。")
            continue
        if prev_count > 0 and cur_count == 0:
            changes.append(f"- {symbol} {strategy}: 从有候选变为无候选。")
            continue
        if cur_count <= 0 and prev_count <= 0:
            continue
        if prev_top and cur_top and prev_top != cur_top:
            changes.append(f"- {symbol} {strategy}: Top pick 由 {prev_top} 变为 {cur_top}。")
        if prev_annual is not None and cur_annual is not None:
            diff = cur_annual - prev_annual
            if abs(diff) >= float(POLICY.get('change_annual_threshold', DEFAULT_POLICY['change_annual_threshold'])):
                direction = '上升' if diff > 0 else '下降'
                changes.append(
                    f"- {symbol} {strategy}: 年化从 {pct(prev_annual)} {direction} 到 {pct(cur_annual)}。"
                )
        if prev_risk and cur_risk and prev_risk != cur_risk:
            changes.append(f"- {symbol} {strategy}: 风险标签从 {prev_risk} 变为 {cur_risk}。")

    if not changes:
        lines.append('无显著变化。')
    else:
        lines.extend(changes)

    return '\n'.join(lines) + '\n'


def snapshot_summary(current_path: Path, snapshot_path: Path):
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    if current_path.exists() and current_path.stat().st_size > 0:
        shutil.copyfile(current_path, snapshot_path)
    else:
        pd.DataFrame().to_csv(snapshot_path, index=False)


def _resolve_repo_path(*, repo_base: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = (repo_base / path).resolve()
    return path


def _resolve_previous_summary_path(*, repo_base: Path, previous_summary: str | None, state_dir: str | None) -> Path:
    if state_dir:
        sd = _resolve_repo_path(repo_base=repo_base, value=state_dir)
        return (sd / 'symbols_summary_prev.csv').resolve()
    if previous_summary:
        return _resolve_repo_path(repo_base=repo_base, value=previous_summary)
    return (repo_base / 'output_shared' / 'state' / 'symbols_summary_prev.csv').resolve()


def _load_policy(policy_json: str | None, *, repo_base: Path) -> dict:
    return load_alert_policy(policy_json, repo_base=repo_base, resolve_repo_path_fn=_resolve_repo_path)


def _parse_number_after(note: Any, key: str) -> float:
    txt = str(note)
    if key not in txt:
        return 0.0
    parts = txt.split(key, 1)[1].strip().split()
    if not parts:
        return 0.0
    try:
        parsed = float(parts[0])
    except ValueError:
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _fill_capacity_fields_from_note(current: pd.DataFrame) -> pd.DataFrame:
    """补齐摘要里依赖 note 的衍生字段，保持旧行为。"""
    if current.empty or ('note' not in current.columns):
        return current

    strategies = current['strategy'].astype(str).map(canonical_strategy_id)
    mask = strategies == STRATEGY_COVERED_CALL
    if mask.any():
        for field in ('cover_avail', 'shares_total', 'shares_locked'):
            current.loc[mask, field] = current.loc[mask, 'note'].apply(lambda x, k=field: int(_parse_number_after(x, k)))

    mask2 = strategies == STRATEGY_SELL_PUT
    if mask2.any() and 'cash_secured_used_usd' not in current.columns:
        current.loc[mask2, 'cash_secured_used_usd'] = current.loc[mask2, 'note'].apply(
            lambda x: _parse_number_after(x, 'cash_secured_used_usd')
        )

    return current


def run_alert_engine(
    *,
    summary_input: str = 'output_shared/reports/symbols_summary.csv',
    output: str = 'output_shared/reports/symbols_alerts.txt',
    changes_output: str = 'output_shared/reports/symbols_changes.txt',
    previous_summary: str | None = None,
    state_dir: str | None = None,
    update_snapshot: bool = False,
    policy_json: str | None = None,
) -> dict:
    """执行提醒文本构建，不包含 CLI 参数解析。"""
    global POLICY

    base = Path(__file__).resolve().parents[2]
    POLICY = _load_policy(policy_json, repo_base=base)

    summary_path = _resolve_repo_path(repo_base=base, value=summary_input)
    output_path = _resolve_repo_path(repo_base=base, value=output)
    write_changes = str(changes_output) != '/dev/null'
    changes_path = _resolve_repo_path(repo_base=base, value=changes_output) if write_changes else Path('/dev/null')
    previous_path = _resolve_previous_summary_path(repo_base=base, previous_summary=previous_summary, state_dir=state_dir)

    # The current summary is required; only the previous snapshot is optional.
    current = pd.read_csv(summary_path)
    previous = safe_read_csv(previous_path)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if write_changes:
        changes_path.parent.mkdir(parents=True, exist_ok=True)
    previous_path.parent.mkdir(parents=True, exist_ok=True)

    current = _fill_capacity_fields_from_note(current)

    resolved_state_dir = _resolve_repo_path(repo_base=base, value=state_dir) if state_dir else None
    symbol_display_map = _load_symbol_display_map(base, state_dir=resolved_state_dir)
    alert_text = build_alert_text(current, symbol_display_map=symbol_display_map)
    changes_text = build_changes_text(current, previous)

    output_path.write_text(alert_text, encoding='utf-8')
    if write_changes:
        changes_path.write_text(changes_text, encoding='utf-8')

    if update_snapshot:
        snapshot_summary(summary_path, previous_path)

    return {
        'alert_text': alert_text,
        'changes_text': changes_text,
        'output_path': output_path,
        'changes_path': changes_path,
        'previous_path': previous_path,
        'snapshot_updated': bool(update_snapshot),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Build alert and change text from symbols summary')
    parser.add_argument('--summary-input', default='output_shared/reports/symbols_summary.csv')
    parser.add_argument('--output', default='output_shared/reports/symbols_alerts.txt')
    parser.add_argument('--changes-output', default='output_shared/reports/symbols_changes.txt')
    parser.add_argument('--previous-summary', default=None, help='Previous summary snapshot CSV (default: <state-dir>/symbols_summary_prev.csv)')
    parser.add_argument('--state-dir', default=None, help='[optional] state dir for symbols_summary_prev.csv (overrides --previous-summary when set)')
    parser.add_argument('--update-snapshot', action='store_true')
    parser.add_argument('--policy-json', default=None, help='JSON file for alert policy overrides')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = run_alert_engine(
        summary_input=args.summary_input,
        output=args.output,
        changes_output=args.changes_output,
        previous_summary=args.previous_summary,
        state_dir=args.state_dir,
        update_snapshot=args.update_snapshot,
        policy_json=args.policy_json,
    )

    changes_path = str(result['changes_path'])
    if changes_path != '/dev/null':
        print(result['alert_text'])
        print(f"[DONE] alerts -> {result['output_path']}")
        print(result['changes_text'])
        print(f"[DONE] changes -> {result['changes_path']}")
    if result.get('snapshot_updated'):
        print(f"[DONE] snapshot updated -> {result['previous_path']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
