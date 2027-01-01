from __future__ import annotations

from domain.domain.portfolio_assignment_scenario import POSITION_SIZING_BASIS
from domain.domain.daily_decision_brief import (
    daily_brief_position_risk_alert_identities,
    daily_brief_position_risk_alert_identity,
    daily_brief_position_roll, daily_brief_position_roll_identity, daily_brief_position_roll_is_current,
    daily_brief_roll_notification_identities,
)
from domain.domain.position_risk_alerts import (
    ALERT_DEEP_ITM_PARITY, ALERT_PIN_RISK, ALERT_SAME_DAY_EXPIRY,
)
from domain.domain.short_vol_assessment import CANDIDATE_POSITION_SIZING_BASIS
from domain.domain.close_advice import V4_CLOSE_POLICY_VERSION, has_complete_close_metrics
from src.application.close_advice_display import v4_close_lines
from domain.domain.macro_event_risk import candidate_match_key

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from collections import Counter
import json
import math
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_UTC_TZ = ZoneInfo("UTC")
from src.application.multi_tick_audit import daily_brief_phase
from src.application.report_formatting import attribution_pending_text, native_option_amount, native_option_currency
from src.application.payload_helpers import parse_utc as _parse_datetime

_DEFAULT_MAX_ACTIONS = 5
_DEFAULT_MAX_ROLL_ACTIONS = 3
_DEFAULT_MAX_CANDIDATES = 3
_DEFAULT_MAX_REJECTIONS = 5
_CSP_LOSS_THRESHOLD = "csp_max_loss_nav_warning_threshold"
_DEFAULT_CSP_LOSS_THRESHOLD = 0.01
_MAX_TOTAL_ITEMS = 40
_MAX_MESSAGE_CHARS = 12_000
_SHARED_SELL_PUT_CAPACITY_REMINDER = "多个候选共享同一现金额度，手数不能相加"

# 飞书 post 消息的 md 标签会把纯空行折叠掉，段落之间没有可视间距；
# 用零宽空格撑出可见空行（不是空白字符，不会被渲染端或 str.strip() 移除）。
_VISIBLE_BLANK_LINE = "\u200b"


class _Block(str):
    """A complete display unit; string compatibility preserves the card-block API."""

    def __new__(
        cls, text: str, tier: str = "status", rank: int = 0,
        removable: bool = False, *, identities: Iterable[str] = (),
        summary_family: str = "",
        sizing_gap: Mapping[str, Any] | None = None,
        sizing_family: str = "",
    ) -> _Block:
        block = super().__new__(cls, text)
        block.tier = tier
        block.rank = rank
        block.removable = removable
        block.identities = tuple(identity for identity in identities if identity)
        block.summary_family = summary_family
        block.warning_lots = []
        block.plain_text = text
        block.sizing_gap = dict(sizing_gap) if isinstance(sizing_gap, Mapping) else None
        block.sizing_family = sizing_family
        return block

    @property
    def text(self) -> str:
        return str(self)


def _clone_block_with_text(block: _Block, *, text: str, plain_text: str) -> _Block:
    cloned = _Block(
        text,
        block.tier,
        block.rank,
        block.removable,
        identities=block.identities,
        summary_family=block.summary_family,
        sizing_gap=block.sizing_gap,
        sizing_family=block.sizing_family,
    )
    cloned.warning_lots = list(block.warning_lots)
    cloned.plain_text = plain_text
    return cloned


def _flatten_single_line(text: Any) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


_SIZING_PM_MARKERS = (
    "pm non_futu",
    "pm non-futu",
    "portfolio-management",
    "portfolio_management_",
    "pm holding",
)
_SIZING_BROKER_BASELINE_MARKERS = (
    "broker_cash_snapshot_unavailable",
    "futu_cash_snapshot_unavailable",
    "cash_asset_balance_unavailable",
    "broker_positions_unavailable",
    "futu cash or stock snapshot",
    "futu cash snapshot",
    "futu stock snapshot",
    "longbridge total cash",
    "position_sizing_evidence_missing",
    "sizing_evidence_read_failed",
    "broker capacity authority unavailable",
    "futu portfolio",
    "broker portfolio",
    "futu_portfolio_",
    "broker_portfolio_",
)
_SIZING_FX_MARKERS = ("fx_evidence_missing", "cash_fx_evidence_missing")
_SIZING_DIRECT_QUOTE_MARKERS = (
    "futu quote unavailable",
    "futu quote read failed",
    "quote route unavailable",
)
_SIZING_QUOTE_CONFLICT_MARKERS = (
    "native_price_missing",
    "quote_currency_mismatch",
)
_SIZING_QUOTE_MISSING_MARKERS = (
    "quote_missing",
)
_SIZING_PM_VETO_NON_PM_MARKERS = (
    "assignment_positions_unavailable",
    "option_close_settlement_pending",
    "option_lifecycle_conflict",
    "option_state_warning",
    "candidate_net_premium_missing",
    "terminal_baseline_missing",
    "assignment_inputs_missing",
    "assignment_row_invalid",
    "holding_quantity_missing",
    "portfolio evidence is stale",
    "portfolio evidence freshness",
    "portfolio evidence is not trusted",
    "portfolio evidence trust status",
    "portfolio evidence account scope mismatch",
    "portfolio evidence snapshot identity",
    "portfolio evidence success",
    "portfolio evidence schema",
    "portfolio evidence status",
)


def _has_valid_raw_capacity(candidate: Mapping[str, Any]) -> bool:
    capacity = candidate.get("capacity")
    if not isinstance(capacity, Mapping):
        return False
    if str(capacity.get("status") or "").strip().lower() == "unavailable":
        return False
    raw = capacity.get("contracts_available")
    if raw is None or isinstance(raw, bool):
        return False
    # Must also pass the card display finite-float parser so promise never contradicts "最多手数暂不可用" (e.g. "1e400").
    if _number(raw) is None:
        return False
    if isinstance(raw, int):
        return raw >= 0
    if isinstance(raw, float):
        return math.isfinite(raw) and raw >= 0 and raw.is_integer()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return False
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            return False
        return dec.is_finite() and dec >= 0 and dec == dec.to_integral_value()
    return False


def _classify_candidate_sizing_gap(
    values: Mapping[str, Any],
    *,
    is_current_basis: bool,
    has_valid_capacity: bool,
) -> dict[str, Any] | None:
    """Classify a candidate's Position Sizing unavailability from shape, NAVs and reason tokens."""
    existing_key = (
        "symbol_concentration_after_existing_assignments"
        if is_current_basis
        else "symbol_concentration_after_existing_puts"
    )
    c_cur = _number(values.get("symbol_concentration_current"))
    c_ex = _number(values.get(existing_key))
    c_after = _number(values.get("symbol_concentration_after"))
    if c_cur is not None and c_ex is not None and c_after is not None:
        return None

    nav_cur = _number(values.get("portfolio_nav_cny"))
    nav_ex = _number(values.get("portfolio_nav_after_existing_assignments_cny"))
    nav_after = _number(values.get("portfolio_nav_after_candidate_assignment_cny"))

    non_pos_cur = c_cur is None and nav_cur is not None and nav_cur <= 0
    non_pos_ex = c_ex is None and nav_ex is not None and nav_ex <= 0
    non_pos_after = c_after is None and nav_after is not None and nav_after <= 0
    unk_cur = c_cur is None and nav_cur is None
    unk_ex = c_ex is None and nav_ex is None
    unk_after = c_after is None and nav_after is None

    # Form 2: All missing items have known non-positive scenario NAV (cross-zero v3 semantics).
    if (non_pos_cur or non_pos_ex or non_pos_after) and not (unk_cur or unk_ex or unk_after):
        scope = "account" if (non_pos_cur and non_pos_ex and non_pos_after) else "candidate"
        return {
            "scope": scope,
            "code": "non_positive_net_assets",
            "text": "对应情景净资产非正，占比不适用",
            "pm_only_with_capacity": False,
        }

    raw_reason = _flatten_single_line(values.get("concentration_unavailable_reason"))
    tokens = [part.strip() for part in raw_reason.split(";") if part.strip()]
    lowered_tokens = [token.lower() for token in tokens]
    if not tokens:
        if is_current_basis and unk_cur and unk_ex and unk_after:
            return {
                "scope": "account",
                "code": "partial_valuation",
                "text": "部分估值数据暂不完整",
                "pm_only_with_capacity": False,
            }
        # Legacy snapshot without current sizing basis or partial-missing without reason metadata:
        # keep an opaque gap marker so multi-card group unanimity never falsely upgrades sibling
        # PM cards to an account-wide promise, while omitting any fabricated per-card reason line.
        return {
            "scope": "candidate",
            "code": "legacy_no_reason",
            "text": "",
            "pm_only_with_capacity": False,
        }

    # Form 1: Baseline NAV is unknown and all three scenarios are missing.
    if unk_cur and unk_ex and unk_after:
        has_pm = any(any(m in t for m in _SIZING_PM_MARKERS) for t in lowered_tokens)
        has_broker = any(any(m in t for m in _SIZING_BROKER_BASELINE_MARKERS) for t in lowered_tokens)
        has_fx = any(any(m in t for m in _SIZING_FX_MARKERS) for t in lowered_tokens)
        has_direct_quote = any(any(m in t for m in _SIZING_DIRECT_QUOTE_MARKERS) for t in lowered_tokens)
        has_quote_conflict = any(any(m in t for m in _SIZING_QUOTE_CONFLICT_MARKERS) for t in lowered_tokens)
        has_quote_missing = any(any(m in t for m in _SIZING_QUOTE_MISSING_MARKERS) for t in lowered_tokens)
        has_pm_veto = any(any(m in t for m in _SIZING_PM_VETO_NON_PM_MARKERS) for t in lowered_tokens)

        # PM partial on a non-Futu stock only cascades `<sym>:quote_missing` / `market_value_missing`;
        # treat as pure PM non-Futu ONLY when no independent broker/FX/direct-quote/quote-conflict/option/quality gap coexists.
        if (
            has_pm
            and not has_broker
            and not has_fx
            and not has_direct_quote
            and not has_quote_conflict
            and not has_pm_veto
        ):
            return {
                "scope": "account",
                "code": "pm_non_futu",
                "text": "非富途持仓估值暂不完整",
                "pm_only_with_capacity": bool(has_valid_capacity),
            }
        # Separate Form 1 root-cause classification from PM-promise veto so derived domain quality
        # tokens (e.g. missing schema/freshness/snapshot on sizing_evidence_read_failed) never degrade
        # a single known broker_baseline root cause into generic partial_valuation.
        has_quote = has_direct_quote or has_quote_conflict or (has_quote_missing and not has_broker and not has_fx)
        active_buckets = [
            name
            for name, present in (
                ("pm_non_futu", has_pm),
                ("broker_baseline", has_broker),
                ("fx", has_fx),
                ("quote", has_quote),
            )
            if present
        ]
        if active_buckets == ["broker_baseline"]:
            return {
                "scope": "account",
                "code": "broker_baseline",
                "text": "账户现金或持仓基线暂不可用",
                "pm_only_with_capacity": False,
            }
        if active_buckets == ["fx"]:
            return {
                "scope": "account",
                "code": "fx",
                "text": "汇率数据暂不可用",
                "pm_only_with_capacity": False,
            }
        if active_buckets == ["quote"]:
            return {
                "scope": "account",
                "code": "quote",
                "text": "部分持仓现价暂不可用",
                "pm_only_with_capacity": False,
            }
        return {
            "scope": "account",
            "code": "partial_valuation",
            "text": "部分估值数据暂不完整",
            "pm_only_with_capacity": False,
        }

    # Form 3: Current is available, existing & candidate assignment scenarios are unknown.
    if c_cur is not None and unk_ex and unk_after:
        if any(t == "assignment_positions_unavailable" for t in lowered_tokens):
            return {
                "scope": "account",
                "code": "assignment_positions_unavailable",
                "text": "期权持仓快照暂不可用，指派后占比暂缺",
                "pm_only_with_capacity": False,
            }
        has_opt_state = any(
            any(m in t for m in ("option_close_settlement_pending", "option_lifecycle_conflict", "option_state_warning"))
            for t in lowered_tokens
        )
        has_terminal = any("terminal_baseline_missing" in t for t in lowered_tokens)
        if has_opt_state and not has_terminal:
            return {
                "scope": "candidate",
                "code": "option_state",
                "text": "该标的存量期权待结算或状态待核实",
                "pm_only_with_capacity": False,
            }
        if has_terminal and not has_opt_state:
            return {
                "scope": "candidate",
                "code": "terminal_baseline_missing",
                "text": "该券商终局资产基线暂缺",
                "pm_only_with_capacity": False,
            }
        return {
            "scope": "candidate",
            "code": "assignment_inputs_missing",
            "text": "指派测算要素暂缺",
            "pm_only_with_capacity": False,
        }

    # Form 4: Current and existing are available, only candidate assignment is unknown.
    if c_cur is not None and c_ex is not None and unk_after:
        has_prem = any("candidate_net_premium_missing" in t for t in lowered_tokens)
        has_terminal = any("terminal_baseline_missing" in t for t in lowered_tokens)
        has_inputs = any("assignment_inputs_missing" in t for t in lowered_tokens)
        if has_prem and not has_terminal and not has_inputs:
            return {
                "scope": "candidate",
                "code": "candidate_net_premium_missing",
                "text": "该候选净权利金暂缺",
                "pm_only_with_capacity": False,
            }
        if has_terminal and not has_prem and not has_inputs:
            return {
                "scope": "candidate",
                "code": "terminal_baseline_missing",
                "text": "该券商终局资产基线暂缺",
                "pm_only_with_capacity": False,
            }
        return {
            "scope": "candidate",
            "code": "assignment_inputs_missing",
            "text": "指派测算要素暂缺",
            "pm_only_with_capacity": False,
        }

    # Mixed non-positive + unknown or other partial shape.
    return {
        "scope": "candidate",
        "code": "partial_valuation",
        "text": "部分估值数据暂不完整",
        "pm_only_with_capacity": False,
    }


def _resolve_visible_sizing_explanations(
    gaps_by_key: Sequence[tuple[Any, Mapping[str, Any] | None]],
) -> tuple[str | None, dict[Any, str]]:
    """Resolve either one shared 2-line account notice or per-candidate short lines."""
    present = [(key, gap) for key, gap in gaps_by_key if isinstance(gap, Mapping)]
    if not present:
        return None, {}
    first = present[0][1]
    all_same_account_gap = (
        first.get("scope") == "account"
        and all(
            gap.get("scope") == "account"
            and gap.get("code") == first.get("code")
            and gap.get("text") == first.get("text")
            for _, gap in present
        )
    )
    if all_same_account_gap:
        text = _flatten_single_line(first.get("text"))
        if first.get("code") == "pm_non_futu" and all(bool(gap.get("pm_only_with_capacity")) for _, gap in present):
            detail = f"{text}，不影响开仓可用手数。"
        else:
            detail = f"{text}。"
        return f"Position Sizing · 暂不可用\n{detail}", {}

    per_item: dict[Any, str] = {}
    for key, gap in present:
        text = _flatten_single_line(gap.get("text"))
        if not text:
            continue
        per_item[key] = f"暂缺原因：{text}。"
    return None, per_item


def _attach_optional_sizing_explanations(
    kept_blocks: list[_Block],
    *,
    max_chars: int,
    fits: Callable[[list[_Block]], bool] | None = None,
) -> list[_Block]:
    """Attach Position Sizing explanations ONLY if baseline cards, identities and omissions stay intact."""
    affected = [
        (idx, block.sizing_gap)
        for idx, block in enumerate(kept_blocks)
        if block.sizing_gap is not None
    ]
    if not affected:
        return kept_blocks
    account_notice, per_block_notes = _resolve_visible_sizing_explanations(affected)
    if account_notice is None and not per_block_notes:
        return kept_blocks

    augmented = list(kept_blocks)
    if account_notice is not None:
        first_idx = affected[0][0]
        first_family = kept_blocks[first_idx].sizing_family
        insert_idx = first_idx
        if first_family and first_family in _STRATEGY_LABELS:
            heading_candidates = {
                f"## {_STRATEGY_LABELS[first_family]}",
                f"【{_STRATEGY_LABELS[first_family]}】",
            }
            for probe in range(first_idx - 1, -1, -1):
                if str(kept_blocks[probe]) in heading_candidates:
                    insert_idx = probe
                    break
        notice_block = _Block(account_notice, "aux", removable=False)
        notice_block.plain_text = account_notice
        augmented.insert(insert_idx, notice_block)
    else:
        for idx, note_line in per_block_notes.items():
            block = kept_blocks[idx]
            augmented[idx] = _clone_block_with_text(
                block,
                text=f"{block}\n{note_line}",
                plain_text=f"{block.plain_text}\n{note_line}",
            )

    markdown_body = "\n\n".join(str(block) for block in augmented)
    plain_body = "\n\n".join(block.plain_text for block in augmented)
    if len(markdown_body) <= max_chars and len(plain_body) <= max_chars and (fits is None or fits(augmented)):
        return augmented
    return kept_blocks


def _budget_omission(removed: list[_Block]) -> _Block:
    labels = {"aux": "\u8f85\u52a9\u4fe1\u606f", "info": "\u77e5\u60c5\u5361", "candidate": "\u5f00\u4ed3\u5361", "action": "\u6301\u4ed3\u52a8\u4f5c\u5361"}
    counts = [f"{sum(block.tier == tier for block in removed)} \u6761{label}"
              for tier, label in labels.items() if any(block.tier == tier for block in removed)]
    return _Block("\u5c55\u793a\u8303\u56f4\uff5c\u6b63\u6587\u5927\u5c0f\u9650\u5236\uff1a\u64a4\u53bb " + "\u3001".join(counts)
                  + "\uff1b\u5b8c\u6574\u7ed3\u679c\u53ef\u6309\u672c\u6b21\u8d26\u6237\u3001\u5e02\u573a\u548c\u6570\u636e\u65f6\u95f4\u67e5\u8be2\u3002", "omission")


def _fit_blocks(
    blocks: list[_Block], max_chars: int, *,
    fits: Callable[[list[_Block]], bool] | None = None,
) -> tuple[list[_Block], list[_Block], bool]:
    """Remove complete lowest-priority units, counting the final notice too."""
    kept = list(blocks)
    removed: list[_Block] = []
    priorities = {"aux": 0, "info": 1, "candidate": 2, "action": 3}
    order = sorted(
        (index for index, block in enumerate(blocks)
         if block.removable and block.tier in priorities),
        key=lambda index: (priorities[blocks[index].tier], blocks[index].rank, index),
    )
    for index in [None, *order]:
        if index is not None:
            removed.append(blocks[index])
            # Repeated text can represent distinct cards; remove by original index.
            removed_indices = set(order[:len(removed)])
            kept = [block for position, block in enumerate(blocks) if position not in removed_indices]
        result = [*kept, _budget_omission(removed)] if removed else kept
        if len("\n\n".join(result)) <= max_chars and (fits is None or fits(result)):
            return result, removed, False
    return result, removed, True


def _require_fitted_blocks(blocks: list[_Block]) -> list[_Block]:
    kept, _removed, truncated_hard = _fit_blocks(blocks, _MAX_MESSAGE_CHARS)
    if truncated_hard:
        raise ValueError("render_unavailable: required Daily Brief blocks exceed the message budget")
    return kept

_MARKET_LABELS = {"US": "美股", "HK": "港股", "CN": "A股"}
_MARKET_TIMEZONES = {"US": "America/New_York", "HK": "Asia/Hong_Kong", "CN": "Asia/Shanghai"}
_MARKET_TIME_LABELS = {"US": "美东", "HK": "香港", "CN": "北京时间"}
_STRATEGY_LABELS = {
    "sell_put": "CSP",
    "short_put": "CSP",
    "covered_call": "CC",
    "combo_yield": "组合增强",
    "wheel": "Wheel",
}
_OPTION_LABELS = {"put": "Put", "call": "Call"}
_EVENT_TYPE_LABELS = {"earnings": "财报", "ex_dividend": "除息", "split": "拆股"}
_COMBO_LEG_LABELS = {
    "funding_put": "Put 侧",
    "sell_put": "Put 侧",
    "put": "Put 侧",
    "participation_call": "Call 侧",
    "covered_call": "Call 侧",
    "call": "Call 侧",
}
_CLOSE_RECOMMENDATION_LABELS = {
    "close": "建议平仓",
    "hold": "继续观察",
    "not_evaluable": "暂无法评估（证据不足）",
}
_PARTIAL_DATA_REASON_TEXT = {
    "net_premium_cny_unavailable": "人民币净权利金无法计算",
    "term_matched_rv_unavailable": "期限匹配的已实现波动率（RV）证据不可用",
}
# 变化行按（分组名, 策略族）聚合计数，分组名决定末尾选用哪一句汇总文案；
# 其余变化类型各自单独成行，故不在此表内。action 级增删（第二张表）只在
# 动作本身是候选开仓动作时才计数，见 _candidate_change_group。
_CANDIDATE_GROUP_BY_CHANGE_TYPE = {
    "candidate_added": "candidate_added",
    "candidate_priority_upgraded_to_p0": "candidate_priority_changed",
    "candidate_priority_downgraded": "candidate_priority_changed",
}
_CANDIDATE_GROUP_BY_ACTION_CHANGE_TYPE = {
    "action_added": "candidate_added",
    "action_invalidated": "candidate_invalidated",
    "priority_upgraded_to_p0": "candidate_priority_changed",
    "priority_downgraded": "candidate_priority_changed",
    "priority_changed": "candidate_priority_changed",
}


@dataclass
class _RenderBudget:
    remaining: int = _MAX_TOTAL_ITEMS

    def take(self, rows: Iterable[Any], limit: int) -> list[Any]:
        count = max(0, min(int(limit), self.remaining))
        selected = list(rows)[:count]
        self.remaining -= len(selected)
        return selected


def _include_macro_for_delivery(delivery_kind: str, *, blocked: bool) -> bool:
    return not blocked and delivery_kind in {"fixed_report", "query"}


def _macro_context(brief: Mapping[str, Any]) -> Mapping[str, Any]:
    context = brief.get("macro_risk_context")
    return context if isinstance(context, Mapping) else {}


def _macro_silent(brief: Mapping[str, Any]) -> bool:
    exposure = _macro_context(brief).get("portfolio_exposure") or {}
    candidates = brief.get("candidates") or {}
    return (exposure.get("confirmed_empty") is True and not brief.get("positions")
            and not any(candidates.values()) and not brief.get("wheel_batches"))


def _macro_events(brief: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if _macro_silent(brief):
        return []
    return [event for event in _macro_context(brief).get("active_events") or []
            if isinstance(event, Mapping)]


def _macro_event_name(event: Mapping[str, Any]) -> str:
    return {"fomc_rate_decision": "FOMC", "us_cpi": "CPI", "us_nfp": "非农",
            "us_pce": "核心 PCE"}.get(str(event.get("event_code")), str(event.get("title_cn") or ""))


def _macro_event_relative(brief: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    try:
        event_date = datetime.fromisoformat(str(event.get("event_market_date"))).date()
        market_date = datetime.fromisoformat(str(brief.get("market_trading_date"))).date()
    except ValueError:
        return "明晚" if event.get("stage") == "pre_t1" else "今夜"
    days = (event_date - market_date).days
    return "今夜" if days == 0 else "明晚" if days == 1 else event_date.strftime("%m-%d")


def _macro_event_phrase(brief: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    return _macro_event_relative(brief, event) + " " + _macro_event_name(event)


def _macro_headline(brief: Mapping[str, Any]) -> str:
    if _macro_silent(brief):
        return ""
    context = _macro_context(brief)
    events = _macro_events(brief)
    if not events:
        return "宏观｜日历待更新" if context.get("status") == "unavailable" else ""
    parts = []
    for event in events:
        scheduled = _parse_datetime(event.get("scheduled_at_utc"))
        if scheduled is None:
            continue
        time = scheduled.astimezone(_SHANGHAI_TZ).strftime("%H:%M")
        relative = _macro_event_relative(brief, event)
        name = _macro_event_name(event)
        sep = "（含点阵图）" if event.get("has_sep") else ""
        parts.append(f"{relative} {time} {name}{sep}")
    return "宏观｜" + "；".join(parts) if parts else ""


def _macro_candidate_notes(brief: Mapping[str, Any], row: Mapping[str, Any]) -> list[str]:
    events = _macro_events(brief)
    if brief.get("actionability") == "blocked" or not events:
        return []
    guidance = (_macro_context(brief).get("candidate_guidance") or {}).get("sell_put") or []
    event_by_id = {event.get("event_id"): event for event in events}
    for item in guidance:
        if not isinstance(item, Mapping):
            continue
        with_contract = bool(item.get("contract_symbol") and row.get("contract_symbol"))
        if candidate_match_key(item, include_contract=with_contract) != candidate_match_key(row, include_contract=with_contract):
            continue
        event = event_by_id.get(item.get("event_id"))
        days = item.get("days_after_event")
        crossing = item.get("short_expiry_crossing") and event is not None and days is not None
        if crossing and item.get("cash_tight"):
            return [f"⚠️ 跨{_macro_event_phrase(brief, event)}（+{days}天）且现金偏紧，慎开短腿"]
        if crossing:
            return [f"⚠️ 跨{_macro_event_phrase(brief, event)} 到期（+{days}天），慎开短腿"]
        if item.get("cash_tight"):
            return ["⚠️ 宏观窗口现金偏紧，控仓位"]
    return []


def _macro_position_crossing(brief: Mapping[str, Any], group: list[Mapping[str, Any]]) -> str:
    events = {event.get("event_id"): event for event in _macro_events(brief)}
    lot_ids = {lot for row in group if (lot := str(row.get("position_lot_id") or "").strip())}
    exposure = _macro_context(brief).get("portfolio_exposure") or {}
    for position in exposure.get("exposed_positions") or []:
        if str(position.get("lot_id") or "").strip() not in lot_ids:
            continue
        event = events.get(position.get("event_id"))
        days = position.get("days_after_event")
        if event is not None and days is not None:
            return f"跨{_macro_event_phrase(brief, event)}（+{days}天）"
    return ""


def _macro_fact_reviews(brief: Mapping[str, Any]) -> list[dict[str, str]]:
    events = {event.get("event_id"): event for event in _macro_events(brief)}
    action_lots = {lot for row in brief.get("positions") or []
                   if isinstance(row, Mapping) and _position_has_advice(row)
                   and (lot := str(row.get("position_lot_id") or "").strip())}
    exposure = _macro_context(brief).get("portfolio_exposure") or {}
    out = []
    seen = set()
    for position in exposure.get("exposed_positions") or []:
        lot_id = str(position.get("lot_id") or "").strip()
        event = events.get(position.get("event_id"))
        if not lot_id or not position.get("pressure") or lot_id in action_lots or lot_id in seen or event is None:
            continue
        seen.add(lot_id)
        symbol = str(position.get("symbol") or "")
        strike = _decimal(position.get("strike"))
        title = f"{symbol} {_upper(position.get('option_type'))} {_decimal_text(strike) if strike is not None else ''}".strip()
        parts = [f"+{position['days_after_event']}天"]
        distance = _number(position.get("strike_distance_rel"))
        if distance is not None:
            parts.append(f"距行权价 {distance:+.1%}")
        residual = position.get("residual_value") or {}
        capture = _number(residual.get("net_capture_ratio"))
        if residual.get("status") != "unavailable" and capture is not None:
            parts.append(f"已兑现 {capture:.0%}")
        hint = "，可评估落袋" if residual.get("status") in {"close_recommended", "thin_residual_hint"} else ""
        out.append({"lot_id": lot_id, "contract_label": title,
                    "summary": f"{' · '.join(parts)} — 跨 {_macro_event_name(event)}{hint}"})
    if len(out) > 5:
        return [*out[:5], {"lot_id": "", "contract_label": "",
                          "summary": f"另有 {len(out) - 5} 笔跨事件持仓，请查账户明细。"}]
    return out


def _macro_review_line(item: Mapping[str, Any], *, markdown: bool = True) -> str:
    label = str(item.get("contract_label") or "")
    summary = str(item.get("summary") or "")
    if not label:
        return summary
    return (f"**{label}**" if markdown else label) + "｜" + summary


def _macro_funds_notes(brief: Mapping[str, Any]) -> list[str]:
    if not _macro_events(brief):
        return []
    exposure = _macro_context(brief).get("portfolio_exposure") or {}
    coverage = exposure.get("assignment_coverage") or {}
    call = exposure.get("short_call_coverage") or {}
    notes = []
    put_unavailable = "宏观接货｜接货覆盖暂无法核验，请查账户明细"
    if coverage.get("status") == "tight_or_deficit":
        raw_amounts = coverage.get("near_expiry_put_notional_by_currency")
        amounts = _currency_amounts(raw_amounts)
        positive = {currency: amount for currency, amount in amounts.items() if amount > 0}
        if not isinstance(raw_amounts, Mapping) or len(amounts) != len(raw_amounts):
            notes.append(put_unavailable)
        elif positive:
            cny = _number(coverage.get("near_expiry_put_notional_cny"))
            if cny is not None and cny > 0:
                label, amount = "宏观接货（折CNY）", _currency_money("CNY", cny)
            else:
                label, amount = "宏观接货", " + ".join(
                    _currency_money(currency, value) for currency, value in positive.items())
            ratio = _number(coverage.get("effective_ratio_cny"))
            notes.append(f"{label}｜7日内到期 Put 接货 {amount}，有效覆盖 {ratio:.2f}x（偏紧）"
                         if ratio is not None else put_unavailable)
        # Whole-account cash can be tight while all Put expiries are outside the window.
    elif coverage.get("status") == "unavailable":
        notes.append(put_unavailable)
    if call.get("status") == "oversubscribed":
        symbols = "、".join(call.get("symbols") or [])
        scope = f"（{symbols}）" if symbols else ""
        notes.append(f"宏观正股｜Short Call 正股覆盖超额{scope}，请核查持仓")
    elif call.get("status") == "unavailable":
        notes.append("宏观正股｜Short Call 正股覆盖暂无法核验，请查账户明细")
    return notes


def build_daily_brief_user_view(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any] | None = None,
    delivery_kind: str = "full",
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project canonical audit facts into an allowlisted user-facing view."""

    cfg = resolve_daily_brief_render_limits(limits)
    ctx = dict(context or {})
    market = _upper(brief.get("market"))
    ctx.setdefault("market", market)
    account = _lower(brief.get("account")) or "-"
    actionability = _lower(brief.get("actionability"))
    normalized_diff = dict(diff or {})
    phase = _phase_label(
        actionability=actionability,
        delivery_kind=delivery_kind,
        diff=normalized_diff,
        context=ctx,
    )
    scheduled_batch = _scheduled_batch_label(
        ctx,
        market=market,
        display_in_user_timezone=delivery_kind == "fixed_report",
    )
    if delivery_kind == "fixed_report" and scheduled_batch:
        phase_line = f"{scheduled_batch} 批次"
    else:
        phase_line = phase
        if scheduled_batch and delivery_kind not in {"candidate_alert", "query"}:
            phase_line += f" · {scheduled_batch} 批次"
    recovery_scan = _parse_datetime(ctx.get("recovery_scan_at_utc"))
    if delivery_kind == "fixed_report" and ctx.get("recovery_original_target") and recovery_scan:
        user_tz = _safe_zoneinfo(str(ctx.get("user_timezone") or "Asia/Shanghai"))
        phase_line = f"{scheduled_batch} 批次恢复补报 · {recovery_scan.astimezone(user_tz).strftime('%H:%M')} 扫描"

    plan, selection = _selection_plan(
        brief, normalized_diff, cfg, _RenderBudget(cfg["max_total_items"]),
        now_utc=_parse_datetime(ctx.get("query_time_utc") or ctx.get("advice_time_utc")
                                or brief.get("generated_at_utc")),
        next_fixed_report_at_utc=ctx.get("next_fixed_report_at_utc"),
        delivery_kind=delivery_kind,
    )
    position_views = _position_views(brief, plan=plan, include_macro=_include_macro_for_delivery(
        delivery_kind, blocked=actionability == "blocked"))
    position_total = selection["position_total"]
    position_actionable_total = selection["position_actionable_total"]
    position_review_total = selection["position_review_total"]
    threshold = _number(cfg.get(_CSP_LOSS_THRESHOLD, brief.get(_CSP_LOSS_THRESHOLD)))
    candidate_views, selected_candidate_rows = _candidate_views(
        brief, plan=plan,
        loss_threshold=threshold if threshold is not None and threshold > 0 else _DEFAULT_CSP_LOSS_THRESHOLD,
        include_macro=actionability != "blocked"
        and delivery_kind in {"fixed_report", "query", "candidate_alert"})
    candidate_omissions = list(selection["candidate_omissions"])
    candidate_omissions.extend(selection["position_omissions"])
    wheel_batches = _wheel_batch_views(
        brief,
        diff=normalized_diff,
        delivery_kind=delivery_kind,
        selected_rows=selection["wheel_rows"],
    )
    capacity, reminders = _capacity_views(brief, selected_rows=selected_candidate_rows)
    reminders.extend(_wheel_gap_reminders(brief))
    fixed_report_reminders = list(reminders)
    funds = _fund_views(brief)
    funds.extend(_settlement_pending_reminders(brief))
    strategy_failure_items = _strategy_failure_items(brief)
    reminders.extend(_strategy_failure_reminders(strategy_failure_items))
    reminders.extend(_strategy_data_gap_reminders(brief))
    evidence_holds = [
        item
        for item in brief.get("actions") or []
        if isinstance(item, Mapping)
        and _lower(item.get("evidence_state")) == "unavailable"
        and _lower(item.get("state")) == "observe"
    ]
    partial_data_gaps = [
        item
        for item in brief.get("data_gaps") or []
        if isinstance(item, Mapping)
        and _lower(item.get("reason")) == "opening_candidate_strategy_partial_data"
    ]
    settlement_reminders = _settlement_pending_reminders(brief)
    other_partial_data = any(
        _lower(item.get("reason_code")) != "option_close_settlement_pending"
        for item in partial_data_gaps
    )
    hold_reminders = _group_symbol_notices([
        (_upper(item.get("symbol")) or "相关标的",
         f"{_STRATEGY_LABELS.get(_lower(item.get('strategy_family')), '候选')} 行情不可用，相关旧候选暂不可作为操作参考")
        for item in evidence_holds
    ])
    reminders.extend(hold_reminders)
    fixed_report_reminders.extend(hold_reminders)
    fixed_report_reminders.extend(
        _fixed_report_error_reminders(
            brief,
            strategy_failure_items=strategy_failure_items,
        )
    )
    candidate_empty_by_family: dict[str, str] = {}
    candidate_source = brief.get("candidates")
    candidate_source = candidate_source if isinstance(candidate_source, Mapping) else {}
    for family in ("sell_put", "covered_call"):
        if not selected_candidate_rows.get(family) and any(
            isinstance(row, Mapping) for row in candidate_source.get(family) or []
        ):
            candidate_empty_by_family[family] = "本消息未展开策略候选。"
            continue
        family_gaps = [
            item for item in brief.get("data_gaps") or []
            if isinstance(item, Mapping)
            and _lower(item.get("strategy_family")) in {"", family}
        ]
        family_holds = [
            item for item in [*partial_data_gaps, *evidence_holds]
            if _lower(item.get("strategy_family")) == family
        ]
        family_failures = [
            item for item in strategy_failure_items if item["family"] == family
        ]
        # Symbol-scoped holds do not make the whole family unevaluable.
        # An empty partial scan is still distinct from a clean zero result.
        unscoped_gaps = [item for item in family_gaps if not item.get("symbol")]
        if (
            _fixed_report_error_reminders(
                {"data_gaps": unscoped_gaps},
                strategy_failure_items=[
                    item for item in family_failures if not item["symbol"]
                ],
            )
            or any(not item.get("symbol") for item in family_holds)
            or any(
                _lower(item.get("reason")) == "opening_candidate_strategy_data_unavailable"
                for item in unscoped_gaps
            )
        ):
            candidate_empty_by_family[family] = "候选数据不完整，暂无法评估"
        elif family_holds or _fixed_report_error_reminders(
            {"data_gaps": family_gaps},
            strategy_failure_items=family_failures,
        ):
            candidate_empty_by_family[family] = "暂无可推荐合约"
        else:
            candidate_empty_by_family[family] = "暂无合适合约"
    view = {
        "account": account,
        "market": market,
        "market_label": _MARKET_LABELS.get(market, "市场"),
        "phase_line": phase_line,
        "data_as_of": _data_as_of_label(brief, context=ctx),
        "planning_notice": ("当前已不在可执行时段，仅供规划参考。" if actionability == "planning_only" else ""),
        "blocked": actionability == "blocked",
        "blocked_summary": _blocked_summary(brief),
        "scan_status": (_fixed_scan_status(brief, normalized_diff)
                        if delivery_kind == "fixed_report" and not (
                            partial_data_gaps or evidence_holds or strategy_failure_items
                            or selection["position_not_evaluable_total"]
                        ) else ""),
        "change_summaries": _change_summaries(normalized_diff, market=market),
        "candidates": candidate_views,
        "candidate_omissions": candidate_omissions,
        "candidate_empty_by_family": candidate_empty_by_family,
        "candidate_empty_summary": (
            _candidate_empty_summary_for_failures(
                strategy_failure_items,
                partial_data=bool(partial_data_gaps),
                evidence_holds=bool(evidence_holds),
            )
            if strategy_failure_items
            else (
                "本轮行情不可用，旧候选暂不可作为操作参考。"
                if evidence_holds
                else (
                    "本轮暂无可推荐合约。"
                    if settlement_reminders and not other_partial_data
                    else (
                        "本轮部分数据不可用，候选结果不完整。"
                        if partial_data_gaps
                        else "本轮暂无符合条件的候选。"
                    )
                )
            )
        ),
        "wheel_batches": wheel_batches,
        "position_risk_alerts": _collect_position_risk_alert_views(brief),
        "positions": position_views,
        "position_total": position_total,
        "position_source_unavailable": any(
            isinstance(gap, Mapping) and gap.get("strategy_family") == "close_advice"
            for gap in brief.get("data_gaps") or []
        ),
        "position_actionable_total": position_actionable_total,
        "position_review_total": position_review_total,
        "position_hold_total": selection["position_hold_total"],
        "position_not_evaluable_total": selection["position_not_evaluable_total"],
        "selection_omissions": [*selection["position_omissions"], *selection["candidate_omissions"]],
        "budget_notes": selection["budget_notes"],
        "funds": funds,
        "capacity": capacity,
        "reminders": reminders,
        "fixed_report_reminders": fixed_report_reminders,
        "attribution_pending": list(brief.get("attribution_pending") or []),
        "attribution_read_error": brief.get("attribution_read_error"),
        "attribution_reminders": (
            _attribution_context(brief, ctx)
            if delivery_kind in {"fixed_report", "candidate_alert"} else None
        ),
    }
    include_macro = _include_macro_for_delivery(delivery_kind, blocked=view["blocked"])
    view["macro_headline"] = _macro_headline(brief) if include_macro else ""
    view["macro_fact_reviews"] = _macro_fact_reviews(brief) if include_macro else []
    view["macro_funds_notes"] = _macro_funds_notes(brief) if include_macro else []
    return view


@daily_brief_phase("render", operation="render_fixed_report")
def render_fixed_report(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any] | None = None,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = build_daily_brief_user_view(
        brief,
        diff=diff,
        delivery_kind="fixed_report",
        limits=limits,
        context=context,
    )
    return _render_user_view(view, projection="fixed_report")


@daily_brief_phase("render", operation="render_fixed_report_card_blocks")
def render_fixed_report_card_blocks(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any] | None = None,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> list[str]:
    view = build_daily_brief_user_view(
        brief, diff=diff, delivery_kind="fixed_report", limits=limits, context=context,
    )
    return _render_user_view_blocks(view, projection="fixed_report")


@daily_brief_phase("render", operation="render_fixed_report_card_markdown")
def render_fixed_report_card_markdown(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any] | None = None,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    return "\n\n".join(render_fixed_report_card_blocks(
        brief, diff=diff, limits=limits, context=context,
    ))


@daily_brief_phase("render", operation="render_fixed_report_text")
def render_fixed_report_text(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any] | None = None,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = build_daily_brief_user_view(
        brief, diff=diff, delivery_kind="fixed_report", limits=limits, context=context,
    )
    return _bounded_message("\n\n".join(_render_user_view_blocks(
        view, projection="fixed_report", markdown=False,
    )), plain_text=True)


@daily_brief_phase("render", operation="render_candidate_alert")
def render_candidate_alert(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = _candidate_alert_user_view(brief, candidate_identities, limits=limits, context=context)
    return _render_user_view(view, projection="candidate_alert")


def _candidate_alert_user_view(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
    *,
    limits: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    filtered, _ = _candidate_alert_brief(brief, candidate_identities)
    view = build_daily_brief_user_view(
        filtered,
        delivery_kind="candidate_alert",
        limits=limits,
        context=context,
    )
    return view


@daily_brief_phase("render", operation="render_candidate_alert_card_blocks")
def render_candidate_alert_card_blocks(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> list[str]:
    view = _candidate_alert_user_view(brief, candidate_identities, limits=limits, context=context)
    return _render_user_view_blocks(view, projection="candidate_alert")


@daily_brief_phase("render", operation="render_candidate_alert_card_markdown")
def render_candidate_alert_card_markdown(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    return "\n\n".join(render_candidate_alert_card_blocks(
        brief, candidate_identities, limits=limits, context=context,
    ))


@daily_brief_phase("render", operation="render_candidate_alert_text")
def render_candidate_alert_text(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = _candidate_alert_user_view(brief, candidate_identities, limits=limits, context=context)
    return _bounded_message("\n\n".join(_render_user_view_blocks(
        view, projection="candidate_alert", markdown=False,
    )), plain_text=True)


def select_rendered_position_roll_identities(
    brief: Mapping[str, Any], *, delivery_kind: str, candidate_identities: Iterable[str] = (),
    diff: Mapping[str, Any] | None = None, limits: Mapping[str, Any] | None = None,
    rendered_message: str | None = None, now_utc: datetime | str | None = None,
) -> set[str]:
    if brief.get("actionability") != "live_actionable":
        return set()
    source = brief
    if delivery_kind == "candidate_alert":
        source, _ = _candidate_alert_brief(brief, candidate_identities)
    cfg = resolve_daily_brief_render_limits(limits)
    plan, _ = _selection_plan(
        source, dict(diff or {}), cfg, _RenderBudget(cfg["max_total_items"]),
        now_utc=_parse_datetime(now_utc) if now_utc is not None else None,
        delivery_kind=delivery_kind,
    )
    rows = _position_views(source, plan=plan, include_macro=_include_macro_for_delivery(
        delivery_kind, blocked=source.get("actionability") == "blocked"))
    shown: set[str] = set()
    occurrences: dict[str, int] = {}
    rendered_blocks = Counter(re.split(r"\n(?:\u200b\n|\n)+", rendered_message or ""))
    for row in rows:
        if not row.get("roll_identity"):
            continue
        # 必须是同一张卡片连续完整的明细，不能借用另一组相同的金额或报价。
        details = "\n".join(str(detail) for detail in row.get("details") or [])
        header = _position_roll_header(row)
        block = header + "\n" + details
        markdown = "**" + header + "**\n" + details
        occurrences[block] = occurrences.get(block, 0) + 1
        if rendered_message is None or rendered_blocks[block] + rendered_blocks[markdown] >= occurrences[block]:
            shown.update(row["roll_identities"])
    return shown


@daily_brief_phase("render", operation="render_fixed_failure")
def render_fixed_failure(
    failure: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> str:
    title, lines = _fixed_failure_lines(failure, context=context)
    return _bounded_markdown([f"# {title}", _VISIBLE_BLANK_LINE, *lines])


@daily_brief_phase("render", operation="render_fixed_failure_text")
def render_fixed_failure_text(
    failure: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> str:
    title, lines = _fixed_failure_lines(failure, context=context)
    return _bounded_message("\n".join([f"【{title}】", "", *lines]), plain_text=True)


def _fixed_failure_lines(
    failure: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None,
) -> tuple[str, list[str]]:
    market = _upper(failure.get("market"))
    account = _lower(failure.get("account")) or "-"
    batch = _scheduled_batch_label(
        dict(context or {}), market=market, display_in_user_timezone=True,
    )
    phase = f"数据异常 · {batch} 批次失败" if batch else "数据异常 · 本轮批次失败"
    return f"OM · 决策简报 · {account}", [
        f"状态｜{phase}",
        f"市场｜{_MARKET_LABELS.get(market, '市场')}",
        "结论｜本轮策略扫描未形成可靠结果，无法生成正常报告。",
        "后续｜下一计划扫描会继续尝试；本批次有效期内恢复后补发完整报告。",
    ]


def render_query_brief(
    brief: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    heading_level: int = 1,
) -> str:
    view = build_daily_brief_user_view(
        brief,
        delivery_kind="query",
        limits=limits,
        context=context,
    )
    return _render_user_view(
        view,
        projection="query",
        heading_level=heading_level,
        query_status=_query_status_lines(brief, context=dict(context or {})),
    )


def render_full_brief(
    brief: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = build_daily_brief_user_view(
        brief,
        delivery_kind="current",
        limits=limits,
        context=context,
    )
    return _render_user_view(view)


def render_blocked_brief(
    brief: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = build_daily_brief_user_view(
        brief,
        delivery_kind="full",
        limits=limits,
        context=context,
    )
    return _render_user_view(view)


def render_delta_brief(
    brief: Mapping[str, Any],
    diff: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    view = build_daily_brief_user_view(
        brief,
        diff=diff,
        delivery_kind="delta",
        limits=limits,
        context=context,
    )
    return _render_user_view(view)


def render_recovery_brief(
    brief: Mapping[str, Any],
    diff: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    return render_delta_brief(brief, diff, limits=limits, context=context)


def render_daily_brief_lifecycle(
    lifecycle: Mapping[str, Any],
    *,
    limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> str:
    brief = lifecycle.get("brief")
    if not isinstance(brief, Mapping):
        raise ValueError("daily brief lifecycle is missing brief")
    delivery_kind = _lower(lifecycle.get("delivery_kind"))
    if delivery_kind == "none":
        return ""
    if delivery_kind not in {"full", "delta"}:
        raise ValueError(f"unsupported daily brief delivery kind: {delivery_kind}")
    diff = lifecycle.get("diff") if isinstance(lifecycle.get("diff"), Mapping) else {}
    view = build_daily_brief_user_view(
        brief,
        diff=diff,
        delivery_kind=delivery_kind,
        limits=limits,
        context=context,
    )
    return _render_user_view(view)


def _attribution_signature(row: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("execution_key", "symbol", "option_type", "strike", "expiration",
              "status", "rules_enabled", "selected_candidate_id")
    return {**{key: row.get(key) for key in fields},
            "reason_codes": sorted(set(row.get("reason_codes") or []))}


def _attribution_context(brief: Mapping[str, Any], context: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = context.get("attribution_reminders")
    if not isinstance(value, Mapping) or (
        value.get("schema_version") != "attribution_reminders.v1"
        or value.get("account") != brief.get("account")
        or value.get("market") != brief.get("market")
    ):
        return None
    for key in ("seen_rows", "detail_rows"):
        rows = value.get(key)
        if not isinstance(rows, list) or any(
            not isinstance(row, Mapping)
            or not isinstance(row.get("execution_key"), (str, type(None)))
            or not isinstance(row.get("reason_codes"), list)
            or any(not isinstance(reason, str) for reason in row["reason_codes"])
            or row != _attribution_signature(row) for row in rows
        ):
            return None
    if len(value["detail_rows"]) > 5 or any(not row["execution_key"] for row in value["seen_rows"]):
        return None
    if len({row["execution_key"] for row in value["seen_rows"]}) != len(value["seen_rows"]):
        return None
    return value


def build_attribution_reminder_context(
    brief: Mapping[str, Any], *, previous_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Remember only contract details shown in a confirmed successful delivery."""
    previous = _attribution_context(brief, previous_context or {})
    seen = {row["execution_key"]: row for row in previous["seen_rows"]} if previous else {}
    rows = [_attribution_signature(row) for row in brief.get("attribution_pending") or []
            if isinstance(row, Mapping)]
    details = [row for row in rows if not row["execution_key"]
               or seen.get(row["execution_key"]) != row][:5]
    current_seen = [row for row in rows if row["execution_key"]
                    and (seen.get(row["execution_key"]) == row or row in details)]
    if brief.get("attribution_read_error"):
        current_seen = list(seen.values())
    return {"attribution_reminders": {
        "schema_version": "attribution_reminders.v1",
        "account": brief.get("account"), "market": brief.get("market"),
        "detail_rows": details, "seen_rows": current_seen,
    }}


def _attribution_review_lines(view: Mapping[str, Any]) -> list[str]:
    rows = [row for row in view.get("attribution_pending") or [] if isinstance(row, Mapping)]
    context = view.get("attribution_reminders")
    details = ([row for row in rows if _attribution_signature(row) in context["detail_rows"]]
               if context else rows)[:5]
    labels = {
        "归属证据不足，需核对": "归属证据核对",
        "归属冲突，需核对": "归属冲突",
        "系统归属处理中": "归属处理中",
        "归属待确认，OM Bot 查看": "归属待确认",
    }
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        label = labels.get(attribution_pending_text(row), "归属待核对")
        groups.setdefault(label, []).append(row)
    out = []
    for label, group in groups.items():
        shown = [row for row in details if row in group]
        unchanged = sum(_attribution_signature(row) in context["seen_rows"]
                        and row not in shown for row in group) if context else 0
        suffix = f"（{unchanged} 笔未变化）" if unchanged else ""
        out.append(f"{label}｜{len(group)} 笔{suffix}")
        for row in shown:
            out.append(f"{label}｜{row.get('symbol')} {row.get('expiration')} {row.get('strike')} "
                       f"{str(row.get('option_type') or '').upper()} · {attribution_pending_text(row)}")
        remaining = len(group) - len(shown) - unchanged
        if remaining:
            out.append(f"{label}｜另有 {remaining} 笔，请在 OM Bot 查看。")
    if view.get("attribution_read_error"):
        out.append("归属待核对｜账本读取失败，待办情况未知")
    return out


def _render_user_view(
    view: Mapping[str, Any],
    *,
    projection: str = "fixed_report",
    heading_level: int = 1,
    query_status: Iterable[str] = (),
) -> str:
    heading_level = max(1, min(int(heading_level), 5))
    title_mark = "#" * heading_level
    section_mark = "#" * (heading_level + 1)
    subsection_mark = "#" * min(heading_level + 2, 6)
    lines = [
        f"{title_mark} OM · 决策简报 · {view['account']}",
        _VISIBLE_BLANK_LINE,
        f"状态｜{view['phase_line']}",
        f"市场｜{view['market_label']}",
        f"数据｜{_strip_display_label(view['data_as_of'], '数据截至：')}",
    ]
    if not view.get("blocked") and view.get("macro_headline"):
        lines.append(str(view["macro_headline"]))
    lines.extend(_flat_field_line(item) for item in query_status if str(item).strip())
    lines.extend(_attribution_review_lines(view))
    lines.extend(_render_position_risk_blocks(view, heading_level=heading_level + 1))
    planning_notice = str(view.get("planning_notice") or "")
    if planning_notice:
        lines.extend([_VISIBLE_BLANK_LINE, f"提示｜{planning_notice}"])

    if bool(view.get("blocked")):
        lines.extend(
            [
                _VISIBLE_BLANK_LINE,
                f"结论｜{view.get('blocked_summary') or '本轮关键数据不可用，暂时无法形成可靠决策。'}",
                "后续｜系统将在后续批次自动重新评估。",
            ]
        )
        if projection == "fixed_report" and view.get("wheel_batches"):
            lines.extend([_VISIBLE_BLANK_LINE, f"{section_mark} Wheel"])
            section = None
            for item in view["wheel_batches"]:
                if item["coverage_section"] != section:
                    section = item["coverage_section"]
                    lines.extend([_VISIBLE_BLANK_LINE, f"**{section}**"])
                lines.extend([_VISIBLE_BLANK_LINE, _flat_title(item["title"]) if item.get("compact_line") else f"**{_flat_title(item['title'])}**"])
                lines.extend(_flat_field_line(detail) for detail in item.get("details") or [])
        return _bounded_markdown(lines)

    if view.get("scan_status"):
        lines.append(f"扫描｜{view['scan_status']}")
    changes = [str(item) for item in view.get("change_summaries") or [] if str(item).strip()]
    if changes:
        lines.extend([_VISIBLE_BLANK_LINE, "变化｜" + "；".join(changes) + "。"])

    candidates = [item for item in view.get("candidates") or [] if isinstance(item, Mapping)]
    candidate_families = {str(item.get("family") or "") for item in candidates}
    visible_families = (
        {"sell_put", "covered_call"}
        if projection == "fixed_report"
        else candidate_families
    )
    visible_ordinary_gaps = [
        (index, (item.get("metric_fields") or {}).get("sizing_gap"))
        for index, item in enumerate(candidates)
        if item.get("family") in {"sell_put", "covered_call"}
    ]
    account_sizing_notice, per_candidate_sizing_notes = _resolve_visible_sizing_explanations(
        visible_ordinary_gaps
    )
    candidate_index_by_id = {id(item): index for index, item in enumerate(candidates)}

    def _build_body_lines(*, include_sizing_explanations: bool) -> list[str]:
        body: list[str] = []
        notice_emitted = False
        wheel_omissions: list[str] = []
        if projection == "candidate_alert":
            if not candidates and not view.get("wheel_batches") and not view.get("positions"):
                body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} 策略候选"])
                body.append(str(view.get("candidate_empty_summary") or "本轮暂无符合条件的候选。"))
            else:
                for family in ("sell_put", "covered_call"):
                    family_rows = [item for item in candidates if item.get("family") == family]
                    if not family_rows:
                        continue
                    if (
                        include_sizing_explanations
                        and account_sizing_notice is not None
                        and not notice_emitted
                        and any((row.get("metric_fields") or {}).get("sizing_gap") for row in family_rows)
                    ):
                        body.extend([_VISIBLE_BLANK_LINE, *account_sizing_notice.splitlines()])
                        notice_emitted = True
                    body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} {_STRATEGY_LABELS[family]}"])
                    body.extend([_VISIBLE_BLANK_LINE, f"{subsection_mark} 新增策略候选"])
                    for item in family_rows:
                        body.extend([_VISIBLE_BLANK_LINE, f"**{_flat_title(item['title'])}**"])
                        for leg in item.get("legs") or []:
                            body.append(_flat_field_line(leg))
                        for detail in item.get("details") or []:
                            body.append(f"{_candidate_detail_label(detail)}｜{detail}")
                        if include_sizing_explanations:
                            note = per_candidate_sizing_notes.get(candidate_index_by_id[id(item)])
                            if note:
                                body.append(_flat_field_line(note))
                        body.extend(item.get("macro_notes") or [])
                for note in view.get("candidate_omissions") or []:
                    body.append(f"补充｜{note}")
        else:
            candidate_heading = "策略候选"
            omissions_by_family: dict[str, list[str]] = {family: [] for family in _STRATEGY_LABELS}
            other_omissions: list[str] = []
            for note in view.get("candidate_omissions") or []:
                matched = False
                for family, label in _STRATEGY_LABELS.items():
                    if str(note).startswith(f"{label} "):
                        omissions_by_family.setdefault(family, []).append(str(note))
                        matched = True
                        break
                if not matched:
                    other_omissions.append(str(note))
            wheel_omissions = omissions_by_family.get("wheel") or []
            for family in ("sell_put", "covered_call"):
                family_rows = [item for item in candidates if item.get("family") == family]
                if family not in visible_families and not omissions_by_family.get(family):
                    continue
                if (
                    include_sizing_explanations
                    and account_sizing_notice is not None
                    and not notice_emitted
                    and any((row.get("metric_fields") or {}).get("sizing_gap") for row in family_rows)
                ):
                    body.extend([_VISIBLE_BLANK_LINE, *account_sizing_notice.splitlines()])
                    notice_emitted = True
                body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} {_STRATEGY_LABELS[family]}"])
                if family_rows:
                    if projection != "fixed_report":
                        body.append(f"{subsection_mark} 策略候选")
                    for item in family_rows:
                        body.extend([_VISIBLE_BLANK_LINE, f"**{_flat_title(item['title'])}**"])
                        for leg in item.get("legs") or []:
                            body.append(_flat_field_line(leg))
                        for detail in item.get("details") or []:
                            body.append(f"{_candidate_detail_label(detail)}｜{detail}")
                        if include_sizing_explanations:
                            note = per_candidate_sizing_notes.get(candidate_index_by_id[id(item)])
                            if note:
                                body.append(_flat_field_line(note))
                        body.extend(item.get("macro_notes") or [])
                else:
                    body.append(view["candidate_empty_by_family"][family])
                for note in omissions_by_family.get(family) or []:
                    body.append(f"展示范围｜{note}")
            for note in other_omissions:
                body.append(f"补充｜{note}")
            if not candidates and not visible_families and not view.get("wheel_batches") \
                    and not any(omissions_by_family.values()):
                body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} {candidate_heading}"])
                body.append(str(view.get("candidate_empty_summary") or "本轮暂无符合条件的候选。"))
            if projection == "fixed_report" and not candidates:
                summary = str(view.get("candidate_empty_summary") or "")
                if summary and summary != "本轮暂无符合条件的候选。":
                    body.extend([_VISIBLE_BLANK_LINE, summary])

        wheel_batches = [
            item for item in view.get("wheel_batches") or [] if isinstance(item, Mapping)
        ]
        if wheel_batches:
            body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} Wheel"])
            section = None
            for item in wheel_batches:
                if item["coverage_section"] != section:
                    section = item["coverage_section"]
                    body.extend([_VISIBLE_BLANK_LINE, f"**{section}**"])
                body.extend([_VISIBLE_BLANK_LINE, _flat_title(item["title"]) if item.get("compact_line") else f"**{_flat_title(item['title'])}**"])
                for detail in item.get("details") or []:
                    body.append(_flat_field_line(detail))
            body.extend(f"展示范围｜{note}" for note in wheel_omissions)
        else:
            body.extend(f"展示范围｜{note}" for note in wheel_omissions)

        body.extend(f"展示范围｜{note}" for note in view.get("budget_notes") or [])
        position_rows = [
            item
            for item in view.get("positions") or []
            if isinstance(item, Mapping)
        ]
        positions, fact_reviews = _partition_position_views(position_rows)
        if projection != "candidate_alert" or position_rows:
            body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} 持仓"])
            body.append(
                _position_summary(
                    view,
                    visible_actionable_count=len(position_rows),
                )
            )
            for section, label in (("close", "平仓"), ("roll_up", "上移"), ("roll_down", "下移")):
                section_rows = [item for item in positions if item.get("section") == section]
                if section_rows:
                    body.extend([_VISIBLE_BLANK_LINE, f"**持仓 · {label}**"])
                for item in section_rows:
                    body.extend([_VISIBLE_BLANK_LINE, f"**{_position_roll_header(item) if item.get('is_roll') else item.get('compact_close') or _flat_title(item['title']) + '｜' + item['status'] + item.get('macro_tag', '')}**"])
                    for detail in item.get("details") or []:
                        body.append(str(detail) if item.get("is_roll") or item.get("compact_close") else f"参考｜{detail}")
            macro_reviews = view.get("macro_fact_reviews") or []
            if fact_reviews or macro_reviews:
                body.extend(
                    [
                        _VISIBLE_BLANK_LINE,
                        f"{section_mark} 持仓提醒（非交易建议）",
                    ]
                )
                for item in fact_reviews:
                    body.extend(
                        [
                            _VISIBLE_BLANK_LINE,
                            f"**{_flat_title(item['title'])}｜{item['status']}**",
                        ]
                    )
                    for detail in item.get("details") or []:
                        body.append(f"说明｜{detail}")
                body.extend(_macro_review_line(item) for item in macro_reviews)

        funds = [str(item) for item in view.get("funds") or [] if str(item).strip()]
        capacity = [str(item) for item in view.get("capacity") or [] if str(item).strip()]
        body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} 资金"])
        body.extend(_flat_field_line(item) for item in [*funds, *capacity, *(view.get("macro_funds_notes") or [])])

        reminder_key = "fixed_report_reminders" if projection == "fixed_report" else "reminders"
        reminders = [str(item) for item in view.get(reminder_key) or [] if str(item).strip()]
        if reminders:
            body.extend([_VISIBLE_BLANK_LINE, f"{section_mark} 提醒"])
            body.extend(_flat_field_line(item) for item in reminders)
        return body

    baseline_lines = [*lines, *_build_body_lines(include_sizing_explanations=False)]
    if len("\n".join(baseline_lines).strip()) > _MAX_MESSAGE_CHARS:
        return "\n\n".join(_render_user_view_blocks(view, projection=projection))
    if account_sizing_notice is not None or per_candidate_sizing_notes:
        augmented_lines = [*lines, *_build_body_lines(include_sizing_explanations=True)]
        if len("\n".join(augmented_lines).strip()) <= _MAX_MESSAGE_CHARS:
            return _bounded_markdown(augmented_lines)
    return _bounded_markdown(baseline_lines)


def _render_user_view_blocks(
    view: Mapping[str, Any],
    *,
    projection: str,
    markdown: bool = True,
    fit: bool = True,
) -> list[_Block]:
    def heading(title: str, level: int = 2) -> str:
        return f"{'#' * level} {title}" if markdown else f"【{title}】"

    def emphasis(title: str) -> str:
        return f"**{title}**" if markdown else title

    class Blocks(list[_Block]):
        def append(self, text: str, tier: str = "status", rank: int = 0, *,
                   identities: Iterable[str] = (), summary_family: str = "",
                   sizing_gap: Mapping[str, Any] | None = None,
                   sizing_family: str = "") -> None:
            if text.strip():
                super().append(_Block(
                    text.strip(), tier, rank,
                    tier in {"action", "candidate", "info", "aux"},
                    identities=identities, summary_family=summary_family,
                    sizing_gap=sizing_gap, sizing_family=sizing_family,
                ))

        def extend(self, texts: Iterable[str]) -> None:
            for text in texts:
                super().append(text if isinstance(text, _Block) else _Block(text))

    blocks = Blocks()
    blocks.append("\n".join([
        heading(f"OM · 决策简报 · {view['account']}", 1),
        f"状态｜{view['phase_line']} · {view['market_label']}",
        f"数据｜{_strip_display_label(view['data_as_of'], '数据截至：')}",
        *([str(view["macro_headline"])] if not view.get("blocked") and view.get("macro_headline") else []),
    ]))
    attribution = _attribution_review_lines(view)
    if attribution:
        blocks.append("\n".join(attribution), "gap")
    blocks.extend(_render_position_risk_blocks(view, markdown=markdown))
    if view.get("planning_notice"):
        blocks.append(f"提示｜{view['planning_notice']}")

    def has_gap(text: str) -> bool:
        return any(word in text for word in (
            "不可用", "不完整", "不足", "缺失", "待核", "未核", "未确认",
            "冲突", "失败", "暂停", "待人工确认", "超额", "高风险",
        ))

    def wheel_blocks() -> list[str]:
        rows = [item for item in view.get("wheel_batches") or [] if isinstance(item, Mapping)]
        if not rows:
            return []
        result = [_Block(heading("Wheel"))]
        section = None
        for index, item in enumerate(rows):
            if item["coverage_section"] != section:
                section = item["coverage_section"]
                result.append(_Block(emphasis(section)))
            text = "\n".join([_flat_title(item["title"]) if item.get("compact_line") else emphasis(_flat_title(item["title"])), *[
                _flat_field_line(detail) for detail in item.get("details") or []
            ]])
            gap = has_gap(text)
            result.append(_Block(
                text, "gap" if gap else "candidate" if item.get("selection_tier") == "B" else "info",
                -int(item.get("selection_rank", index)), not gap,
                identities=(view.get("notification_wheel_identities") or {}).get(index, ()),
            ))
        return result

    if view.get("blocked"):
        blocks.append("\n".join([
            f"结论｜{view.get('blocked_summary') or '本轮关键数据不可用，暂时无法形成可靠决策。'}",
            "后续｜系统将在后续批次自动重新评估。",
        ]), "gap")
        if projection == "fixed_report":
            blocks.extend(wheel_blocks())
        return _require_fitted_blocks(blocks) if fit else blocks

    if view.get("scan_status"):
        blocks.append(f"扫描｜{view['scan_status']}")
    changes = [str(item) for item in view.get("change_summaries") or [] if str(item).strip()]
    if changes:
        blocks.append("变化｜" + "；".join(changes) + "。")

    candidates = [item for item in view.get("candidates") or [] if isinstance(item, Mapping)]
    visible_families = (
        {"sell_put", "covered_call"} if projection == "fixed_report"
        else {item.get("family") for item in candidates}
    )
    omissions_by_family: dict[str, list[str]] = {}
    other_omissions: list[str] = []
    for note in view.get("candidate_omissions") or []:
        family = next((family for family, label in _STRATEGY_LABELS.items()
                       if str(note).startswith(label + " ")), "")
        if family:
            omissions_by_family.setdefault(family, []).append(str(note))
        else:
            other_omissions.append(str(note))
    if not visible_families and not view.get("wheel_batches") and not omissions_by_family:
        blocks.append(heading("策略候选") + "\n" + str(view.get("candidate_empty_summary") or "本轮暂无符合条件的候选。"))
    for family in ("sell_put", "covered_call"):
        family_omissions = omissions_by_family.get(family) or []
        if family not in visible_families and not family_omissions:
            continue
        rows = [item for item in candidates if item.get("family") == family]
        family_heading = heading(_STRATEGY_LABELS[family])
        blocks.append(family_heading if rows else family_heading + "\n" + view["candidate_empty_by_family"][family])
        if rows and projection == "candidate_alert":
            blocks.append(heading("新增策略候选", 3))
        for item in rows:
            lines = [emphasis(_flat_title(item['title']))]
            lines.extend(_flat_field_line(leg) for leg in item.get("legs") or [])
            fields = item.get("metric_fields") or {}
            for keys, strong in (
                (("period", "income"), True),
                (("quote", "capacity"), False),
                (("dte", "delta", "annualized"), False),
                (("max_loss",), False),
            ):
                parts = [str(fields[key]) for key in keys if fields.get(key)]
                if parts:
                    line = " · ".join(parts)
                    lines.append(emphasis(line) if strong else line)
            sizing = fields.get("sizing") or []
            if sizing:
                lines.append("Position Sizing：" + sizing[0])
                lines.extend(sizing[1:])
            lines.extend(item.get("required_data_details") or [])
            lines.extend(fields.get("advisory_notes") or [])
            if fields.get("vol_status"):
                lines.append(str(fields["vol_status"]))
            lines.extend(item.get("macro_notes") or [])
            identity = (view.get("notification_identities") or {}).get((item["symbol"], family))
            blocks.append(
                "\n".join(lines),
                "info" if item.get("selection_tier") == "C" else "candidate",
                -int(item.get("selection_rank", item.get("rank") or 0)),
                identities=(identity,),
                sizing_gap=fields.get("sizing_gap"),
                sizing_family=family,
            )
        for note in family_omissions:
            blocks.append(f"展示范围｜{note}", "omission", summary_family=family)
    if projection == "fixed_report" and not candidates:
        summary = str(view.get("candidate_empty_summary") or "")
        if summary and summary != "本轮暂无符合条件的候选。":
            blocks.append(summary)
    blocks.extend(wheel_blocks())
    for note in omissions_by_family.get("wheel") or []:
        blocks.append(f"展示范围｜{note}", "omission", summary_family="wheel")
    for note in view.get("budget_notes") or []:
        blocks.append(f"展示范围｜{note}", "omission")
    if candidates:
        events = _render_candidate_event_card(
            candidates, compact=projection == "fixed_report", markdown=markdown,
        )
        if events:
            blocks.append(heading("事件"))
            for event in events:
                tier = "gap" if any(word in event for word in ("不完整", "不可用", "无法", "缺口")) else "info"
                blocks.append(event, tier)
    for note in other_omissions:
        blocks.append(f"补充｜{note}", "omission",
                      summary_family=("all" if "未展开" in note else ""))

    if projection != "candidate_alert" or view.get("positions"):
        position_rows = [item for item in view.get("positions") or [] if isinstance(item, Mapping)]
        positions, fact_reviews = _partition_position_views(position_rows)
        blocks.append(heading("持仓") + "\n" + _position_summary(view, visible_actionable_count=len(position_rows)))
        for section, label in (("close", "平仓"), ("roll_up", "上移"), ("roll_down", "下移")):
            section_rows = [item for item in positions if item.get("section") == section]
            if section_rows:
                blocks.append(emphasis(f"持仓 · {label}"))
            for index, item in enumerate(section_rows, start=1):
                lines = [emphasis(_position_roll_header(item) if item.get("is_roll") else
                                  item.get("compact_close") or f"{index}｜{_flat_title(item.get('holding'))}｜{item.get('status')}{item.get('macro_tag', '')}")]
                if item.get("compact_close") or item.get("is_roll") or item.get("lot_count", 1) > 1:
                    lines.extend(str(detail) for detail in item.get("details") or [])
                else:
                    facts = []
                    for field, key in (
                        ("买回参考价", "close_ask"), ("预计锁定损益", "realized_if_close"),
                        ("净兑现比例", "net_capture"), ("剩余最高年化", "remaining_annualized"),
                        ("", "capital_basis"),
                    ):
                        if item.get(key) not in (None, ""):
                            facts.append(f"{field} {_table_cell(item[key])}".strip())
                    if facts:
                        lines.append("参考｜" + " · ".join(facts))
                blocks.append("\n".join(lines), "action", -int(item.get("selection_rank", index)),
                              identities=item.get("roll_identities") or ())
                blocks[-1].warning_lots = item.get("warning_lots", [])
        if fact_reviews:
            blocks.append(heading("持仓提醒（非交易建议）"))
            for item in fact_reviews:
                blocks.append("\n".join([
                    emphasis(f"{_flat_title(item['title'])}｜{item['status']}"),
                    *[f"说明｜{detail}" for detail in item.get("details") or []],
                ]), "aux")
            for review in view.get("macro_fact_reviews") or []:
                blocks.append(_macro_review_line(review, markdown=markdown), "aux")
        elif view.get("macro_fact_reviews"):
            reviews = [_macro_review_line(review, markdown=markdown)
                       for review in view["macro_fact_reviews"]]
            blocks.append("\n".join([heading("持仓提醒（非交易建议）"), *reviews]), "aux")

    funds = [str(item) for item in view.get("funds") or [] if str(item).strip()]
    blocks.append(heading("资金") + "\n" + (
        "\n".join(_flat_field_line(item) for item in [*funds, *(view.get("macro_funds_notes") or [])])
        if funds or view.get("macro_funds_notes") else "资金数据暂不可用。"
    ), "gap" if not funds or any(has_gap(item) for item in funds) else "aux")
    reminder_key = "fixed_report_reminders" if projection == "fixed_report" else "reminders"
    reminders = [str(item) for item in view.get(reminder_key) or [] if str(item).strip()]
    if reminders:
        if projection != "fixed_report":
            blocks.append(heading("提醒"))
        blocks.append("\n".join(f"提醒｜{item}" for item in reminders), "gap")
    if not fit:
        return blocks
    kept = _require_fitted_blocks(blocks)
    return _attach_optional_sizing_explanations(kept, max_chars=_MAX_MESSAGE_CHARS)


@daily_brief_phase("render", operation="select_daily_brief_notification")
def select_daily_brief_notification(
    brief: Mapping[str, Any], *, delivery_kind: str,
    candidate_identities: Iterable[str] = (), limits: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None, diff: Mapping[str, Any] | None = None,
    fits: Callable[[list[str], str], bool] | None = None,
) -> dict[str, Any]:
    """Freeze one selection for every presentation and its acknowledgement evidence."""
    identities = list(dict.fromkeys(candidate_identities))
    view = (
        _candidate_alert_user_view(brief, identities, limits=limits, context=context)
        if delivery_kind == "candidate_alert" else build_daily_brief_user_view(
            brief, delivery_kind="fixed_report", limits=limits, context=context, diff=diff,
        )
    )
    view["notification_identities"] = {
        (_upper(row.get("symbol")), str(row.get("strategy_family"))): str(row["identity"])
        for row in brief.get("candidate_index") or []
        if isinstance(row, Mapping) and row.get("identity")
    }
    # Match identities to surviving branches, not pre-budget source indices.
    wheel_rows = view.get("wheel_batches") or []
    wheel_index = [row for row in brief.get("candidate_index") or []
                   if isinstance(row, Mapping) and row.get("strategy_family") == "wheel"]
    view["notification_wheel_identities"] = {
        index: tuple(str(item["identity"]) for item in wheel_index
                     if _upper(item.get("symbol")) == _upper(row.get("symbol"))
                     and str((item.get("representative") or {}).get("wheel_branch_id")
                             or (item.get("representative") or {}).get("position_lot_id") or "")
                     in (row.get("display_branch_ids") or [str(row.get("wheel_branch_id")
                                                               or row.get("position_lot_id") or "")]))
        for index, row in enumerate(wheel_rows)
    }
    blocks = _render_user_view_blocks(view, projection=delivery_kind, fit=False)
    # The plain projection uses the same card boundaries. Event groups have a
    # different layout, so replace that whole section by its plain equivalent.
    plain_blocks = _render_user_view_blocks(view, projection=delivery_kind, markdown=False, fit=False)
    markdown_events = [index for index, block in enumerate(blocks) if block == "## 事件"]
    plain_events = [index for index, block in enumerate(plain_blocks) if block == "【事件】"]
    if markdown_events and plain_events:
        start, plain_start = markdown_events[0], plain_events[0]
        end = next((index for index in range(start + 1, len(blocks))
                    if blocks[index].startswith("## ") or blocks[index].tier == "omission"), len(blocks))
        plain_end = next((index for index in range(plain_start + 1, len(plain_blocks))
                          if plain_blocks[index].startswith("【") or plain_blocks[index].tier == "omission"), len(plain_blocks))
        # Keep event warnings atomically alongside their equivalent flat facts.
        event = _Block("\n\n".join(blocks[start:end]),
                       "gap" if any(block.tier == "gap" for block in blocks[start:end]) else "info",
                       removable=not any(block.tier == "gap" for block in blocks[start:end]))
        event.plain_text = "\n\n".join(plain_blocks[plain_start:plain_end])
        blocks[start:end] = [event]
        plain_blocks[plain_start:plain_end] = [event]
    if len(blocks) != len(plain_blocks):
        raise ValueError("render_unavailable: Daily Brief projections have different card boundaries")
    for block, plain in zip(blocks, plain_blocks):
        if block is not plain:
            block.plain_text = str(plain)

    selected_blocks = list(blocks)
    def within_budget(rows: list[_Block]) -> bool:
        text = "\n\n".join(block.plain_text for block in rows)
        return len(text) <= _MAX_MESSAGE_CHARS and (fits is None or fits(rows, text))

    kept, _removed, hard = _fit_blocks(blocks, _MAX_MESSAGE_CHARS, fits=within_budget)
    if hard:
        raise ValueError("render_unavailable: required Daily Brief blocks exceed notification budgets")
    kept = _attach_optional_sizing_explanations(kept, max_chars=_MAX_MESSAGE_CHARS, fits=within_budget)
    if not identities:
        identities = [str(row["identity"]) for row in brief.get("candidate_index") or []
                      if isinstance(row, Mapping) and row.get("identity")]
        identities.extend(sorted(daily_brief_roll_notification_identities(brief)))
        identities.extend(sorted(daily_brief_position_risk_alert_identities(brief)))
    evidence = _display_evidence(brief, identities, selected_blocks, kept)
    return {"markdown_blocks": kept, "text": "\n\n".join(block.plain_text for block in kept),
            "warning_lots": sorted({lot for block in kept for lot in block.warning_lots}),
            "display_evidence": evidence}


def _display_evidence(
    brief: Mapping[str, Any], identities: Iterable[str],
    selected: list[_Block], kept: list[_Block],
) -> list[dict[str, str]]:
    expanded = {identity for block in kept for identity in block.identities}
    originally_expanded = {identity for block in selected for identity in block.identities}
    families = {str(row.get("identity")): str(row.get("strategy_family"))
                for row in brief.get("candidate_index") or [] if isinstance(row, Mapping)}
    summaries = {block.summary_family for block in kept if block.summary_family}
    return [{"identity": identity, "state": (
        "expanded" if identity in expanded else "summary_notified"
        if identity not in originally_expanded and not identity.startswith(("position-roll:", "position-risk-alert:"))
        and (families.get(identity) in summaries or "all" in summaries) else "not_shown"
    )} for identity in identities]


def _render_candidate_event_card(
    candidates: list[Mapping[str, Any]],
    *,
    compact: bool = False,
    markdown: bool = True,
) -> list[str]:
    if markdown:
        by_symbol: dict[str, list[str]] = {}
        for item in candidates:
            summaries = item.get("event_summary", ["事件数据不完整"])
            if not summaries:
                continue
            symbol = str(item.get("symbol") or "未知标的")
            values = by_symbol.setdefault(symbol, [])
            for summary in summaries:
                if summary not in values:
                    values.append(summary)
        return [f"{symbol}｜{'；'.join(values)}" for symbol, values in by_symbol.items()] or [
            "已确认到期前无近期重要事件。"
        ]
    grouped: dict[str, list[str]] = {}
    mixed_families = {item.get("family") for item in candidates if not item.get("event_normal")}
    needs_quote_review = False
    for item in candidates:
        event_line = str(item.get("event_line") or "").strip()
        if compact:
            event_line = _compact_fixed_report_event(event_line)
        if not event_line:
            continue
        body, separator, note = event_line.rpartition("；")
        if separator and ("复核" in note or "再次检查" in note or "重新确认" in note):
            event_line = body + "。"
            needs_quote_review = True
        # Only confirmed normal conclusions can omit individual contract identities.
        label = (
            _STRATEGY_LABELS.get(str(item.get("family")), "候选")
            if item.get("event_normal") and item.get("family") not in mixed_families
            else _flat_title(item.get("event_identity"))
        )
        labels = grouped.setdefault(event_line, [])
        if label not in labels:
            labels.append(label)
    result = [
        "\n".join([
            *[f"**{label}**" if markdown else label for label in labels],
            event_line.replace("，", "，\n").replace("；", "；\n"),
        ])
        for event_line, labels in grouped.items()
    ]

    if needs_quote_review:
        result.append("下单前复核事件和报价。")
    return result


def _compact_fixed_report_event(value: str) -> str:
    if value == "已确认当前期权到期前没有近期重要事件；执行前仍需复核报价。":
        return "已确认到期前无近期重要事件；下单前复核报价。"
    if value == "近期事件数据不完整，当前无法确认没有重要事件；执行前需要再次检查。":
        return "事件数据不完整，无法排除近期重要事件；下单前复核。"
    return value


def _table_cell(value: Any) -> str:
    return (
        str(value or "")
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("|", r"\|")
        .strip()
    )


def _strip_display_label(value: Any, prefix: str) -> str:
    text = str(value or "").strip()
    return text.removeprefix(prefix).strip()


def _flat_title(value: Any) -> str:
    return str(value or "").strip().replace(" · ", "｜")


def _flat_field_line(value: Any) -> str:
    text = str(value or "").strip()
    if "：" in text:
        label, body = text.split("：", 1)
        return f"{label}｜{body}"
    return text


def _candidate_detail_label(value: Any) -> str:
    text = str(value or "").strip()
    if "执行前" in text or text.startswith(("近期事件", "已确认", "预计")):
        return "事件"
    return "指标"


def _selection_identity(row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(row.get(key) or "") for key in (
        "symbol", "expiration", "option_type", "strike", "contract_symbol",
        "position_lot_id", "strategy_group_id", "candidate_id", "wheel_branch_id",
        "put_contract_symbol", "call_contract_symbol", "candidate_pair_id",
    ))


def _holding_contract_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    advice = row.get("roll_advice") if isinstance(row.get("roll_advice"), Mapping) else {}
    position = advice.get("position") if isinstance(advice.get("position"), Mapping) else {}
    contract = (_upper(row.get("symbol")), _lower(row.get("option_type")),
                row.get("expiration"), _decimal(row.get("strike")))
    currency = _upper(row.get("currency") or position.get("currency"))
    # Incomplete old-contract evidence must not merge unrelated lots.
    target = (advice.get("candidates") or [{}])[0]
    conflict = (target.get("full_cycle") or {}).get("reason_code") == "strategy_attribution_conflict"
    strategy_bucket = (("ordinary_csp",) if _is_ordinary_csp_member(row) and not conflict else tuple(
        str(row.get(k) or position.get(k) or "")
        for k in ("strategy_family", "strategy", "leg_role", "strategy_group_id", "source_wheel_branch_id")))
    return (*contract, currency, strategy_bucket,
            "" if all(value is not None and value != "" for value in contract)
            else str(row.get("position_lot_id") or _selection_identity(row)))


def _position_omission_name(row: Mapping[str, Any], brief: Mapping[str, Any]) -> str:
    return f"{_upper(row.get('symbol'))} {_position_contract_label(row, market=_upper(brief.get('market')))}".strip()


def _sort_number(value: Any, *, descending: bool = False) -> tuple[bool, Decimal]:
    number = _decimal(value)
    return (True, Decimal(0)) if number is None else (False, -number if descending else number)


def _confirmed_time(value: Any) -> datetime | None:
    # A date or a timezone-less value does not prove an intraday deadline.
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _business_deadline(row: Mapping[str, Any]) -> datetime | None:
    # Quote/actionability expiry is not a business deadline.
    values = [_confirmed_time(row.get(key)) for key in (
        "last_trading_at_utc", "assignment_deadline_at_utc", "event_at_utc",
    )]
    return min((value for value in values if value is not None), default=None)


def _has_position_reminder(row: Mapping[str, Any]) -> bool:
    return (
        _lower(row.get("recommendation_state")) != "hold"
        and any(row.get(key) for key in ("last_trading_at_utc", "assignment_deadline_at_utc", "event_at_utc"))
    )


def _close_selection_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    last_trade = _confirmed_time(row.get("last_trading_at_utc"))
    return (
        _sort_number(metrics.get("remaining_max_annualized_return")),
        _sort_number(metrics.get("net_capture_ratio"), descending=True),
        last_trade is None, last_trade or datetime.max.replace(tzinfo=timezone.utc),
        _selection_identity(row),
    )


def _roll_selection_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    direction, target = daily_brief_position_roll(row)
    adjustment = target.get("strike_increase_pct" if direction == "roll_up" else "strike_drop_pct")
    return (
        _sort_number(target.get("incremental_annualized_return"), descending=True),
        _sort_number(adjustment, descending=True),
        _sort_number(target.get("extension_days")),
        str(row["roll_advice"]["position"].get("currency") or ""),
        _sort_number(target.get("net_credit"), descending=True),
        _selection_identity(row),
    )


def _select_symbol_representatives(
    rows: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep at most one highest-ranked candidate per symbol in sealed rank order."""
    ordered = sorted(rows, key=lambda row: (_sort_number(row.get("rank")), _selection_identity(row)))
    selected: list[Mapping[str, Any]] = []
    seen: set[Any] = set()
    for row in ordered:
        symbol = _upper(row.get("symbol"))
        key: Any = symbol if symbol else _selection_identity(row)
        if key in seen:
            continue
        seen.add(key)
        selected.append(row)
    return selected


def _selection_plan(
    brief: Mapping[str, Any], diff: Mapping[str, Any], limits: Mapping[str, int], budget: _RenderBudget,
    *, now_utc: datetime | None = None, next_fixed_report_at_utc: Any = None,
    delivery_kind: str = "full",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Choose sealed facts once, before any presentation or delivery accounting."""
    effective_now = now_utc or _parse_datetime(brief.get("generated_at_utc"))
    positions = [
        dict(row) if daily_brief_position_roll_is_current(row, now_utc=effective_now)
        else {key: value for key, value in row.items() if key != "roll_advice"}
        for row in brief.get("positions") or [] if isinstance(row, Mapping)
    ]
    sections = ("close", "roll_up", "roll_down")
    groups: dict[str, dict[tuple[Any, ...], list[dict[str, Any]]]] = {key: {} for key in sections}
    reminders: list[dict[str, Any]] = []
    holds = unavailable = 0
    for row in sorted(positions, key=_selection_identity):
        roll = daily_brief_position_roll(row)
        close = _position_close_is_eligible(row)
        if close:
            groups["close"].setdefault(_holding_contract_key(row), []).append(row)
        if roll:
            key = (*_holding_contract_key(row), roll[1]["contract"])
            groups[roll[0]].setdefault(key, []).append(row)
        if close or roll:
            continue
        if _lower(row.get("recommendation_state")) == "not_evaluable":
            unavailable += 1
        elif _has_position_reminder(row):
            reminders.append({"kind": "position", "tier": "C", "rows": [row]})
        elif _position_status_label(row).startswith("暂无法评估"):
            unavailable += 1
        elif _lower(row.get("recommendation_state")) == "hold":
            holds += 1

    actionable_total = len(groups["roll_up"]) + len(groups["roll_down"]) + sum(
        any(daily_brief_position_roll(row) is None for row in rows) for rows in groups["close"].values()
    )
    horizon = _confirmed_time(next_fixed_report_at_utc or brief.get("next_fixed_report_at_utc"))

    def deadline_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
        deadline = min((value for row in item["rows"]
                        if (value := _business_deadline(row)) is not None), default=None)
        urgent = deadline is not None and horizon is not None and deadline < horizon
        return (not urgent, deadline if urgent else datetime.max.replace(tzinfo=timezone.utc))

    queues: dict[str, list[dict[str, Any]]] = {}
    section_omissions: list[str] = []
    for section in sections:
        queue = [{"kind": "position", "tier": "A", "section": section, "rows": rows}
                 for rows in groups[section].values()]
        queue.sort(key=lambda item: (*deadline_key(item),
            min(_close_selection_key(row) for row in item["rows"]) if section == "close"
            else _roll_selection_key(item["rows"][0])))
        limit = limits[f"max_{section}_items"]
        queues[section] = queue[:limit] if limit else queue
        omitted = queue[len(queues[section]):]
        if omitted:
            names = "、".join(_position_omission_name(item["rows"][0], brief) for item in omitted)
            label = {"close": "平仓", "roll_up": "上移", "roll_down": "下移"}[section]
            section_omissions.append(f"{label}子区上限 {limit} 条，另有 {len(omitted)} 条未展开：{names}")

    # Quotas count suggestions; only admitted alternatives can share a physical card.
    selected_close_ids = {id(row) for item in queues["close"] for row in item["rows"]}
    roll_cards: dict[int, dict[str, Any]] = {}
    for section in ("roll_up", "roll_down"):
        for item in queues[section]:
            card = {**item, "rows": [
                {**row, "notification_eligible": id(row) in selected_close_ids}
                for row in item["rows"]
            ]}
            item["cards"] = [card]
            for row in item["rows"]:
                roll_cards[id(row)] = card
    for item in queues["close"]:
        cards: list[dict[str, Any]] = []
        remaining = []
        for row in item["rows"]:
            card = roll_cards.get(id(row))
            if card is None:
                remaining.append({key: value for key, value in row.items() if key != "roll_advice"})
            elif not any(card is existing for existing in cards):
                cards.append(card)
        # One close turn admits one physical card. Other admitted roll targets
        # enter on their own turns instead of borrowing this close group's turn.
        item["cards"] = ([{**item, "rows": remaining}] if remaining else
            sorted(cards, key=lambda card: (*deadline_key(card), _roll_selection_key(card["rows"][0])))[:1])

    # Admission urgency belongs to the card this turn actually represents.
    turns = {section: [{**item, "rows": item["cards"][0]["rows"]} for item in queue]
             for section, queue in queues.items()}
    urgent = sorted((item for queue in turns.values() for item in queue if not deadline_key(item)[0]),
                    key=lambda item: (*deadline_key(item), _selection_identity(item["rows"][0]), item["section"]))
    normal = {section: [item for item in turns[section] if deadline_key(item)[0]] for section in sections}
    suggestions = list(urgent)
    for index in range(max((len(queue) for queue in normal.values()), default=0)):
        suggestions.extend(normal[section][index] for section in sections if index < len(normal[section]))
    actions: list[dict[str, Any]] = []
    seen_cards: set[int] = set()
    for item in suggestions:
        for card in item["cards"]:
            if id(card) not in seen_cards:
                card["selection_rank"] = len(actions)
                seen_cards.add(id(card))
                actions.append(card)

    candidates = brief.get("candidates") if isinstance(brief.get("candidates"), Mapping) else {}
    families = ("sell_put", "covered_call", "wheel")
    opening: list[dict[str, Any]] = []
    candidate_counts: dict[str, int] = {}
    wheel_batches = [dict(row) for row in brief.get("wheel_batches") or [] if isinstance(row, Mapping)]
    wheel_batches = _group_wheel_batches(wheel_batches, recommendations=True)
    if delivery_kind == "fixed_report":
        wheel_batches = _group_wheel_batches(wheel_batches)
    wheel_by_branch = {str(row.get("wheel_branch_id") or row.get("position_lot_id") or ""): row
                       for row in wheel_batches}
    selected_wheel_branches: set[str] = set()
    for family_index, family in enumerate(families):
        rows = [row for row in candidates.get(family) or [] if isinstance(row, Mapping)]
        if family == "wheel":
            # Fold original candidates into their display group before applying card limits.
            grouped_members = {branch: batch for batch in wheel_batches
                               if batch.get("display_recommendation_group")
                               for branch in batch["display_branch_ids"]}
            combined = []
            seen_groups: set[str] = set()
            for row in sorted(rows, key=lambda row: (_sort_number(row.get("rank")), _selection_identity(row))):
                batch = grouped_members.get(str(row.get("wheel_branch_id") or row.get("position_lot_id") or ""))
                if batch is None:
                    combined.append(row)
                elif batch["wheel_branch_id"] not in seen_groups:
                    combined.append({**row, **batch})
                    seen_groups.add(batch["wheel_branch_id"])
            rows = combined
            represented = {str(row.get("wheel_branch_id") or row.get("position_lot_id") or "") for row in rows}
            rows = [*rows, *(row for key, row in wheel_by_branch.items()
                            if key not in represented and (_whole_number(row.get("recommended_contracts")) or 0) > 0)]
            rows.sort(key=lambda row: (_sort_number(row.get("rank")), _selection_identity(row)))
        else:
            rows = _select_symbol_representatives(rows)
        candidate_counts[family] = len(rows)
        for row in rows[:limits["max_candidates_per_strategy"]]:
            item = {"kind": "candidate", "tier": "B", "family": family,
                    "family_index": family_index, "row": row}
            if family == "wheel":
                branch = str(row.get("wheel_branch_id") or row.get("position_lot_id") or "")
                if branch in wheel_by_branch:
                    item["wheel_batch"] = wheel_by_branch[branch]
                    selected_wheel_branches.add(branch)
            if _capacity_contracts(row) == 0:
                item["tier"] = "C"
                reminders.append(item)
            else:
                opening.append(item)
    for row in wheel_batches:
        branch = str(row.get("wheel_branch_id") or row.get("position_lot_id") or "")
        if (_whole_number(row.get("recommended_contracts")) or 0) <= 0 and branch not in selected_wheel_branches:
            reminders.append({"kind": "wheel", "tier": "C", "row": row})
    opening.sort(key=lambda item: (_sort_number(item["row"].get("rank")),
                                   item["family_index"], _selection_identity(item["row"])))
    reminders.sort(key=lambda item: (
        _business_deadline(item["rows"][0] if item["kind"] == "position" else item["row"]) is None,
        _business_deadline(item["rows"][0] if item["kind"] == "position" else item["row"])
        or datetime.max.replace(tzinfo=timezone.utc),
        _sort_number(item["row"].get("rank")) if item["kind"] == "candidate" else (True, Decimal(0)),
        item.get("family_index", len(families)),
        _selection_identity(item["rows"][0] if item["kind"] == "position" else item["row"]),
    ))
    ordered = [*actions, *opening, *reminders]
    plan = budget.take(ordered, budget.remaining)
    omitted_positions = [item for item in ordered[len(plan):] if item["kind"] == "position"]
    position_omissions = list(section_omissions)
    omitted_wheel = sum(item["kind"] == "wheel" for item in ordered[len(plan):])
    if omitted_wheel:
        position_omissions.append(f"Wheel 另有 {omitted_wheel} 条状态提醒未展开")
    if omitted_positions:
        market = _upper(brief.get("market"))
        names = [f"{_upper(item['rows'][0].get('symbol'))} "
                 f"{_position_contract_label(item['rows'][0], market=market)}" for item in omitted_positions]
        position_omissions.append(f"整份上限 {limits['max_total_items']} 条，另有 {len(omitted_positions)} 条持仓动作/提醒未展开：" + "、".join(names))
    candidate_omissions = []
    for family in families:
        selected_count = sum(item["kind"] == "candidate" and item["family"] == family for item in plan)
        omitted = candidate_counts[family] - selected_count
        if omitted:
            candidate_omissions.append(
                f"{_STRATEGY_LABELS[family]} 本轮 {candidate_counts[family]} 个候选，"
                f"入选 {selected_count} 个，另有 {omitted} 个未展开")
    budget_notes = []
    if len(ordered) > len(plan):
        budget_notes.append(f"整份上限 {limits['max_total_items']} 张完整卡已触发；持仓先于开仓，开仓先于提醒。")
    return plan, {
        "budget_notes": budget_notes,
        "wheel_rows": [{**row, "selection_tier": item["tier"], "selection_rank": index}
            for row in wheel_batches for index, item in enumerate(plan)
            if (item["kind"] == "wheel" or item.get("wheel_batch") is not None)
            and row is (item["wheel_batch"] if item["kind"] == "candidate" else item["row"])],
        "position_total": len(positions), "position_actionable_total": actionable_total + sum(
            item["kind"] == "position" for item in reminders),
        "position_review_total": sum(item["kind"] == "position" for item in reminders), "position_hold_total": holds,
        "position_not_evaluable_total": unavailable, "position_omissions": position_omissions,
        "candidate_omissions": candidate_omissions,
    }


def _candidate_views(
    brief: Mapping[str, Any], *, plan: list[dict[str, Any]], loss_threshold: float, include_macro: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, list[Mapping[str, Any]]]]:
    out: list[dict[str, Any]] = []
    selected_by_family: dict[str, list[Mapping[str, Any]]] = {}
    market = _upper(brief.get("market"))
    for selection_rank, item in enumerate(plan):
        if item["kind"] != "candidate" or item.get("wheel_batch") is not None:
            continue
        family = item["family"]
        selected = [item["row"]]
        selected_by_family.setdefault(family, []).extend(selected)
        for position, row in enumerate(selected, start=1):
            rank = _positive_rank(row.get("rank"), fallback=position)
            fields = _candidate_metric_fields(row, family=family, market=market, loss_threshold=loss_threshold)
            choice = f"策略排序 {rank}"
            symbol = _upper(row.get("symbol")) or "未知标的"

            contract = _human_contract(
                expiration=row.get("expiration"),
                strike=row.get("strike"),
                option_type=row.get("option_type"),
                market=market,
                currency=_candidate_currency(row, market=market) if family in {"sell_put", "covered_call"} else None,
            )
            out.append(
                {
                    "family": family,
                    "rank": rank,
                    "selection_tier": item["tier"],
                    "selection_rank": selection_rank,
                    "choice": choice,
                    "symbol": symbol,
                    "candidate_id": str(row.get("candidate_id") or "") or None,
                    "title": (f"{symbol} · {contract}（{choice}）" if family in {"sell_put", "covered_call"}
                              else f"{symbol} · {_STRATEGY_LABELS[family]} · {contract}（{choice}）"),
                    "metric_fields": fields,
                    "event_identity": (f"{symbol} · {contract}（{choice}）" if family in {"sell_put", "covered_call"}
                                       else f"{symbol} · {_STRATEGY_LABELS[family]} · {contract}（{choice}）"),
                    "event_normal": _lower((row.get("event_risk") or {}).get("user_state")) == "confirmed_none"
                    if isinstance(row.get("event_risk"), Mapping) else False,
                    "event_summary": _candidate_event_summary(row),
                    "required_data_details": _candidate_required_data_details(row),
                    "macro_notes": _macro_candidate_notes(brief, row) if include_macro and family == "sell_put" else [],
                    "details": [
                        *_candidate_metric_details(row, family=family, market=market, fields=fields),
                        _candidate_event_line(row, family=family),
                    ],
                    "legs": [],
                    "event_line": _candidate_event_line(row, family=family),
                    "contract_card": f"{symbol} {contract}",
                    **_regular_candidate_card_fields(row, family=family, market=market),
                }
            )
    return out, selected_by_family


def _wheel_assignment_group_key(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
    if _lower(row.get("direction") or "call") != "call":
        return None
    identity = tuple(
        str(row.get(field) or "").strip()
        for field in ("account", "symbol", "broker", "currency")
    )
    if not all(identity) or not str(row.get("wheel_branch_id") or "").strip():
        return None
    try:
        price = Decimal(str(row.get("assignment_price")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    assigned_at_ms = row.get("assigned_at_ms")
    if not price.is_finite() or price <= 0 or type(assigned_at_ms) is not int or assigned_at_ms <= 0:
        return None
    return (identity[0].lower(), identity[1].upper(), identity[2], identity[3].upper(), price, assigned_at_ms)


def _wheel_annualized_return(row: Mapping[str, Any], *, direction: str) -> float | None:
    key = {
        "call": "annualized_net_premium_return",
        "put": "annualized_net_return_on_cash_basis",
    }.get(direction)
    if not key:
        return None
    value = _number(row.get(key))
    if value is None:
        return None
    return 0.0 if value == 0 else value


def _wheel_recommendation_group_key(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
    if (_lower(row.get("direction")) != "call" or row.get("has_final_candidate") is not True
            or type(row.get("recommended_contracts")) is not int or row["recommended_contracts"] <= 0
            or not row.get("wheel_branch_id") or not row.get("position_lot_id")):
        return None
    identity = tuple(str(row.get(field) or "").strip()
                     for field in ("account", "symbol", "broker", "currency", "expiration", "quote_observed_at_utc"))
    numbers = tuple(_decimal(row.get(field)) for field in ("strike", "sell_limit", "multiplier"))
    annualized = _wheel_annualized_return(row, direction="call")
    if (not all(identity) or not _expiration_label(identity[4])
            or any(value is None or value <= 0 for value in numbers)
            or numbers[2] != numbers[2].to_integral_value()
            or annualized is None
            or any(_decimal(row.get(field)) is None for field in
                   ("candidate_call_net_premium", "projected_lifecycle_net_pnl_if_called"))
            or row.get("projected_lifecycle_pnl_scope") not in
                   {"final_total_if_called", "cumulative_after_this_call"}):
        return None
    return (identity[0].lower(), identity[1].upper(), identity[2], identity[3].upper(),
            *identity[4:], *numbers, annualized, row.get("quote_update_time"), row["projected_lifecycle_pnl_scope"],
            tuple(_candidate_required_data_details(row)))


def _group_wheel_batches(
    rows: list[dict[str, Any]], *, recommendations: bool = False, summaries: bool = False,
) -> list[dict[str, Any]]:
    key_for = _wheel_recommendation_group_key if recommendations else _wheel_assignment_group_key
    keys = [key_for(row) for row in rows]
    if summaries:
        # Summarize known, unreserved Call shares with no candidate.
        keys = []
        for row in rows:
            coverage = row.get("coverage") or {}
            identity = tuple(str(row.get(field) or "").strip()
                             for field in ("account", "symbol", "broker", "currency"))
            covered_contracts = row.get("active_option_contracts") or []
            contract_keys = {
                (str(contract.get("underlying_symbol") or ""), str(contract.get("option_type") or ""),
                 str(contract.get("expiration_ymd") or ""), str(contract.get("strike") or ""))
                for contract in covered_contracts if isinstance(contract, Mapping)
            }
            fully_covered = (coverage.get("status") == "full"
                             and coverage.get("committed_shares") == coverage.get("target_shares")
                             and len(contract_keys) == 1 and all(next(iter(contract_keys)))
                             and len(covered_contracts) == sum(isinstance(item, Mapping) for item in covered_contracts))
            safe = (all(identity) and row.get("wheel_branch_id")
                    and _lower(row.get("direction")) == "call"
                    and ((coverage.get("status") == "none" and coverage.get("committed_shares") == 0)
                         or fully_covered)
                    and coverage.get("reserved_shares") == 0)
            keys.append((*identity, _lower(row.get("status")), row.get("reason_code"),
                         tuple(sorted(str(reason) for reason in row.get("reason_codes") or [])),
                         row.get("candidate_evidence_reason"), _wheel_diagnostic_signature(row),
                         tuple(sorted(contract_keys))) if safe else None)
    unsafe_symbols = {
        _upper(row.get("symbol"))
        for row, key in zip(rows, keys)
        if not recommendations and not summaries and _lower(row.get("direction") or "call") == "call" and key is None
    }
    cohorts: dict[tuple[Any, ...], list[int]] = {}
    for index, key in enumerate(keys):
        if key is not None and key[1] not in unsafe_symbols:
            cohorts.setdefault(key, []).append(index)
    replacements: dict[int, dict[str, Any]] = {}
    skipped: set[int] = set()
    for key, indices in cohorts.items():
        if len(indices) < 2:
            continue
        members = [rows[index] for index in indices]
        if any(
            not isinstance(row.get("coverage"), Mapping)
            or not isinstance(row.get("reason_codes"), list)
            or not isinstance(row["coverage"].get("reason_codes"), list)
            or any(not isinstance(reason, str) for reason in row["reason_codes"])
            or any(not isinstance(reason, str) for reason in row["coverage"]["reason_codes"])
            for row in members
        ):
            continue
        signatures = {
            (
                _lower(row.get("phase")), _lower(row.get("status")),
                _lower(row.get("reason_code")),
                _lower(row.get("candidate_evidence_reason")),
                tuple(sorted(set(row.get("reason_codes") or []))),
                _lower((row.get("coverage") or {}).get("status")),
                tuple(sorted(set((row.get("coverage") or {}).get("reason_codes") or []))),
                _wheel_diagnostic_signature(row),
                tuple(_candidate_required_data_details(row)),
            )
            for row in members
        }
        branch_ids = [str(branch) for row in members
                      for branch in (row.get("display_branch_ids") or [row["wheel_branch_id"]])]
        quantities: list[tuple[int, int, int, int, int]] = []
        for row in members:
            coverage = row.get("coverage") or {}
            values = (row.get("shares_remaining"), *(coverage.get(field) for field in (
                "target_shares", "committed_shares", "reserved_shares", "available_shares"
            )))
            if any(type(value) is not int or value < 0 for value in values):
                break
            shares, target, committed, reserved, available = values
            if target != shares or available != max(0, target - committed - reserved):
                break
            quantities.append(values)
        if (
            len(signatures) != 1 or len(set(branch_ids)) != len(branch_ids)
            or len(quantities) != len(members)
            or any(row.get("observation_candidate") for row in members)
            or (not recommendations and any(row.get("has_final_candidate") is not False or
                   type(row.get("recommended_contracts")) is not int or
                   row["recommended_contracts"] != 0 for row in members))
        ):
            continue
        if recommendations:
            # Historical P&L belongs to a stock lot; never add the same lot twice.
            if (len({row["position_lot_id"] for row in members}) != len(members)
                    or any(row["recommended_contracts"] * _decimal(row["multiplier"])
                           > row["coverage"]["available_shares"] for row in members)):
                continue
        grouped = dict(members[0])
        grouped["shares_remaining"] = sum(values[0] for values in quantities)
        grouped["coverage"] = {
            **dict(members[0]["coverage"]),
            **{
                field: sum(values[position] for values in quantities)
                for position, field in enumerate(("target_shares", "committed_shares", "reserved_shares", "available_shares"), start=1)
            },
        }
        grouped["active_option_contracts"] = [
            contract for member in members
            for contract in (member.get("active_option_contracts") or
                             ([{}] if member["coverage"]["committed_shares"] > 0 else []))
        ]
        grouped["display_batch_count"] = len(members)
        if recommendations:
            grouped["display_recommendation_group"] = True
            grouped["recommended_contracts"] = sum(row["recommended_contracts"] for row in members)
            grouped["granted_contracts"] = grouped["recommended_contracts"]
            for field in ("candidate_call_net_premium", "projected_lifecycle_net_pnl_if_called"):
                grouped[field] = sum((_decimal(row[field]) for row in members), Decimal(0))
            grouped["annualized_net_premium_return"] = key[9]
        elif not summaries:
            grouped["display_assignment_price"] = key[4]
        grouped["display_branch_ids"] = branch_ids
        replacements[indices[0]] = grouped
        skipped.update(indices[1:])
    return [replacements.get(index, row) for index, row in enumerate(rows) if index not in skipped]


def _wheel_batch_views(
    brief: Mapping[str, Any],
    *,
    diff: Mapping[str, Any],
    delivery_kind: str,
    selected_rows: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows = _group_wheel_batches([dict(item) for item in selected_rows], summaries=True)
    # Keep first-seen symbol order and original branch order within each symbol.
    symbol_order = {symbol: index for index, symbol in enumerate(dict.fromkeys(
        _upper(row.get("symbol")) for row in rows
    ))}
    rows.sort(key=lambda row: symbol_order[_upper(row.get("symbol"))])
    market = _upper(brief.get("market"))
    out: list[dict[str, Any]] = []
    for row in rows:
        symbol = _upper(row.get("symbol")) or "未知标的"
        branch_id = str(
            row.get("wheel_branch_id") or row.get("position_lot_id") or ""
        ).strip()
        grouped_count = row.get("display_batch_count")
        direction = _lower(row.get("direction") or "call")
        shares = max(0, int(row.get("shares_remaining") or 0))
        contracts = max(0, int(row.get("recommended_contracts") or 0))
        if _lower(brief.get("actionability")) == "blocked" and (
            contracts or not row.get("reason_codes")
        ):
            continue
        details = (
            [f"剩余股份：{shares:,} 股" if grouped_count else f"剩余股份：{shares} 股"]
            if direction == "call"
            else [f"剩余轮转：{max(0, int(row.get('remaining_contracts') or 0))} 张"]
        )
        if direction == "put" and _number(row.get("principal_anchor")) is not None:
            details.append(
                "本金锚："
                + _money(_number(row.get("principal_anchor")), market=market)
            )
        coverage = row.get("coverage") or {}
        coverage_status = coverage.get("status", "unavailable")
        labels = ({"full": "已全覆盖", "partial": "部分覆盖", "none": "未覆盖"} if direction == "call" else
                  {"full": "全部安排", "partial": "部分安排", "none": "尚未安排"})
        label = labels.get(coverage_status, {"unavailable": "待核实", "overallocated": "超额待核实",
            "not_applicable": "本阶段无待覆盖股份" if direction == "call" else "本阶段无待接股份"}.get(coverage_status, "待核实"))
        committed, target = coverage.get("committed_shares"), coverage.get("target_shares")
        # Compact only complete, consistent Call quantities; uncertain facts stay explicit.
        compact_coverage = (
            direction == "call" and coverage_status in {"full", "partial", "none"}
            and type(row.get("shares_remaining")) is int
            and all(type(coverage.get(key)) is int and coverage[key] >= 0
                    for key in ("target_shares", "committed_shares", "reserved_shares", "available_shares"))
            and target == shares and target > 0
            and committed + coverage["reserved_shares"] <= target
            and coverage["available_shares"] == target - committed - coverage["reserved_shares"]
        )
        if compact_coverage:
            details = []
        quantity = ""
        if compact_coverage and ((coverage_status == "full" and committed == target)
                                 or (coverage_status == "none" and committed == 0)):
            quantity = f" · {target:,} 股"
        elif committed is not None and target is not None:
            quantity = (f" · {committed:,} / {target:,} 股" if grouped_count else
                        f" · {committed} / {target} 股")
        details.append(f"{'CC 覆盖' if direction == 'call' else 'CSP 安排'}：{label}{quantity}")
        if direction == "call" and committed is not None and committed > 0:
            contracts_text = []
            for contract in row.get("active_option_contracts") or []:
                if not isinstance(contract, Mapping):
                    contracts_text.append("合约信息不完整")
                    continue
                expiration = str(contract.get("expiration_ymd") or "")
                strike = _decimal(contract.get("strike"))
                if (not _expiration_label(expiration) or strike is None or strike <= 0
                        or _lower(contract.get("option_type")) != "call"
                        or _upper(contract.get("underlying_symbol")) != symbol):
                    contracts_text.append("合约信息不完整")
                else:
                    contracts_text.append(f"{expiration[:10]} {_decimal_text(strike)} Call")
            details.append("覆盖期权：" + "；".join(dict.fromkeys(contracts_text or ["合约信息待核实"])))
        if coverage.get("reserved_shares"):
            reserved = coverage["reserved_shares"]
            details.append(f"意图预留：{reserved:,} 股" if grouped_count else f"意图预留：{reserved} 股")
        if not compact_coverage and coverage.get("available_shares") is not None:
            available = coverage["available_shares"]
            available_text = f"{available:,}" if grouped_count else str(available)
            label = "分支合计剩余" if grouped_count else "分支剩余"
            details.append(f"{label}：{available_text} 股")
        price = _number(row.get("sell_limit"))
        observed = str(row.get("quote_observed_at_utc") or "").strip()
        if contracts > 0 and (price is None or price <= 0 or not observed):
            contracts = 0
            details.append("建议价格暂不可用")
        if contracts > 0:
            expiration = str(row.get("expiration") or "").strip()
            strike = _number(row.get("strike"))
            contract = _human_contract(
                expiration=expiration,
                strike=strike,
                option_type=direction,
                market=market,
            )
            details.append(f"建议：卖出 {contracts} 张 {contract}")
            details.append(f"建议限价：{row.get('currency') or ('HKD' if market == 'HK' else 'USD')} {price:g}")
            if direction != "call":
                details.append(f"报价采集时间：{observed}")
            if row.get("quote_update_time"):
                details.append(f"行情更新时间：{row['quote_update_time']}")
            premium = _number(
                row.get(
                    "candidate_put_net_premium"
                    if direction == "put"
                    else "candidate_call_net_premium"
                )
            )
            if premium is not None:
                annualized = _wheel_annualized_return(row, direction=direction)
                suffix = f"（折算年化 {_percent(annualized)}）" if annualized is not None else ""
                details.append(f"本轮预计净权利金：{_money(premium, market=market)}{suffix}")
            lifecycle_pnl = _number(
                row.get("projected_lifecycle_net_pnl_if_called")
            )
            if lifecycle_pnl is not None:
                label = (
                    "最终全部叫走后预计总收益"
                    if _lower(row.get("projected_lifecycle_pnl_scope"))
                    == "final_total_if_called"
                    else "本轮行权后预计累计净收益"
                )
                details.append(f"{label}：{_money(lifecycle_pnl, market=market)}")
            remainder = _number(row.get("replenishment_cash_remainder"))
            if direction == "put" and remainder is not None:
                details.append(
                    f"预计补仓后剩余现金：{_money(remainder, market=market)}"
                )
        else:
            reasons = list(row.get("reason_codes") or [])
            observation = row.get("observation_candidate")
            if isinstance(observation, Mapping) and direction == "call":
                contract = _human_contract(
                    expiration=str(observation.get("expiration") or observation.get("expiration_ymd") or ""),
                    strike=_number(observation.get("strike")),
                    option_type="call", market=market,
                )
                details.append(f"观察候选：{contract}；待交收确认，额度确认前不可执行")
            if row.get("reason_code"):
                reasons.append(row["reason_code"])
            reasons.extend(coverage.get("reason_codes") or [])
            reasons = reasons or [row.get("status")]
            if compact_coverage and coverage["available_shares"] == 0:
                reasons = [reason for reason in reasons
                           if reason not in ("wheel_capacity_fully_committed_or_reserved", "ready")]
            if reasons:
                details.append("状态：" + "；".join(dict.fromkeys(
                    _wheel_reason_text(reason) for reason in reasons
                )))
        details.extend(_wheel_candidate_diagnostic_details(row))
        details.extend(_candidate_required_data_details(row))
        section = "待安排" if direction == "put" else "覆盖待核实"
        title = f"{symbol} · Wheel {direction.title()}"
        compact_line = False
        if direction == "call" and compact_coverage:
            section = "未覆盖" if committed < target else "已覆盖"
            title = f"{symbol} · {'未覆盖' if committed < target else '已覆盖'} {target - committed if committed < target else committed:,} 股"
            # Existing coverage is a fact; reservations are still uncovered shares.
            details = [detail for detail in details if not detail.startswith("CC 覆盖：")]
            if 0 < committed < target:
                details.insert(0, f"已覆盖：{committed:,} 股")
            if committed == target:
                ordinary = {"wheel_capacity_fully_committed_or_reserved", "ready", "option_open", "wheel_call_open"}
                reasons = [*(row.get("reason_codes") or []), row.get("reason_code")]
                safe = (row.get("recommended_contracts") == 0 and not row.get("observation_candidate")
                        and _lower(row.get("status")) in {"ready", "option_open", "call_open", "wheel_call_open"}
                        and not coverage.get("reason_codes")
                        and all(not reason or reason in ordinary for reason in reasons)
                        and not _wheel_candidate_diagnostic_details(row)
                        and not _candidate_required_data_details(row))
                if safe and len(set(contracts_text)) == 1 and "合约信息" not in contracts_text[0]:
                    title = f"{symbol} · {committed:,} 股 · {contracts_text[0]}"
                    details = []
                    compact_line = True
                elif len(set(contracts_text)) > 1:
                    details = [detail for detail in details if not detail.startswith("覆盖期权：")]
                    details.insert(0, "各合约覆盖股数待核实")
                    details[1:1] = [f"覆盖期权：{contract}" for contract in dict.fromkeys(contracts_text)]
        elif direction == "call":
            title = f"{symbol} · 覆盖待核实"
        # The section carries the state, so omit the repeated status label.
        details = [detail.removeprefix("状态：") for detail in details]
        out.append(
            {
                "title": title,
                "coverage_section": section,
                "compact_line": compact_line,
                "symbol": symbol,
                "selection_tier": row.get("selection_tier", "C"),
                "selection_rank": row.get("selection_rank", len(out)),
                "display_branch_ids": row.get("display_branch_ids") or [branch_id],
                "details": details,
            }
        )
    order = {"未覆盖": 0, "待安排": 1, "覆盖待核实": 2, "已覆盖": 3}
    out.sort(key=lambda item: order[item["coverage_section"]])
    return out


def _wheel_diagnostic_signature(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
    diagnostics = row.get("candidate_diagnostics")
    if not isinstance(diagnostics, list):
        return None
    return tuple(sorted((str(item.get("outcome") or ""), str(item.get("reason_code") or ""),
                         str(item.get("expiration") or ""), str(item.get("contract_count")))
                        for item in diagnostics if isinstance(item, Mapping)))


def _wheel_candidate_diagnostic_details(row: Mapping[str, Any]) -> list[str]:
    diagnostics = row.get("candidate_diagnostics") or []
    if any(isinstance(item, Mapping) and item.get("outcome") == "unavailable" for item in diagnostics):
        return ["部分合约数据不可用，相关候选评估不完整"]
    if {row.get("reason_code"), row.get("candidate_evidence_reason")} & {
        "partial_data", "data_unavailable", "wheel_candidate_data_unavailable"
    } and not row.get("required_data_coverage"):
        return ["候选数据不完整，暂无法评估"]
    return []


def _wheel_gap_reminders(brief: Mapping[str, Any]) -> list[str]:
    # Missing evidence stays visible even when its non-trading status card
    # cannot fit the account quota. Reuse the source reasons; never infer capacity.
    gap_reasons = {
        "coverage_quantity_unavailable", "coverage_overallocated", "strategy_attribution_conflict",
        "share_capacity_oversubscribed", "share_capacity_fact_unavailable", "partial_data", "wheel_scan_failed",
        "wheel_scan_prerequisite_unavailable", "wheel_coverage_facts_unavailable",
        "wheel_cash_capacity_unavailable", "data_unavailable", "wheel_candidate_data_unavailable",
        "multiplier_unproven", "multiplier_conflict", "assignment_cash_facts_unavailable",
        "assignment_currency_unavailable", "wheel_integrity_conflict", "linkage_unresolved",
        "wheel_call_settlement_allocation_pending", "broker_ledger_stock_lock_overlap_unproven",
    }
    grouped: dict[str, set[str]] = {}
    for row in brief.get("wheel_batches") or []:
        if not isinstance(row, Mapping):
            continue
        coverage = row.get("coverage") if isinstance(row.get("coverage"), Mapping) else {}
        reasons = [*(row.get("reason_codes") or []), row.get("reason_code"),
                   *(coverage.get("reason_codes") or [])]
        subject = f"{_upper(row.get('symbol')) or '未知标的'} Wheel {str(row.get('direction') or 'call').title()}"
        if row.get("candidate_evidence_reason") in gap_reasons:
            reasons.append(row["candidate_evidence_reason"])
        if any(isinstance(item, Mapping) and item.get("outcome") == "unavailable"
               for item in row.get("candidate_diagnostics") or []):
            reasons.append("partial_data")
        for reason in reasons:
            if isinstance(reason, str) and reason in gap_reasons:
                grouped.setdefault(reason, set()).add(subject)
    reminders = []
    for reason, subjects in sorted(grouped.items()):
        shown = "、".join(sorted(subjects)[:3])
        if len(subjects) > 3:
            shown += f"（另有 {len(subjects) - 3} 个标的/方向，共 {len(subjects)} 个）"
        description = reason if reason.startswith("数据说明：") else _wheel_reason_text(reason)
        reminders.append("缺口摘要：" + shown + " · " + description)
    return list(dict.fromkeys(reminders))


def _wheel_reason_text(value: Any) -> str:
    if value is not None and not isinstance(value, str):
        return "状态原因待核实"
    reason = _lower(value)
    return {
        "wheel_disabled": "策略已关闭，现有生命周期继续监控",
        "option_close_settlement_pending": "待交收确认，股份暂不计入可覆盖额度",
        "wheel_call_settlement_allocation_pending": "多分支备兑期权已终结，待核对交割归属分配",
        "broker_ledger_stock_lock_overlap_unproven": "券商冻结股数与账本锁股重叠关系待核实",
        "wheel_capacity_fully_committed_or_reserved": "分支额度已覆盖或预留，无新增建议",
        "coverage_quantity_unavailable": "覆盖数量待核实",
        "coverage_overallocated": "覆盖或预留超过分支额度，待核实",
        "wheel_suggested_price_unavailable": "建议价格暂不可用",
        "strategy_attribution_conflict": "成交策略归属冲突，暂停新增建议",
        "wheel_call_open": "已有 Wheel Call，等待后续状态",
        "wheel_call_pending": "已有 Call intent，等待成交或取消",
        "wheel_put_open": "已有 Wheel Put，等待后续状态",
        "wheel_put_pending": "已有 Put intent，等待成交或取消",
        "pending_decision": "等待确认是否启动下一阶段监控",
        "option_open": "已有 Wheel 期权，等待后续状态",
        "intent_pending": "已有意图，等待手工成交或取消",
        "residual_capacity": "仍有剩余容量，等待下一轮评估",
        "linkage_unresolved": "成交归属待人工确认",
        "converted": "本阶段已转换，等待下一分支决定",
        "manual_ended": "本分支已人工结束",
        "cash_capacity_insufficient": "可用现金不足",
        "share_capacity_insufficient": "可覆盖股份不足",
        "share_capacity_fact_unavailable": "账户净覆盖额度未核实，仅供观察",
        "share_capacity_oversubscribed": "Short Call 覆盖超过持股，高风险",
        "no_candidate": "暂无合适合约",
        "partial_data": "部分合约无法评估",
        "wheel_scan_failed": "Wheel 扫描失败",
        "wheel_scan_prerequisite_unavailable": "扫描前置数据不可用",
        "wheel_coverage_facts_unavailable": "股票覆盖数据不可用",
        "wheel_cash_capacity_unavailable": "现金容量数据不可用",
        "data_unavailable": "候选数据不足，无法评估",
        "wheel_candidate_data_unavailable": "候选数据不足，无法评估",
        "multiplier_unproven": "合约乘数来源未核实，暂停推荐",
        "multiplier_conflict": "合约乘数冲突，暂停推荐",
        "assignment_cash_facts_unavailable": "指派交割金额或实际费用证据不完整，暂停推荐",
        "assignment_currency_unavailable": "指派交割币种缺失，暂停推荐",
        "wheel_integrity_conflict": "批次事实存在冲突，暂停推荐",
    }.get(reason, reason or "当前等待下一轮评估")


def _candidate_currency(candidate: Mapping[str, Any], *, market: str) -> str:
    metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), Mapping) else {}
    return (native_option_currency(metrics.get("currency"))
            or native_option_currency(candidate.get("currency"))
            or native_option_currency(symbol=candidate.get("symbol"), market=market))


def _candidate_metric_fields(
    candidate: Mapping[str, Any],
    *,
    family: str,
    market: str,
    loss_threshold: float = _DEFAULT_CSP_LOSS_THRESHOLD,
) -> dict[str, Any]:
    metrics = candidate.get("metrics")
    values = metrics if isinstance(metrics, Mapping) else {}
    fields: dict[str, Any] = {}
    mid = _number(values.get("mid"))
    bid = _number(values.get("bid"))
    ask = _number(values.get("ask"))
    if family in {"sell_put", "covered_call"}:
        currency = _candidate_currency(candidate, market=market)
        fields["quote"] = "建议卖出限价 " + native_option_amount(values.get("sell_limit"), currency, quote=True)
        if mid is None and (bid is not None or ask is not None):
            bid_text = native_option_amount(bid, currency, quote=bid != 0) if bid is not None else "-"
            ask_text = native_option_amount(ask, currency, quote=ask != 0) if ask is not None else "-"
            fields["quote"] += f" · Bid/Ask {bid_text}/{ask_text}"
    elif mid is not None:
        fields["quote"] = f"权利金 {_money(mid, market=market)}"
    elif bid is not None or ask is not None:
        bid_text = _money(bid, market=market) if bid is not None else "-"
        ask_text = _money(ask, market=market) if ask is not None else "-"
        fields["quote"] = f"Bid/Ask {bid_text}/{ask_text}"

    # design 15.5: period (non-annualized) net return is the primary metric;
    # the existing annualized calculation is displayed as 折算年化 for ordinary candidates.
    period_key = {
        "sell_put": "period_net_return_on_cash_basis",
        "covered_call": "period_net_premium_return",
    }.get(family)
    period = _number(values.get(period_key)) if period_key else None
    if period is None:
        period = _number(values.get("period_net_return"))
    if period is not None:
        fields["period"] = f"持有期净收益 {_percent(period)}"
    annualized_key = {
        "sell_put": "annualized_net_return_on_cash_basis",
        "covered_call": "annualized_net_premium_return",
    }.get(family)
    annualized = _number(values.get(annualized_key)) if annualized_key else None
    if annualized is not None:
        fields["annualized"] = f"{'折算年化' if family in {'sell_put', 'covered_call'} else '门槛年化'} {_percent(annualized)}"
    delta = _number(values.get("delta"))
    if delta is not None:
        fields["delta"] = f"Delta {delta:.2f}"
    dte = _number(values.get("dte"))
    if dte is not None:
        fields["dte"] = f"{max(0, int(dte))} 天"
    net_income = _number(values.get("net_income"))
    if net_income is not None:
        fields["income"] = (f"净权利金 {native_option_amount(net_income, _candidate_currency(candidate, market=market))}/张"
                            if family in {"sell_put", "covered_call"} else f"预计净收入 {_money(net_income, market=market)}")
    if family in {"sell_put", "covered_call"}:
        contracts = _capacity_contracts(candidate)
        fields["capacity"] = (
            f"最多 {contracts} 手" if contracts is not None else "最多手数暂不可用"
        )
    if family == "sell_put":
        loss = _number(values.get("max_loss_per_contract"))
        if loss is not None and loss > 0 and currency:
            amount = native_option_amount(loss, currency).removesuffix(".00")
            ratio = _number(values.get("max_loss_nav_pct_per_contract"))
            share = "占组合暂不可用"
            if ratio is not None and ratio > 0:
                warning = "⚠️ " if ratio > loss_threshold else ""
                share = f"{warning}占组合 {ratio:.2%}"
            fields["max_loss"] = f"最大亏损 {amount}/张（{share}）"
    if family in {"sell_put", "covered_call"}:
        sizing = []
        is_current_basis = values.get("position_sizing_basis") in {
            POSITION_SIZING_BASIS, CANDIDATE_POSITION_SIZING_BASIS,
        }
        labels = (
            (("当前", "symbol_concentration_current"),
             ("指派后", "symbol_concentration_after_existing_assignments"),
             ("再卖 1 张指派后", "symbol_concentration_after"))
            if is_current_basis else
            (("当前", "symbol_concentration_current"),
             ("指派后", "symbol_concentration_after_existing_puts"),
             ("再卖 1 张指派后", "symbol_concentration_after"))
        )
        for label, key in labels:
            value = _number(values.get(key))
            sizing.append(f"{label} {_percent(value) if value is not None else '暂不可用'}")
        fields["sizing"] = sizing
        sizing_gap = _classify_candidate_sizing_gap(
            values,
            is_current_basis=is_current_basis,
            has_valid_capacity=_has_valid_raw_capacity(candidate),
        )
        if sizing_gap is not None:
            fields["sizing_gap"] = sizing_gap
        advisory_notes = _candidate_spread_and_earnings_notes(
            candidate, family=family, market=market,
        )
        if advisory_notes:
            fields["advisory_notes"] = advisory_notes
        vol_status = _candidate_vol_status_line(values)
        if vol_status:
            fields["vol_status"] = vol_status
    return fields


def _has_nonempty_event_list(value: Any) -> bool:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False
        try:
            decoded = json.loads(stripped)
        except Exception:
            return False
        return isinstance(decoded, list) and bool(decoded)
    return isinstance(value, (list, tuple)) and bool(value)


def _valid_iso_date_token(value: Any) -> str | None:
    raw = str(value or "").strip()[:10]
    if len(raw) != 10:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _nonblocking_earnings_dates(ev_risk: Mapping[str, Any]) -> list[str]:
    dates: set[str] = set()
    for field in ("earnings_nonblocking_event_dates", "nonblocking_event_dates"):
        raw = ev_risk.get(field)
        if isinstance(raw, str):
            for token in raw.split(","):
                parsed = _valid_iso_date_token(token)
                if parsed:
                    dates.add(parsed)
        elif isinstance(raw, (list, tuple)):
            for token in raw:
                parsed = _valid_iso_date_token(token)
                if parsed:
                    dates.add(parsed)
    for field in ("nonblocking_events", "earnings_nonblocking_events"):
        raw_events = ev_risk.get(field)
        if isinstance(raw_events, str):
            try:
                decoded = json.loads(raw_events)
            except Exception:
                decoded = []
            raw_events = decoded if isinstance(decoded, list) else []
        if isinstance(raw_events, (list, tuple)):
            for item in raw_events:
                if not isinstance(item, Mapping):
                    continue
                parsed = _valid_iso_date_token(item.get("earnings_date") or item.get("event_date"))
                if parsed:
                    dates.add(parsed)
    if (
        not dates
        and _lower(ev_risk.get("user_state")) == "confirmed_event"
        and ev_risk.get("in_attention_window") is False
    ):
        fallback_items = ev_risk.get("events") or (
            [ev_risk.get("nearest_event")] if isinstance(ev_risk.get("nearest_event"), Mapping) else []
        )
        for item in fallback_items:
            if not isinstance(item, Mapping):
                continue
            ev_type = _lower(item.get("event_type"))
            if ev_type and ev_type != "earnings":
                continue
            parsed = _valid_iso_date_token(item.get("event_date") or item.get("earnings_date"))
            if parsed:
                dates.add(parsed)
    return sorted(dates)


def _candidate_vol_status_line(metrics: Mapping[str, Any]) -> str | None:
    """Build at most one concise read-only volatility status line; quiet when stable and clean."""

    parts: list[str] = []
    direction = _lower(metrics.get("vol_direction_status"))
    basis = _lower(metrics.get("vol_direction_basis"))
    rv_direction = _lower(metrics.get("rv_direction_status"))
    iv_sessions = _number(metrics.get("iv_history_sessions"))

    if direction == "expanding":
        if basis == "rv_only_iv_cold_start":
            parts.append("波动率扩张（RV走高，谨防接飞刀）")
        else:
            parts.append("波动率扩张（谨防接飞刀）")
    elif direction == "falling_from_high":
        if basis == "rv_only_iv_cold_start":
            parts.append("高位拐头回落（RV回落）")
        else:
            parts.append("高位拐头回落")
    elif direction == "insufficient_history":
        if rv_direction == "insufficient_history":
            parts.append("方向样本不足（历史数据不足）")
        elif iv_sessions is not None and 1 <= int(iv_sessions) < 3:
            parts.append(f"方向样本不足（IV仅{int(iv_sessions)}日）")
        else:
            parts.append("方向样本不足（IV<3日）")

    if metrics.get("rv_jump_contaminated") is True:
        cleaned = _number(metrics.get("rv_jump_cleaned_rv"))
        if cleaned is not None and cleaned > 0:
            parts.append(f"RV含单日跳空污染（去跳空≈{_percent(cleaned)}）")
        else:
            parts.append("RV含单日跳空污染")

    if not parts:
        return None
    return "📊 波动率状态：" + " · ".join(parts)


def _candidate_spread_and_earnings_notes(
    candidate: Mapping[str, Any],
    *,
    family: str,
    market: str,
) -> list[str]:
    if family not in {"sell_put", "covered_call"}:
        return []
    notes: list[str] = []
    metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), Mapping) else {}
    spread_ratio = _number(metrics.get("spread_ratio"))
    if spread_ratio is not None and spread_ratio > 0.20:
        half_spread = _number(metrics.get("half_spread_cost"))
        cost_note = f"，半价差约 {_money(half_spread, market=market)}" if half_spread is not None else ""
        notes.append(
            f"⚠️ 盘口偏宽（价差 {_percent(spread_ratio)}{cost_note}）：请耐心挂限价单，切勿市价追单"
        )
    ev_risk = candidate.get("event_risk") if isinstance(candidate.get("event_risk"), Mapping) else {}
    nonblocking_dates = _nonblocking_earnings_dates(ev_risk)
    crosses_nonblocking = bool(
        nonblocking_dates
        or _has_nonempty_event_list(ev_risk.get("nonblocking_events"))
        or _has_nonempty_event_list(ev_risk.get("earnings_nonblocking_events"))
        or str(ev_risk.get("earnings_nonblocking_event_dates") or ev_risk.get("nonblocking_event_dates") or "").strip()
        or str(ev_risk.get("classification") or ev_risk.get("earnings_classification") or "").strip().lower() == "nonblocking"
    )
    alt = candidate.get("non_earnings_alternative") if isinstance(candidate.get("non_earnings_alternative"), Mapping) else None
    alt_contract = str(alt.get("contract_symbol") or "").strip() if alt is not None else ""
    if crosses_nonblocking or alt_contract:
        if nonblocking_dates:
            date_text = "、".join(nonblocking_dates)
            notes.append(f"📅 跨财报事件溢价提示（{date_text}）：本合约跨过财报日，IV 可能包含事件溢价")
        else:
            notes.append("📅 跨财报事件溢价提示：本合约跨过财报日，IV 可能包含事件溢价")
    if alt is not None and alt_contract:
        alt_dte = _number(alt.get("dte"))
        alt_strike = _number(alt.get("strike"))
        alt_ann = _number(alt.get("annualized_return"))
        dte_txt = f"DTE {int(alt_dte)}d" if alt_dte is not None else ""
        k_txt = f"K={alt_strike:g}" if alt_strike is not None else ""
        ann_txt = f"年化 {_percent(alt_ann)}" if alt_ann is not None else ""
        alt_meta = " / ".join(part for part in (dte_txt, k_txt, ann_txt) if part)
        notes.append(f"↳ 同标的无财报备选：{alt_contract}（{alt_meta}）" if alt_meta else f"↳ 同标的无财报备选：{alt_contract}")
    return notes


def _candidate_metric_details(
    candidate: Mapping[str, Any],
    *,
    family: str,
    market: str,
    fields: Mapping[str, Any] | None = None,
) -> list[str]:
    if fields is None:
        fields = _candidate_metric_fields(candidate, family=family, market=market)
    parts = [fields[key] for key in (
        "quote", "period", "annualized", "delta", "dte", "income", "capacity",
    ) if fields.get(key)]
    details = [" · ".join(parts)] if parts else []
    if family in {"sell_put", "covered_call"}:
        metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), Mapping) else {}
        details.extend(_candidate_spread_and_earnings_notes(candidate, family=family, market=market))
        if metrics.get("intraday_vol_underestimation_alert") is True:
            details.append("⚡ 日内振幅偏高：Yang-Zhang 波动率高于收盘 RV 超过 30%，注意盘中剧烈波动风险")
        if metrics.get("low_vol_cone_alert") is True:
            cone_status = str(metrics.get("rv_cone_status") or "").strip().lower()
            if cone_status == "complete":
                pct_val = _number(metrics.get("rv_percentile_252d"))
                if pct_val is not None:
                    details.append(f"📉 低波环境提示：当前 20d RV 处于近 1 年 {_percent(pct_val)} 分位，权利金偏薄")
            elif cone_status == "partial":
                pct_val = _number(metrics.get("rv_percentile_observed"))
                sample_n = _number(metrics.get("cone_sample_count"))
                if pct_val is not None and sample_n is not None:
                    details.append(
                        f"📉 低波环境提示：当前 20d RV 处于近 {int(sample_n)} 个交易日样本分位（不足 1 年，{_percent(pct_val)} 分位），权利金偏薄"
                    )
        vol_status_line = _candidate_vol_status_line(metrics)
        if vol_status_line:
            details.append(vol_status_line)
    if fields.get("max_loss"):
        details.append(fields["max_loss"])
    if fields.get("sizing"):
        details.append("Position Sizing：" + " · ".join(fields["sizing"]))
    details.extend(_candidate_required_data_details(candidate))
    return details


def _regular_candidate_card_fields(
    candidate: Mapping[str, Any],
    *,
    family: str,
    market: str,
) -> dict[str, str]:
    metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), Mapping) else {}
    mid = _number(metrics.get("mid"))
    bid = _number(metrics.get("bid"))
    ask = _number(metrics.get("ask"))
    if family in {"sell_put", "covered_call"}:
        premium = native_option_amount(metrics.get("sell_limit"), _candidate_currency(candidate, market=market), quote=True)
    elif mid is not None:
        premium = _money(mid, market=market)
    elif bid is not None or ask is not None:
        bid_text = _money(bid, market=market) if bid is not None else "—"
        ask_text = _money(ask, market=market) if ask is not None else "—"
        premium = f"{bid_text}/{ask_text}"
    else:
        premium = "—"
    net_income = _number(metrics.get("net_income"))
    income_card = premium
    if net_income is not None:
        income_card += f" / 净权利金 {native_option_amount(net_income, _candidate_currency(candidate, market=market))}/张" if family in {"sell_put", "covered_call"} else f" / {_money(net_income, market=market)}"
    annualized_key = {
        "sell_put": "annualized_net_return_on_cash_basis",
        "covered_call": "annualized_net_premium_return",
    }.get(family)
    annualized = _number(metrics.get(annualized_key)) if annualized_key else None
    delta = _number(metrics.get("delta"))
    dte = _number(metrics.get("dte"))
    capacity = _capacity_contracts(candidate)
    risk_parts: list[str] = []
    if delta is not None:
        risk_parts.append(f"Δ {delta:.2f}")
    if dte is not None:
        risk_parts.append(f"{max(0, int(dte))}天")
    if capacity is not None:
        action = "可卖" if family == "covered_call" else "可开"
        risk_parts.append(f"{action}{capacity}手")
    return {
        "income_card": income_card,
        "annualized_card": _percent(annualized) if annualized is not None else "—",
        "risk_capacity_card": " · ".join(risk_parts) or "—",
    }


def _candidate_event_summary(candidate: Mapping[str, Any]) -> list[str]:
    risk = candidate.get("event_risk") if isinstance(candidate.get("event_risk"), Mapping) else {}
    state = _lower(risk.get("user_state"))
    if state == "confirmed_none":
        return []
    if state != "confirmed_event":
        return ["事件数据不完整"]
    summaries = []
    for event in risk.get("events") or [risk.get("nearest_event")]:
        event = event if isinstance(event, Mapping) else {}
        label = _EVENT_TYPE_LABELS.get(_lower(event.get("event_type")))
        event_date = _event_date_label(event.get("event_date"), compact=True)
        summaries.append(f"{event_date} {label}" if event_date and label else "事件数据不完整")
    return summaries


def _candidate_event_line(candidate: Mapping[str, Any], *, family: str) -> str:
    risk = candidate.get("event_risk") if isinstance(candidate.get("event_risk"), Mapping) else {}
    state = _lower(risk.get("user_state"))
    if state == "confirmed_none":
        return "已确认当前期权到期前没有近期重要事件；执行前仍需复核报价。"
    if state != "confirmed_event":
        return "近期事件数据不完整，当前无法确认没有重要事件；执行前需要再次检查。"

    event = risk.get("nearest_event") if isinstance(risk.get("nearest_event"), Mapping) else {}
    event_label = _event_label(event)
    relation = _event_expiry_relation_text(risk, family=family)
    if not event_label:
        return "近期事件数据不完整，当前无法确认没有重要事件；执行前需要再次检查。"
    relation_text = f"，{relation}" if relation else ""
    if risk.get("in_attention_window") is False:
        return (
            f"预计 {event_label}{relation_text}，位于到期前 6 个自然日硬窗口之外，"
            "不触发财报过滤；执行前仍需复核事件和报价。"
        )
    return f"预计 {event_label}{relation_text}；执行前需要重新确认事件窗口和报价。"


def _position_views(
    brief: Mapping[str, Any], *, plan: list[dict[str, Any]], include_macro: bool = False,
) -> list[dict[str, Any]]:
    selected = [item for item in plan if item["kind"] == "position"]
    market = _upper(brief.get("market"))
    out: list[dict[str, Any]] = []
    for item in selected:
        group = item["rows"]
        row = group[0]
        symbol = _upper(row.get("symbol")) or "未知标的"
        strategy = _position_strategy_label(row)
        contract = _position_contract_label(row, market=market)
        title_parts = [symbol]
        if strategy:
            title_parts.append(strategy)
        if contract:
            title_parts.append(contract)
        status = _position_status_label(row)
        display_kind = (
            "fact_review"
            if _is_position_fact_review(row)
            else "advice"
        )
        roll = daily_brief_position_roll(row)
        roll_fields: dict[str, Any] = {}
        if roll is not None:
            targets = [member["roll_advice"]["candidates"][0] for member in group]
            contracts = sum(
                _whole_number(target.get("contracts", member["roll_advice"]["position"].get("contracts_open"))) or 0
                for member, target in zip(group, targets)
            )
            net_credit = sum((Decimal(str(target["net_credit"])) for target in targets), Decimal(0))
            identities = [
                daily_brief_position_roll_identity(member, account=brief.get("account"), market=brief.get("market"))
                for member in group
            ]
            roll_fields = {
                "lot_count": len(group), "contracts": contracts, "net_credit": float(net_credit),
                "target_contract": roll[1]["contract"],
                "roll_identities": identities,
            }
            details = _position_roll_details(row, market=market, selected=roll, contracts=contracts, multiple_lots=len(group) > 1)
            close_members = [member for member in group if _position_close_is_eligible(member)]
            if close_members:
                status = _position_status_label(close_members[0])
                details.append("平仓与移仓互斥：两种方案仅可择一执行，不能同时执行。")
                for index, member in enumerate(group, start=1):
                    if not _position_close_is_eligible(member):
                        continue
                    close_row = {key: value for key, value in member.items() if key != "roll_advice"}
                    close_details = _position_close_details(close_row, market=market, status="建议平仓")
                    prefix = f"第 {index} 笔建议平仓：" if len(group) > 1 else ""
                    details.extend(prefix + detail for detail in close_details)
        else:
            details = _position_close_details(row, market=market, status=status)
            if len(group) > 1:
                details = [f"合计 {len(group)} 笔持仓；逐笔平仓参考如下。", *[
                    f"第 {index} 笔：{detail}"
                    for index, member in enumerate(group, start=1)
                    for detail in _position_close_details(member, market=market, status=status)
                ]]
            if display_kind == "fact_review":
                deadline = _business_deadline(row)
                status = f"持仓提醒 · {status}"
                reason = str(row.get("reason") or "").strip()
                details = [reason] if reason else []
                facts: list[str] = []
                sessions = _whole_number(row.get("remaining_trading_sessions"))
                minimum = _whole_number(row.get("remaining_trading_sessions_min"))
                maximum = _whole_number(row.get("remaining_trading_sessions_max"))
                if sessions is not None:
                    facts.append(f"剩余交易日 {sessions} 天")
                elif minimum is not None and maximum is not None:
                    facts.append(f"剩余交易日 {minimum}–{maximum} 天")
                delta = _number(row.get("delta"))
                if delta is not None:
                    facts.append(f"Delta {delta:g}")
                if facts:
                    details.append(" · ".join(facts))
                # A hold decision needs session evidence, not an intraday deadline.
                # Only an explicitly supplied time can require time verification.
                for key, label in (
                    ("last_trading_at_utc", "最后交易时间"),
                    ("assignment_deadline_at_utc", "指派截止时间"),
                    ("event_at_utc", "事件时间"),
                ):
                    if row.get(key):
                        confirmed = _confirmed_time(row[key])
                        details.append(f"{label}：{confirmed.isoformat()}" if confirmed else
                                       f"{label}待核实：来源未提供带时区的有效时刻。")
                if deadline:
                    status = "持仓时间提醒"
        compact = roll is None and row.get("policy_version") == V4_CLOSE_POLICY_VERSION and _position_close_is_eligible(row)
        crossing = _macro_position_crossing(brief, group) if include_macro else ""
        if crossing and roll is not None:
            details.append("宏观｜" + crossing)
        macro_tag = "（" + crossing.replace("（", " ").replace("）", "") + "）" if crossing and roll is None and display_kind == "advice" else ""
        out.append(
            {
                "macro_tag": macro_tag,
                "title": " · ".join(title_parts),
                "holding": " · ".join(title_parts),
                "compact_close": v4_close_lines(row)[0] if compact else "",
                "warning_lots": [
                    member["position_lot_id"] for member in group
                    if member.get("position_lot_id") and _position_close_is_eligible(member)
                    and (member.get("metrics") or {}).get("previous_abs_delta") is not None
                ],
                "status": status,
                "display_kind": display_kind,
                "section": item.get("section", "info"),
                "selection_rank": item.get("selection_rank", len(out)),
                "lot_count": len(group),
                "has_close_alternative": roll is not None and any(_position_close_is_eligible(member) for member in group),
                "roll_identity": daily_brief_position_roll_identity(
                    row, account=brief.get("account"), market=brief.get("market")),
                "is_roll": roll is not None,
                "roll_header": f"{symbol}｜{'向上移仓' if roll and roll[0] == 'roll_up' else '向下移仓'}" if roll else "",
                "recommendation": _lower(row.get("recommendation")),
                "details": details,
                **roll_fields,
                **_position_card_fields(row, market=market, status=status),
            }
        )
    return out


def _position_strategy_label(row: Mapping[str, Any]) -> str:
    family = _lower(row.get("strategy_family"))
    if family == "covered_call":
        return ""
    if family == "combo_yield":
        leg = _COMBO_LEG_LABELS.get(_lower(row.get("leg_role")))
        return f"组合增强（{leg}）" if leg else "组合增强"
    return _STRATEGY_LABELS.get(family, "")


def _position_contract_label(row: Mapping[str, Any], *, market: str) -> str:
    if not any(row.get(key) not in (None, "") for key in ("expiration", "strike", "option_type")):
        return ""
    return _human_contract(
        expiration=row.get("expiration"),
        strike=row.get("strike"),
        option_type=row.get("option_type"),
        market=market,
    )


def _position_status_label(row: Mapping[str, Any]) -> str:
    roll = daily_brief_position_roll(row)
    if roll is not None:
        label = "CC 向上移仓" if roll[0] == "roll_up" else "CSP 向下移仓"
        return label + (" · 同时建议平仓" if _position_close_is_eligible(row) else "")
    recommendation = _lower(row.get("recommendation_state"))
    if recommendation == "not_evaluable":
        return _CLOSE_RECOMMENDATION_LABELS["not_evaluable"]
    evaluation = _lower(row.get("evaluation_status"))
    quote = _lower(row.get("quote_status"))
    statuses = {evaluation, quote}
    if "coverage_missing" in statuses:
        return "暂无法评估（行情覆盖不足）"
    if statuses & {"quote_unusable", "unavailable"}:
        return "暂无法评估（价格不可用）"
    if statuses & {"not_evaluable", "error", "blocked"}:
        return "暂无法评估（报价质量不足）"

    known_evaluation = {"", "evaluable", "evaluated", "ready", "priced"}
    known_quote = {"", "available", "fresh", "priced", "ready"}
    if evaluation not in known_evaluation or quote not in known_quote:
        return "暂无法评估（报价质量不足）"

    if recommendation in _CLOSE_RECOMMENDATION_LABELS:
        return _CLOSE_RECOMMENDATION_LABELS[recommendation]
    return "暂无法评估（报价质量不足）"


_POSITION_ACTIONABLE_LABELS = frozenset({"建议平仓"})


def _position_close_is_eligible(row: Mapping[str, Any]) -> bool:
    close_row = {key: value for key, value in row.items() if key != "roll_advice"}
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    return (row.get("notification_eligible") is not False
            and has_complete_close_metrics({**row, **metrics})
            and _position_status_label(close_row) in _POSITION_ACTIONABLE_LABELS)


def _position_has_advice(row: Mapping[str, Any]) -> bool:
    return daily_brief_position_roll(row) is not None or _position_close_is_eligible(row)


def _is_position_fact_review(row: Mapping[str, Any]) -> bool:
    return _has_position_reminder(row) and not _position_has_advice(row)


def _partition_position_views(
    rows: list[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    fact_reviews = [
        row
        for row in rows
        if _lower(row.get("display_kind")) == "fact_review"
    ]
    advice = [
        row
        for row in rows
        if _lower(row.get("display_kind")) != "fact_review"
    ]
    return advice, fact_reviews


def _position_summary(
    view: Mapping[str, Any],
    *,
    visible_actionable_count: int,
) -> str:
    if view.get("position_source_unavailable"):
        return _CLOSE_RECOMMENDATION_LABELS["not_evaluable"]
    position_total = _whole_number(view.get("position_total")) or 0
    actionable_total = (
        _whole_number(view.get("position_actionable_total")) or 0
    )
    review_total = _whole_number(view.get("position_review_total")) or 0
    summary = f"汇总｜共 {position_total} 条"
    if review_total:
        trade_total = max(0, actionable_total - review_total)
        if trade_total:
            summary += f"，需交易处理 {trade_total} 条"
        else:
            summary += "，当前没有需要交易处理的持仓"
        summary += f"，另有持仓提醒 {review_total} 条（非交易建议）"
    elif actionable_total:
        summary += f"，需处理 {actionable_total} 条"
    else:
        summary += " · 暂无操作建议"
    if visible_actionable_count < actionable_total:
        summary += f"，本消息展示 {visible_actionable_count} 条"
    holds = _whole_number(view.get("position_hold_total")) or 0
    unavailable = _whole_number(view.get("position_not_evaluable_total")) or 0
    if holds:
        summary += f"，普通持有 {holds} 条"
    if unavailable:
        summary += f"，缺口摘要：{unavailable} 条暂无法评估"
    return summary + "。"


def _is_ordinary_csp_member(row: Mapping[str, Any]) -> bool:
    advice = row.get("roll_advice") or {}
    target = (advice.get("candidates") or [{}])[0]
    position = advice.get("position") or {}
    def field(key):
        return row.get(key) or position.get(key)
    if (target.get("full_cycle") or {}).get("reason_code") == "strategy_attribution_conflict":
        return (_lower(row.get("option_type")) == "put"
                and _lower(field("position_side") or field("side") or "short") == "short")
    return (_lower(row.get("option_type")) == "put"
            and _lower(field("position_side") or field("side") or "short") == "short"
            and _lower(row.get("strategy_family")) in {"", "sell_put"}
            and _lower(field("strategy")) in {"", "unassigned", "sell_put", "csp"}
            and not any(field(k) for k in ("leg_role", "strategy_group_id", "source_wheel_branch_id"))
            and (target.get("full_cycle") or {}).get("status") != "not_applicable")


def _position_roll_header(item: Mapping[str, Any]) -> str:
    return (str(item.get("roll_header") or "")
            + (" · 同时建议平仓" if item.get("has_close_alternative") else ""))


def _position_roll_details(
    row: Mapping[str, Any], *, market: str, selected: tuple[str, Mapping[str, Any]],
    contracts: int = 0, multiple_lots: bool = False,
) -> list[str]:
    _, target = selected
    result = row["roll_advice"]
    position = result["position"]
    evidence = target.get("evidence") or {}
    currency = str(position.get("currency") or ("HKD" if market == "HK" else "USD"))
    prefix = "HK$" if currency == "HKD" else "$" if currency == "USD" else currency + " "
    def contract(expiration, strike):
        expiry = str(expiration or "")[-5:]
        value = _number(strike)
        return f"{expiry} {prefix}{_decimal_text(Decimal(str(value)))} {str(row.get('option_type') or '').title()}" if value is not None else "暂不可用"
    def quote(key):
        value = _number(evidence.get(key))
        return _decimal_text(Decimal(str(value))) if value is not None else "暂不可用"
    details = [f"买回 {contract(position.get('expiration') or row.get('expiration'), position.get('strike', row.get('strike')))}｜ask {quote('old_ask')}",
               f"卖出 {contract(target.get('expiration'), target.get('strike'))}｜bid {quote('new_bid')}"]
    contracts = contracts or _whole_number(target.get("contracts", position.get("contracts_open"))) or 0
    values = target.get("per_contract") or (target if _whole_number(target.get("contracts", position.get("contracts_open"))) == 1 else {})
    credit = _number(values.get("net_credit"))
    annualized = _number(values.get("incremental_annualized_return"))
    def rounded(value):
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    def money(value):
        amount = abs(rounded(value))
        return _decimal_text(amount) if amount == amount.to_integral() else f"{amount:.2f}"
    def rate_text(value, places):
        pct = (Decimal(str(value)) * 100).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if pct == 0:
            pct = abs(pct)
        return f"{pct:.{places}f}%"
    label = f"{contracts}张 · " + ("单张试算 · " if contracts > 1 else "")
    label += f"本次{'净收' if rounded(credit) >= 0 else '净支'} {prefix}{money(credit)}/张" if credit is not None else "本次净收 暂不可用"
    if annualized is not None:
        label += f" · 增量年化 {rate_text(annualized, 1)}"
    details.append(label)
    if _is_ordinary_csp_member(row):
        full = target.get("full_cycle") or {}
        cash, rate = _number(full.get("net_cash_per_contract")), _number(full.get("annualized_return"))
        unit = "（整单均摊）" if contracts > 1 else ""
        if not multiple_lots and full.get("status") == "available" and cash is not None and rate is not None:
            details.append(f"全程预计{'净收' if rounded(cash) >= 0 else '净支'} {prefix}{money(cash)}/张{unit} · 年化 {rate_text(rate, 2)}")
        else:
            details.append(f"全程预计净收{unit} 暂不可用")
    if result.get("status") == "partial":
        details.append("搜索覆盖不完整，展示当前已评估目标首选")
    return details


def _position_close_details(row: Mapping[str, Any], *, market: str, status: str) -> list[str]:
    roll = daily_brief_position_roll(row)
    if roll is not None:
        details = _position_roll_details(row, market=market, selected=roll)
        if _lower(row.get("recommendation_state")) == "close":
            close_row = {key: value for key, value in row.items() if key != "roll_advice"}
            details.extend(_position_close_details(close_row, market=market, status="建议平仓"))
        return details
    if (
        status.startswith("暂无法评估")
        or _lower(row.get("recommendation_state")) != "close"
    ):
        return []
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    if row.get("policy_version") == V4_CLOSE_POLICY_VERSION:
        return v4_close_lines(row)[1:] if _position_close_is_eligible(row) else []
    parts: list[str] = []
    close_ask = _number(metrics.get("ask"))
    if close_ask is not None:
        parts.append(f"买回参考价 {_money(close_ask, market=market)}（ask）")
    realized = _number(metrics.get("estimated_pnl_if_close_net"))
    if realized is not None:
        label = "预计锁定收益" if realized >= 0 else "预计平仓损益"
        parts.append(f"{label} {_money(realized, market=market)}")
    capture = _number(metrics.get("net_capture_ratio"))
    if capture is not None:
        parts.append(f"净兑现比例 {_percent(capture)}")
    annualized = _number(metrics.get("remaining_max_annualized_return"))
    if annualized is not None:
        parts.append(f"剩余最高年化 {_percent(annualized)}")
    capital_basis = _number(metrics.get("capital_basis"))
    if capital_basis is not None:
        basis_label = "Put 担保资金代理" if _lower(row.get("option_type")) == "put" else "Call 标的市值代理"
        parts.append(f"{basis_label} {_money(capital_basis, market=market)}")
    return [" · ".join(parts)] if parts else []


def _position_card_fields(row: Mapping[str, Any], *, market: str, status: str) -> dict[str, str]:
    if (
        status.startswith("暂无法评估")
        or _lower(row.get("recommendation_state")) != "close"
    ):
        return {
            "close_ask": "—",
            "realized_if_close": "—",
            "net_capture": "—",
            "remaining_annualized": "—",
            "capital_basis": "—",
        }
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    close_ask = _number(metrics.get("ask"))
    realized = _number(metrics.get("estimated_pnl_if_close_net"))
    capture = _number(metrics.get("net_capture_ratio"))
    annualized = _number(metrics.get("remaining_max_annualized_return"))
    capital_basis = _number(metrics.get("capital_basis"))
    realized_text = "—"
    if realized is not None:
        realized_text = _money(realized, market=market)
        if realized > 0:
            realized_text = "+" + realized_text
    return {
        "close_ask": _money(close_ask, market=market) if close_ask is not None else "—",
        "realized_if_close": realized_text,
        "net_capture": _percent(capture) if capture is not None else "—",
        "remaining_annualized": _percent(annualized) if annualized is not None else "—",
        "capital_basis": (
            f"{'Put 担保资金代理' if _lower(row.get('option_type')) == 'put' else 'Call 标的市值代理'} "
            f"{_money(capital_basis, market=market)}"
            if capital_basis is not None else "—"
        ),
    }


def _strategy_failure_items(brief: Mapping[str, Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in brief.get("data_gaps") or []:
        if not isinstance(item, Mapping):
            continue
        if _lower(item.get("reason")) != "strategy_step_failed":
            continue
        family = _lower(item.get("strategy_family"))
        if family not in _STRATEGY_LABELS:
            continue
        symbol = _upper(item.get("symbol"))
        identity = (family, symbol)
        if identity in seen:
            continue
        seen.add(identity)
        items.append({"family": family, "symbol": symbol})
    return items


def _symbol_scope(symbols: Iterable[str]) -> str:
    names = list(dict.fromkeys(symbols))
    shown = "、".join(names[:3])
    return f"{shown} 等 {len(names)} 个标的" if len(names) > 3 else shown


def _group_symbol_notices(items: Iterable[tuple[str, str]]) -> list[str]:
    grouped: dict[str, list[str]] = {}
    for symbol, message in items:
        grouped.setdefault(message, []).append(symbol)
    return [f"{_symbol_scope(symbols)} {message}" for message, symbols in grouped.items()]


def _strategy_failure_reminders(items: list[dict[str, str]]) -> list[str]:
    return _group_symbol_notices([
        (item["symbol"] or "相关标的",
         f"{_STRATEGY_LABELS.get(item['family'], '候选')} 扫描失败，本轮无结果")
        for item in items
    ])


def _settlement_pending_reminders(brief: Mapping[str, Any]) -> list[str]:
    symbols = {
        _upper(item.get("symbol")) or "相关标的"
        for item in brief.get("data_gaps") or []
        if isinstance(item, Mapping) and "option_close_settlement_pending" in {
            _lower(item.get("reason")), _lower(item.get("reason_code")),
        }
    }
    funds = brief.get("funds") or {}
    unavailable = funds.get("cash_secured_unavailable_by_symbol") or {}
    symbols.update(symbol for symbol, reason in unavailable.items()
                   if reason == "option_close_settlement_pending")
    by_ccy = funds.get("cash_secured_unavailable_by_ccy") or {}
    notices = []
    for symbol in sorted(symbols):
        currencies = sorted(ccy for ccy, names in by_ccy.items()
                            if isinstance(names, list) and symbol in names)
        scope = f"（{'/'.join(currencies)}）" if currencies else ""
        notices.append((symbol, f"期权平仓待结算确认{scope}，相关开仓容量暂不可用"))
    return _group_symbol_notices(notices)


def _fixed_report_error_reminders(
    brief: Mapping[str, Any],
    *,
    strategy_failure_items: list[dict[str, str]],
) -> list[str]:
    """Keep the fixed-report reminder surface for confirmed operational errors."""

    reminders = _strategy_failure_reminders(strategy_failure_items)
    partial_notices: list[tuple[str, str]] = []
    fetch_symbols: list[str] = []
    prefetch_error_count = 0
    snapshot_failures: dict[str, list[str]] = {}
    prefetch_success_reasons = {
        "",
        "ok",
        "ready",
        "success",
        "available",
        "completed",
        "cached",
        "fetched",
    }
    snapshot_error_labels = {
        "opening_candidate_snapshot_unavailable": "候选快照不可用",
        "opening_candidate_snapshot_market_mismatch": "候选快照校验失败",
    }
    for item in brief.get("data_gaps") or []:
        if not isinstance(item, Mapping):
            continue
        reason = _lower(item.get("reason"))
        source = _lower(item.get("source"))
        scope = _lower(item.get("scope"))
        if source == "required_data_prefetch_summary":
            if reason in prefetch_success_reasons:
                continue
            symbol = _upper(item.get("symbol")) or "相关标的"
            if symbol not in fetch_symbols:
                fetch_symbols.append(symbol)
            continue
        if scope == "prefetch" and reason == "required_data_prefetch_errors":
            prefetch_error_count = max(
                prefetch_error_count,
                int(_number(item.get("count")) or 0),
            )
            continue
        if reason == "opening_candidate_strategy_partial_data":
            notice = _partial_data_notice(item)
            if notice and (_lower(item.get("reason_code")) in _PARTIAL_DATA_REASON_TEXT
                           or _lower(item.get("reason_code")) == "required_data_partial_coverage"):
                partial_notices.append(notice)
            continue
        if reason not in snapshot_error_labels:
            continue
        family = _STRATEGY_LABELS.get(
            _lower(item.get("strategy_family")),
            "开仓策略",
        )
        snapshot_failures.setdefault(snapshot_error_labels[reason], [])
        if family not in snapshot_failures[snapshot_error_labels[reason]]:
            snapshot_failures[snapshot_error_labels[reason]].append(family)

    reminders.extend(_group_symbol_notices(partial_notices))
    if fetch_symbols:
        reminders.append(
            f"{_symbol_scope(fetch_symbols)}：行情获取失败，本轮候选结果不完整"
        )
    elif prefetch_error_count > 0:
        reminders.append(
            f"行情获取出现 {prefetch_error_count} 项失败，本轮候选结果不完整"
        )
    for label, families in snapshot_failures.items():
        reminders.append(
            f"{'、'.join(families)}：{label}，本轮无可靠结果"
        )
    return list(dict.fromkeys(reminders))


def _candidate_empty_summary_for_failures(
    items: list[dict[str, str]],
    *,
    partial_data: bool = False,
    evidence_holds: bool = False,
) -> str:
    return "本轮扫描未全部完成，候选结果不完整。"


def _required_data_ranges_text(ranges: Any, inclusive: Any = None) -> str:
    values = []
    for index, bounds in enumerate(ranges or []):
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            continue
        flags = inclusive[index] if inclusive is not None and index < len(inclusive) else (True, True)
        lower, upper = bounds
        left = "[" if flags[0] and lower is not None else "("
        right = "]" if flags[1] and upper is not None else ")"
        lower_text = f"{lower:g}" if _number(lower) is not None else "−∞"
        upper_text = f"{upper:g}" if _number(upper) is not None else "+∞"
        values.append(f"{left}{lower_text}, {upper_text}{right}")
    text = "、".join(values[:3])
    if len(values) > 3:
        text += f"（另 {len(values) - 3} 段）"
    return text


def _required_data_range_details(coverage: Mapping[str, Any], *, expirations: set[str] | None = None) -> list[str]:
    details = []
    for item in coverage.get("per_expiration") or []:
        expiration = str(item.get("expiration") or "")
        if expirations and expiration not in expirations:
            continue
        scopes = item.get("strike_coverage") or []
        if not scopes:
            continue
        status = {"covered": "完整", "incomplete": "不完整", "missing": "缺失"}.get(item.get("status"), "待核实")
        parts = [f"{expiration} 覆盖{status}"]
        for scope in scopes[:3]:
            side = _OPTION_LABELS.get(scope.get("option_type"), "期权")
            observed = _required_data_ranges_text(scope.get("covered_ranges"))
            missing = _required_data_ranges_text(scope.get("missing_ranges"), scope.get("missing_range_inclusive"))
            if observed:
                parts.append(f"{side} 已观测 {observed}")
            if missing:
                parts.append(f"缺口 {missing}")
        if len(scopes) > 3:
            parts.append(f"另 {len(scopes) - 3} 个请求窗口未展开")
        details.append(" · ".join(parts))
    return details


def _candidate_required_data_details(candidate: Mapping[str, Any]) -> list[str]:
    metrics = candidate.get("metrics") if isinstance(candidate.get("metrics"), Mapping) else {}
    coverage = candidate.get("required_data_coverage") or metrics.get("required_data_coverage")
    if not isinstance(coverage, Mapping):
        return []
    expirations = {str(candidate[key]) for key in ("expiration", "put_expiration", "call_expiration") if candidate.get(key)}
    details = _required_data_range_details(coverage, expirations=expirations)
    ranking_complete = candidate.get("ranking_complete", metrics.get("ranking_complete", coverage.get("ranking_complete")))
    if ranking_complete is False:
        details.append("仅对已观测合约排序，未观测行权价可能改变排序")
    return details


def _partial_data_notice(item: Mapping[str, Any]) -> tuple[str, str] | None:
    reason = _lower(item.get("reason_code"))
    if reason == "option_close_settlement_pending":
        return None
    detail = {
        "required_data_partial_coverage": "期权数据不完整，仅对已观测合约排序",
        "term_matched_rv_unavailable": "历史波动率数据不足",
    }.get(reason) or _PARTIAL_DATA_REASON_TEXT.get(reason) or "本轮部分数据不可用"
    family = _STRATEGY_LABELS.get(_lower(item.get("strategy_family")), "策略")
    return (_upper(item.get("symbol")) or "相关标的", f"{family}：{detail}，候选结果不完整")


def _strategy_data_gap_reminders(brief: Mapping[str, Any]) -> list[str]:
    notices = []
    for item in brief.get("data_gaps") or []:
        if not isinstance(item, Mapping):
            continue
        if (_lower(item.get("scope")) not in {"strategy", "contract"}
                or _lower(item.get("severity")) != "warning"
                or item.get("actionable") is not False):
            continue
        # Valid empty results are covered by the strategy summary. Internal
        # reconciliation and non-impacting calendar gaps are diagnostic only.
        if _lower(item.get("reason")) == "opening_candidate_strategy_partial_data":
            notice = _partial_data_notice(item)
            if notice:
                notices.append(notice)
    return _group_symbol_notices(notices)


def _capacity_views(
    brief: Mapping[str, Any],
    *,
    selected_rows: Mapping[str, list[Mapping[str, Any]]],
) -> tuple[list[str], list[str]]:
    candidates = brief.get("candidates")
    source = candidates if isinstance(candidates, Mapping) else {}
    market = _upper(brief.get("market"))
    out: list[str] = []
    all_sell_put_rows = [item for item in source.get("sell_put") or [] if isinstance(item, Mapping)]
    sell_put_rows = list(selected_rows.get("sell_put") or [])
    for row in sell_put_rows:
        contracts = _capacity_contracts(row)
        if contracts is None:
            continue
        symbol = _upper(row.get("symbol")) or "未知标的"
        contract = _human_contract(
            expiration=row.get("expiration"),
            strike=row.get("strike"),
            option_type="put",
            market=market,
        )
        out.append(f"{symbol} {contract}：按当前现金最多 {contracts} 手")
    reminders = []
    if len(_select_symbol_representatives(all_sell_put_rows)) > 1 and out:
        reminders.append(_SHARED_SELL_PUT_CAPACITY_REMINDER)

    covered_call_rows = list(selected_rows.get("covered_call") or [])
    for row in covered_call_rows:
        contracts = _capacity_contracts(row)
        if contracts is None:
            continue
        symbol = _upper(row.get("symbol")) or "未知标的"
        contract = _human_contract(
            expiration=row.get("expiration"),
            strike=row.get("strike"),
            option_type="call",
            market=market,
        )
        out.append(f"{symbol} {contract}：按当前持股最多 {contracts} 手")
    return out, reminders


def _fund_views(brief: Mapping[str, Any]) -> list[str]:
    funds = brief.get("funds") if isinstance(brief.get("funds"), Mapping) else {}
    cash = _currency_amounts(funds.get("cash_total_by_currency"))
    opening = _currency_amounts(funds.get("option_opening_available_by_currency"))
    cash_total_cny = _number(funds.get("cash_total_cny"))
    opening_cny = _number(funds.get("option_opening_available_cny"))
    out: list[str] = []
    reliability = "（来源未核实）" if funds.get("cash_total_reliable") is False else ""
    for label, total, amounts in (
        ("现金总额", cash_total_cny, cash),
        ("可用于期权开仓", opening_cny, opening),
    ):
        if total is not None:
            out.append(f"{label}（折CNY）：{_currency_money('CNY', total)}")
            continue
        out.append(f"{label}（折CNY）：{'—' if funds.get('withdrawal_reserve') is not None else '暂不可用'}")
        out.extend(
            f"{label}：{_currency_money(currency, amount)}{reliability if label == '现金总额' else ''}"
            for currency, amount in amounts.items()
            if currency in {"CNY", "HKD", "USD"}
        )
    withdrawal = funds.get("withdrawal_reserve")
    if isinstance(withdrawal, Mapping):
        if withdrawal.get("status") != "available":
            label = "出金记录不可用" if withdrawal.get("reason") == "withdrawal_pm_unavailable" else "担保现金不可用"
            out.append(f"{label}｜暂停自动开仓")
        else:
            for currency, amount in _currency_amounts(withdrawal.get("reserved_by_currency")).items():
                if amount <= 0:
                    continue
                if not withdrawal.get("flow_complete", True):
                    out.append(f"出金核对失败｜{_currency_money(currency, amount)} 继续预扣")
                elif "manual" in withdrawal.get("statuses_by_currency", {}).get(currency, []):
                    out.append(f"出金待核对｜{_currency_money(currency, amount)} 继续预扣")
                elif "matched" in withdrawal.get("statuses_by_currency", {}).get(currency, []):
                    out.append(f"出金已扣款｜{_currency_money(currency, amount)} 暂保留预扣")
                else:
                    out.append(f"出金待确认｜{_currency_money(currency, amount)} 已预扣")
    asgn_reserve = funds.get("assignment_cash_reserve")
    if isinstance(asgn_reserve, Mapping):
        if asgn_reserve.get("status") != "available":
            out.append("指派扣款预留不可用｜暂无法核验可用开仓额")
        else:
            for currency, amount in _currency_amounts(asgn_reserve.get("reserved_by_currency")).items():
                if amount <= 0:
                    continue
                out.append(f"指派扣款待核销｜{_currency_money(currency, amount)} 已预留（未核销前保守扣减）")
            if asgn_reserve.get("fee_unknown_event_ids"):
                out.append("提示｜部分已指派记录实际费用未知，暂仅按本金预留。")
            if asgn_reserve.get("temporary_double_suppression_notice"):
                out.append(str(asgn_reserve["temporary_double_suppression_notice"]))
    transit = funds.get("assignment_pending")
    if isinstance(transit, Mapping) and transit.get("status") != "none":
        if transit.get("status") == "verified_mmf":
            out.append("货基在途已按现有核实凭证补计，未重复叠加指派推断金额。")
        else:
            items = transit.get("items") if isinstance(transit.get("items"), list) else [transit]
            for item in items:
                amount = _number(item.get("pending_amount"))
                money = _currency_money(str(item.get("currency") or ""), amount) if amount is not None else "金额未知"
                if item.get("status") == "matched":
                    if item.get("reason") == "close_pending_reconciled":
                        out.append(f"平仓匹配在途：{money} 已补入开仓资金（已核对资产分项及成交费用）")
                    else:
                        out.append(f"指派匹配在途：{money} 已补入开仓资金（按匹配规则推断）")
                elif item.get("status") != "none":
                    out.append(f"提醒：在途资金 {money} 未纳入开仓额度；指派、欠款或取数证据未匹配。")
    pending = funds.get("cash_secured_pending_by_symbol_by_ccy")
    if isinstance(pending, Mapping):
        pending_by_currency: dict[str, list[tuple[str, float]]] = {}
        for symbol, amounts in sorted(pending.items()):
            for currency, amount in _currency_amounts(amounts).items():
                pending_by_currency.setdefault(currency, []).append((symbol, amount))
        for currency, items in pending_by_currency.items():
            symbols = [symbol for symbol, _ in items]
            total = sum(amount for _, amount in items)
            out.append(
                f"{_symbol_scope(symbols)} 归属未定，已保守扣留担保："
                f"{_currency_money(currency, total)}（未计入可用资金）"
            )
    occupancy_scope = _lower(funds.get("cash_occupancy_scope_status"))
    occupancy_by_ccy = funds.get("cash_occupancy_by_currency")
    pending_reservations = funds.get("pending_reservations")
    has_pending_res = isinstance(pending_reservations, list) and bool(pending_reservations)
    if isinstance(occupancy_by_ccy, Mapping) and (has_pending_res or occupancy_scope == "partial"):
        for ccy, entry in sorted(occupancy_by_ccy.items()):
            if not isinstance(entry, Mapping) or _lower(entry.get("status")) != "available":
                continue
            confirmed_v = _number(entry.get("confirmed"))
            pending_v = _number(entry.get("pending_reserved_cap"))
            conservative_v = _number(entry.get("conservative_available"))
            if confirmed_v is None or pending_v is None or conservative_v is None:
                continue
            if occupancy_scope == "partial" or pending_v > 0:
                out.append(
                    f"{_upper(ccy)} 资金占用｜已确定 {_currency_money(_upper(ccy), confirmed_v)}"
                    f" · 待交收上限 {_currency_money(_upper(ccy), pending_v)}"
                    f" · 保守可用 {_currency_money(_upper(ccy), conservative_v)}"
                )
    if has_pending_res:
        out.extend(_pending_reservation_views(pending_reservations))
    fund_notices = []
    unavailable = funds.get("cash_secured_unavailable_by_symbol")
    if opening_cny is None and isinstance(unavailable, Mapping):
        for symbol, reason in sorted(unavailable.items()):
            reason_code = _lower(reason)
            if reason_code == "option_close_settlement_pending":
                continue
            detail = {
                "option_close_settlement_pending": "期权平仓待结算确认",
                "short_put_cash_secured_basis_missing": "期权担保计算依据缺失",
                "short_put_cash_secured_currency_missing": "期权担保币种缺失",
            }.get(reason_code, "期权担保依据待核实")
            if reason_code.startswith("short_put_cash_secured_currency_unsupported:"):
                detail = "期权担保币种暂不支持"
            unavailable_by_ccy = funds.get("cash_secured_unavailable_by_ccy")
            currencies = sorted(
                currency for currency, symbols in unavailable_by_ccy.items()
                if currency in {"CNY", "HKD", "USD"} and isinstance(symbols, list) and symbol in symbols
            ) if isinstance(unavailable_by_ccy, Mapping) else []
            scope = f"（{'/'.join(currencies)}）" if currencies else ""
            fund_notices.append((symbol, f"可开仓资金待核实{scope}：{detail}"))
    out.extend(_group_symbol_notices(fund_notices))
    return out


_BRIEF_PENDING_REASON_LABELS = {
    "close_reason_pending": "平仓待结算确认",
    "awaiting_settlement_evidence": "平仓待结算确认",
    "option_close_settlement_pending": "平仓待结算确认",
    "settlement_evidence_deadline_elapsed": "已过复核门槛，待确认",
    "lifecycle_timing_policy_unavailable": "已过复核门槛，待确认",
    "terminal_evidence_partial": "部分交割证据待补齐",
}
_BRIEF_TZ_LABELS = {
    "America/New_York": "美东",
    "Asia/Hong_Kong": "香港",
    "Asia/Shanghai": "北京",
}


def _brief_format_next_check_label(item: Mapping[str, Any]) -> str:
    local_raw = item.get("next_check_at_local")
    if isinstance(local_raw, str) and local_raw.strip():
        try:
            dt_local = datetime.fromisoformat(local_raw.strip())
            tz_label = _BRIEF_TZ_LABELS.get(str(item.get("origin_market_timezone") or "").strip(), "")
            return f"{tz_label} {dt_local.strftime('%m-%d %H:%M')}".strip()
        except ValueError:
            pass
    return ""


def _pending_reservation_views(items: list[Any]) -> list[str]:
    groups: dict[tuple[str, str, str, bool, str], tuple[list[str], float]] = {}
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        ccy = _upper(raw.get("currency"))
        cap = _number(raw.get("reserved_cap"))
        if not ccy or cap is None or cap <= 0:
            continue
        sym = _upper(raw.get("symbol")) or "相关标的"
        origin = _upper(raw.get("origin_market")) or "UNKNOWN"
        elapsed = bool(raw.get("deadline_elapsed", False))
        check_label = "" if elapsed else _brief_format_next_check_label(raw)
        reason_cn = _BRIEF_PENDING_REASON_LABELS.get(
            _lower(raw.get("reason")),
            "交割归属待核实",
        )
        key = (origin, ccy, check_label, elapsed, reason_cn)
        if key not in groups:
            groups[key] = ([], 0.0)
        syms, total = groups[key]
        if sym not in syms:
            syms.append(sym)
        groups[key] = (syms, total + cap)

    rendered: list[str] = []
    sorted_keys = sorted(groups)
    for key in sorted_keys[:3]:
        origin, ccy, check_label, elapsed, reason_cn = key
        syms, total = groups[key]
        scope = _symbol_scope(syms)
        market_label = _MARKET_LABELS.get(origin, "原市场")
        amount = _currency_money(ccy, total)
        if elapsed:
            rendered.append(
                f"{scope}（{market_label}/{ccy}）待交收上限 {amount}｜已过复核门槛，仍保守保留至确认"
            )
        elif check_label:
            rendered.append(
                f"{scope}（{market_label}/{ccy}）待交收上限 {amount}｜{reason_cn} · 下次核查 {check_label}"
            )
        else:
            rendered.append(
                f"{scope}（{market_label}/{ccy}）待交收上限 {amount}｜{reason_cn} · 待原市场交收确认"
            )
    if len(sorted_keys) > 3:
        rendered.append(f"另有 {len(sorted_keys) - 3} 组待交收预留，请查资金明细")
    return rendered


def _currency_amounts(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, float] = {}
    for raw_currency, raw_amount in value.items():
        currency = _upper(raw_currency)
        amount = _number(raw_amount)
        if currency and amount is not None:
            out[currency] = amount
    return {currency: out[currency] for currency in sorted(out)}


def _currency_money(currency: str, value: float) -> str:
    prefixes = {"USD": "$", "HKD": "HK$", "CNY": "¥", "RMB": "¥"}
    sign = "-" if value < 0 else ""
    prefix = prefixes.get(currency, f"{currency} ")
    return f"{sign}{prefix}{abs(value):,.2f}"


def _capacity_contracts(candidate: Mapping[str, Any]) -> int | None:
    capacity = candidate.get("capacity")
    if not isinstance(capacity, Mapping):
        return None
    value = _number(capacity.get("contracts_available"))
    return max(0, int(value)) if value is not None else None


def _candidate_change_group(change_type: str, *, candidate_action: bool) -> str | None:
    """Return the group name a change counts into, or None if it renders alone."""

    group = _CANDIDATE_GROUP_BY_CHANGE_TYPE.get(change_type)
    if group is not None:
        return group
    if not candidate_action:
        return None
    return _CANDIDATE_GROUP_BY_ACTION_CHANGE_TYPE.get(change_type)


def _change_summaries(diff: Mapping[str, Any], *, market: str) -> list[str]:
    changes = [item for item in diff.get("changes") or [] if isinstance(item, Mapping)]
    recovered = any(_lower(item.get("change_type")) == "recovered" for item in changes)

    summaries: list[str] = []
    event_summaries: list[str] = []
    date_changed_actions = {
        str((item.get("action") or {}).get("action_id"))
        for item in changes
        if _lower(item.get("change_type")) == "candidate_event_date_changed"
        and isinstance(item.get("action"), Mapping)
        and (item.get("action") or {}).get("action_id")
    }
    grouped: dict[tuple[str, str], int] = {}
    invalidated_candidate_labels: list[str] = []
    position_symbols: list[str] = []
    capacity_changes: list[str] = []
    generic_state_change = False
    for change in changes:
        change_type = _lower(change.get("change_type"))
        action = change.get("action") if isinstance(change.get("action"), Mapping) else {}
        family = _lower(action.get("strategy_family"))
        action_type = _lower(action.get("action_type"))
        candidate_action = action_type == "open_candidate"
        group = _candidate_change_group(change_type, candidate_action=candidate_action)
        if change_type == "candidate_event_date_changed":
            summary = _event_change_summary(change, market=market)
            if summary:
                event_summaries.append(summary)
        elif change_type == "candidate_event_entered_expiry_window":
            if str(action.get("action_id") or "") not in date_changed_actions:
                summary = _event_change_summary(change, market=market)
                if summary:
                    event_summaries.append(summary)
        elif change_type.startswith("candidate_event_"):
            summary = _event_change_summary(change, market=market)
            if summary:
                event_summaries.append(summary)
        elif group is not None:
            grouped[(group, family)] = grouped.get((group, family), 0) + 1
        elif change_type == "candidate_invalidated":
            label = _change_contract_label(action, market=market)
            if label:
                if label not in invalidated_candidate_labels:
                    invalidated_candidate_labels.append(label)
            else:
                grouped[(change_type, family)] = grouped.get((change_type, family), 0) + 1
        elif change_type == "candidate_evidence_unavailable":
            label = _change_contract_label(action, market=market)
            summaries.append(
                f"较上一轮：{label or '候选'} 行情证据不可用，待恢复"
            )
        elif change_type == "candidate_evidence_recovered":
            label = _change_contract_label(action, market=market)
            summaries.append(
                f"较上一轮：{label or '候选'} 行情证据已恢复"
            )
        elif change_type == "candidate_capacity_changed":
            label = _change_contract_label(action, market=market)
            before = _whole_number(change.get("before"))
            after = _whole_number(change.get("after"))
            if label and before is not None and after is not None:
                capacity_changes.append(f"较上一轮：{label} 条件容量 {before} → {after} 手")
        elif action_type == "close_position":
            symbol = _upper(action.get("symbol"))
            if symbol and symbol not in position_symbols:
                position_symbols.append(symbol)
        elif change_type in {"actionability_changed", "blocked"}:
            generic_state_change = True

    if recovered:
        recovered_summaries = ["数据已恢复，以下为当前结果", *event_summaries]
        if len(recovered_summaries) <= 2:
            return recovered_summaries
        return [*recovered_summaries[:2], f"另有 {len(recovered_summaries) - 2} 项变化"]

    summaries.extend(event_summaries)
    for (change_type, family), count in grouped.items():
        strategy = _STRATEGY_LABELS.get(family, "期权")
        if change_type == "candidate_added":
            summaries.append(f"较上一轮：新增 {count} 个 {strategy} 候选")
        elif change_type == "candidate_invalidated":
            summaries.append(f"较上一轮：{count} 个 {strategy} 候选已失效")
        else:
            summaries.append(f"较上一轮：{count} 个 {strategy} 候选优先级已变化")
    if invalidated_candidate_labels:
        shown = "、".join(invalidated_candidate_labels[:2])
        extra = len(invalidated_candidate_labels) - 2
        suffix = f" 等 {len(invalidated_candidate_labels)} 个候选已失效" if extra > 0 else " 候选已失效"
        summaries.append(f"较上一轮：{shown}{suffix}")
    if position_symbols:
        shown = "、".join(position_symbols[:2])
        extra = len(position_symbols) - 2
        suffix = f"，另有 {extra} 个标的" if extra > 0 else ""
        summaries.append(f"较上一轮：{shown} 持仓建议已变化{suffix}")
    summaries.extend(capacity_changes)
    if generic_state_change and not summaries:
        summaries.append("较上一轮：决策状态已更新")
    if not summaries and changes:
        summaries.append("较上一轮：决策内容已更新")
    if len(summaries) <= 2:
        return summaries
    return [*summaries[:2], f"另有 {len(summaries) - 2} 项变化"]


def _event_change_summary(change: Mapping[str, Any], *, market: str) -> str:
    change_type = _lower(change.get("change_type"))
    action = change.get("action") if isinstance(change.get("action"), Mapping) else {}
    before = change.get("before_event_risk") if isinstance(change.get("before_event_risk"), Mapping) else {}
    after = change.get("after_event_risk") if isinstance(change.get("after_event_risk"), Mapping) else {}
    label = _candidate_change_label(action, market=market)
    if not label:
        return ""
    before_event = before.get("nearest_event") if isinstance(before.get("nearest_event"), Mapping) else {}
    after_event = after.get("nearest_event") if isinstance(after.get("nearest_event"), Mapping) else {}
    event = before_event if change_type == "candidate_event_removed" else (after_event or before_event)
    event_label = _event_label(event)
    family = _lower(action.get("strategy_family"))
    relation = _event_expiry_relation_text(after, family=family, current=True)

    if change_type == "candidate_event_added":
        return f"较上一轮：{label} 新增 {event_label or '重要事件'}" + (f"，{relation}" if relation else "")
    if change_type == "candidate_event_date_changed":
        event_type = _EVENT_TYPE_LABELS.get(_lower(event.get("event_type")), "重要事件")
        event_date = _event_date_label(event.get("event_date"))
        return f"较上一轮：{label} {event_type}日期调整至 {event_date}" + (f"，{relation}" if relation else "")
    if change_type == "candidate_event_entered_expiry_window":
        return f"较上一轮：{label} 的{event_label or '重要事件'}已进入当前合约关注窗口" + (
            f"，{relation}" if relation else ""
        )
    if change_type == "candidate_event_evidence_degraded":
        return f"较上一轮：{label} 近期事件数据变得不完整，当前无法确认没有重要事件"
    if change_type == "candidate_event_evidence_recovered":
        if _lower(after.get("user_state")) == "confirmed_none":
            return f"较上一轮：{label} 事件证据已恢复，已确认当前期权到期前没有近期重要事件"
        return f"较上一轮：{label} 事件证据已恢复，现预计 {event_label or '有重要事件'}" + (
            f"，{relation}" if relation else ""
        )
    if change_type == "candidate_event_removed":
        return f"较上一轮：{label} 已确认移除原定 {event_label or '重要事件'}"
    return ""


def _change_contract_label(action: Mapping[str, Any], *, market: str) -> str:
    symbol = _upper(action.get("symbol"))
    contract = _human_contract(
        expiration=action.get("expiration"),
        strike=action.get("strike"),
        option_type=action.get("option_type"),
        market=market,
    )
    if not symbol or contract == "合约信息不完整":
        return ""
    return f"{symbol} {contract}"


def _candidate_change_label(action: Mapping[str, Any], *, market: str) -> str:
    return _change_contract_label(action, market=market)


def _event_label(event: Mapping[str, Any]) -> str:
    event_type = _EVENT_TYPE_LABELS.get(_lower(event.get("event_type")))
    event_date = _event_date_label(event.get("event_date"))
    if not event_type or not event_date:
        return ""
    verb = {"财报": "发布财报", "除息": "除息", "拆股": "实施拆股"}[event_type]
    return f"{event_date}{verb}"


def _event_date_label(value: Any, *, compact: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text[:10])
    except ValueError:
        return ""
    return parsed.strftime("%m-%d") if compact else f"{parsed.month} 月 {parsed.day} 日"


def _event_expiry_relation_text(
    risk: Mapping[str, Any],
    *,
    family: str,
    current: bool = False,
) -> str:
    relations = risk.get("expiration_relations") if isinstance(risk.get("expiration_relations"), Mapping) else {}
    prefix = "现在" if current else ""
    relation = relations.get("contract") if isinstance(relations.get("contract"), Mapping) else {}
    option = "Put" if family == "sell_put" else ("Call" if family == "covered_call" else "期权")
    return _one_expiry_relation(relation.get("relation"), label=option, prefix=prefix)


def _one_expiry_relation(value: Any, *, label: str, prefix: str) -> str:
    relation = _lower(value)
    if relation == "before_expiration":
        return f"{prefix}早于当前 {label} 到期日"
    if relation == "on_expiration":
        return f"{prefix}与当前 {label} 同日"
    if relation == "after_expiration":
        return f"{prefix}晚于当前 {label} 到期日"
    return ""


def _phase_label(
    *,
    actionability: str,
    delivery_kind: str,
    diff: Mapping[str, Any],
    context: Mapping[str, Any],
) -> str:
    trigger_kind = _lower(context.get("trigger_kind"))
    if delivery_kind == "query":
        query_time = _parse_datetime(context.get("query_time_utc")) or datetime.now(timezone.utc)
        user_tz = _safe_zoneinfo(str(context.get("user_timezone") or "Asia/Shanghai"))
        return f"当前查询 · 查询时间 {query_time.astimezone(user_tz).strftime('%H:%M')}"
    if delivery_kind == "candidate_alert":
        batch = _scheduled_batch_label(context, market=_upper(context.get("market")))
        return f"新增候选 · {batch} 发现" if batch else "新增候选"
    if delivery_kind == "fixed_report":
        return "固定报告"
    if trigger_kind in {"manual", "force"}:
        return "手动触发"
    if actionability == "blocked":
        return "数据异常"
    change_types = {_lower(item.get("change_type")) for item in diff.get("changes") or [] if isinstance(item, Mapping)}
    if "recovered" in change_types:
        return "数据已恢复"
    if delivery_kind == "delta":
        return "盘中更新"
    if delivery_kind == "full":
        return "今日首次"
    return "当前简报"


def _query_status_lines(brief: Mapping[str, Any], *, context: Mapping[str, Any]) -> list[str]:
    now_utc = _parse_datetime(context.get("query_time_utc")) or datetime.now(timezone.utc)
    market = _upper(brief.get("market"))
    market_tz = _safe_zoneinfo(str(context.get("market_timezone") or _MARKET_TIMEZONES.get(market) or "UTC"))
    trading_date = str(brief.get("market_trading_date") or "").strip()
    today = now_utc.astimezone(market_tz).date().isoformat()
    effective = _lower(brief.get("actionability"))
    if trading_date == today and effective == "live_actionable":
        attempt = context.get("latest_attempt")
        if isinstance(attempt, Mapping) and attempt.get("reason") in {"scan_failed", "state_invalid"}:
            return ["状态：最近成功扫描"]
        return ["状态：今日最新"]
    lines = ["状态：已过期，仅供计划参考"]
    if trading_date != today:
        lines.append("今日扫描暂不可用")
    return lines


def _scheduled_batch_label(
    context: Mapping[str, Any],
    *,
    market: str,
    display_in_user_timezone: bool = False,
) -> str:
    if _lower(context.get("trigger_kind")) in {"manual", "force"}:
        return ""
    value = context.get("scheduled_target_market")
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) == 5 and text[2] == ":" and text.replace(":", "").isdigit():
        hour, minute = text.split(":", 1)
        if 0 <= int(hour) <= 23 and 0 <= int(minute) <= 59:
            return text
        return ""
    parsed = _parse_datetime(text)
    if parsed is None:
        return ""
    timezone_name = (
        context.get("user_timezone")
        if display_in_user_timezone
        else context.get("market_timezone")
    )
    target_tz = _safe_zoneinfo(
        str(timezone_name or _MARKET_TIMEZONES.get(market) or "UTC")
    )
    return parsed.astimezone(target_tz).strftime("%H:%M")


def _data_as_of_label(brief: Mapping[str, Any], *, context: Mapping[str, Any]) -> str:
    parsed = _parse_datetime(brief.get("data_as_of_utc"))
    if parsed is None:
        return "数据截至：数据时间未知"
    market = _upper(brief.get("market"))
    market_tz = _safe_zoneinfo(str(context.get("market_timezone") or _MARKET_TIMEZONES.get(market) or "UTC"))
    user_tz = _safe_zoneinfo(str(context.get("user_timezone") or "Asia/Shanghai"))
    market_local = parsed.astimezone(market_tz)
    user_local = parsed.astimezone(user_tz)
    trading_date = str(brief.get("market_trading_date") or "").strip()
    market_text = _local_time_text(market_local, trading_date=trading_date)
    user_text = _local_time_text(user_local, trading_date=trading_date)
    market_label = _MARKET_TIME_LABELS.get(market, "市场")
    user_label = str(context.get("user_timezone_label") or "北京").strip() or "本地"
    if market_local.utcoffset() == user_local.utcoffset():
        return f"数据截至：{market_label} {market_text}"
    return f"数据截至：{market_label} {market_text} / {user_label} {user_text}"


_EXPIRY_RISKS = {ALERT_SAME_DAY_EXPIRY, ALERT_DEEP_ITM_PARITY, ALERT_PIN_RISK,
                 "near_expiry", "in_the_money"}


def _risk_price_line(spot: Decimal | None, strike: Decimal | None, option: str) -> str:
    if spot is None or spot <= 0:
        return "当前行情不可用，请核验标的最新价与价内外状态。"
    price = _decimal_text(spot)
    if len(price.partition(".")[2]) < 2:
        price = f"{spot:.2f}"
    if strike is None or strike <= 0 or option not in {"PUT", "CALL"}:
        return f"现价 {price}"
    if spot == strike:
        return f"现价 {price} · 平值"
    itm = (spot < strike) if option == "PUT" else (spot > strike)
    distance = (abs(spot - strike) * 100 / strike).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"现价 {price} · {'价内' if itm else '价外'} {distance}%"


def _expiry_risk_lines(items: list[Mapping[str, Any]], *, markdown: bool, distinguish: bool) -> list[str]:
    first = items[0]
    codes = {item["alert_code"] for item in items}
    dte = next((item["dte"] for item in items if item["dte"] is not None), None)
    today = ALERT_SAME_DAY_EXPIRY in codes or dte == 0
    term = "今日到期" if today else (
        f"剩余 {dte} 天" if dte is not None else first["expiry_label"]
    )
    badge = "🔴" if first["severity"] == "red" else "🟡"
    label = first["label"]
    if distinguish:
        label += " · " + first["contract_ref"]
    title = f"{badge} {label} · {term}"
    lines = [f"**{title}**" if markdown else title]
    option = first["option"]
    spots = dict.fromkeys(_decimal(item["spot"]) for item in items if item["spot"] is not None)
    lines.extend(_risk_price_line(spot, _decimal(first["strike"]), option) for spot in spots or [None])
    if today and codes.intersection({ALERT_SAME_DAY_EXPIRY, ALERT_DEEP_ITM_PARITY, "in_the_money"}):
        action = {"PUT": "接货", "CALL": "交割股票"}.get(option, "交割")
        lines.append(f"请确认平仓、展期或{action}安排。")
    elif ALERT_DEEP_ITM_PARITY in codes:
        preparation = {"PUT": "接货资金", "CALL": "交割股票"}.get(option, "交割安排")
        lines.append(f"存在提前指派风险，请确认{preparation}。")
    if ALERT_PIN_RISK in codes:
        lines.append("存在临到期双向指派与盘后跳空风险，建议提前评估平仓或展期。")
    for item in items:
        if item["alert_code"] not in _EXPIRY_RISKS:
            for line in (item["title"], item["message"]):
                line = line.replace("⚠️", "").strip()
                if line and line not in lines:
                    lines.append(line)
    return lines


def _render_position_risk_blocks(
    view: Mapping[str, Any], *, markdown: bool = True, heading_level: int = 2,
) -> list[_Block]:
    # Source views are RED first. Insertion order keeps symbols, contracts and
    # alert kinds in that order while repeated lots share one display unit.
    symbols: dict[str, dict[tuple[Any, ...], list[Mapping[str, Any]]]] = {}
    for item in view.get("position_risk_alerts") or []:
        contracts = symbols.setdefault(item["symbol"], {})
        contracts.setdefault(tuple(item["contract_key"]), []).append(item)
    if not symbols:
        return []

    def emphasis(text: str) -> str:
        return f"**{text}**" if markdown else text

    heading = f"{'#' * heading_level} 持仓风险提醒" if markdown else "【持仓风险提醒】"
    blocks = [_Block(heading, "gap")]
    for symbol, contracts in symbols.items():
        labels = Counter(items[0]["label"] for items in contracts.values())
        lines: list[str] = []
        identities: list[str] = []
        for items in contracts.values():
            if any(item["alert_code"] in _EXPIRY_RISKS for item in items):
                risk_lines = _expiry_risk_lines(
                    items, markdown=markdown, distinguish=labels[items[0]["label"]] > 1,
                )
                blocks.append(_Block("\n".join(risk_lines), "gap", identities=dict.fromkeys(
                    item["identity"] for item in items if item.get("identity")
                )))
                continue
            if not lines:
                badge = "🔴" if items[0]["severity"] == "red" else "🟡"
                lines.append(emphasis(f"{badge} {symbol}"))
            lines.extend(["", emphasis(items[0]["contract"])])
            alerts: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
            for item in items:
                alerts.setdefault((item["alert_code"], item["title"]), []).append(item)
                if item.get("identity"):
                    identities.append(item["identity"])
            for members in alerts.values():
                first_alert = members[0]
                badge = "🔴" if first_alert["severity"] == "red" else "🟡"
                lines.extend(["", emphasis(f"{badge} {first_alert['title']}")])
                # Keep distinct evidence/messages; never pick one lot's facts
                # to stand in for a different explanation on another lot.
                lines.extend(dict.fromkeys(item["message"] for item in members if item["message"]))
        # Confirm all member identities only when this entire symbol block fits.
        if lines:
            blocks.append(_Block("\n".join(lines), "gap", identities=dict.fromkeys(identities)))
    return blocks


def _collect_position_risk_alert_views(brief: Mapping[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    account = brief.get("account")
    market = brief.get("market")
    for index, row in enumerate(brief.get("positions") or []):
        if not isinstance(row, Mapping):
            continue
        alerts = row.get("risk_alerts")
        if not isinstance(alerts, list):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        opt_type = str(row.get("option_type") or "").strip().upper()
        strike = row.get("strike")
        exp = str(row.get("expiration") or "").strip()
        holding = f"{symbol} {opt_type} {strike} ({exp})".strip()
        strike_value = _decimal(strike)
        strike_text = _decimal_text(strike_value) if strike_value is not None else "行权价未知"
        contract = f"{opt_type or '类型未知'} {strike_text}｜{exp + ' 到期' if exp else '到期日未知'}"
        owner = str(row.get("account") or account or "").strip()
        side = _lower(row.get("position_side") or row.get("side"))
        label = f"{symbol or '未知标的'} {opt_type or '类型未知'} {strike_text}"
        if owner and owner != account:
            label = f"{owner} · {label}"
            contract = f"{owner} · {contract}"
        metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        contract_ref = _upper(row.get("contract_symbol")) or exp or "到期日未知"
        if side:
            contract_ref += f" {side.upper()}"
        complete = owner and symbol and exp and opt_type in {"PUT", "CALL"} and strike_value and strike_value > 0
        key = (owner, _upper(row.get("market") or market), symbol, opt_type, exp, strike_text,
               side, _upper(row.get("currency")), _upper(row.get("contract_symbol")),
               None if complete else index)
        for alert in alerts:
            if not isinstance(alert, Mapping):
                continue
            sev = str(alert.get("severity") or "").strip().lower()
            if sev not in {"red", "warn"}:
                continue
            identity = daily_brief_position_risk_alert_identity(
                row, account=account, market=market, alert=alert
            )
            details = alert.get("details") if isinstance(alert.get("details"), Mapping) else {}
            days = _decimal(row.get("dte", metrics.get("dte", details.get("dte"))))
            dte = int(days) if days is not None and days >= 0 and days == int(days) else None
            if dte is None and exp and exp == brief.get("market_trading_date"):
                dte = 0
            spot = _decimal(row.get("spot", metrics.get("spot", details.get("spot"))))
            items.append(
                {
                    "identity": identity,
                    "severity": sev,
                    "alert_code": str(alert.get("alert_code") or ""),
                    "title": str(alert.get("title") or "持仓风险提醒"),
                    "message": str(alert.get("message") or ""),
                    "holding": holding,
                    "symbol": symbol or "未知标的",
                    "contract": contract,
                    "contract_key": key,
                    "label": label,
                    "contract_ref": contract_ref,
                    "expiry_label": f"{exp} 到期" if exp else "到期日未知",
                    "option": opt_type,
                    "strike": strike_text,
                    "spot": _decimal_text(spot) if spot is not None else None,
                    "dte": dte,
                    "position_lot_id": row.get("position_lot_id"),
                }
            )
    items.sort(key=lambda item: (0 if item["severity"] == "red" else 1, item["holding"], item["alert_code"]))
    return items


def _candidate_alert_brief(
    brief: Mapping[str, Any],
    candidate_identities: Iterable[str],
) -> tuple[dict[str, Any], int]:
    identities = list(dict.fromkeys(str(item or "").strip() for item in candidate_identities if str(item or "").strip()))
    index = {
        str(item.get("identity") or "").strip(): item
        for item in brief.get("candidate_index") or []
        if isinstance(item, Mapping) and str(item.get("identity") or "").strip()
    }
    roll_rows = {
        identity: row for row in brief.get("positions") or []
        if isinstance(row, Mapping)
        and (identity := daily_brief_position_roll_identity(
            row, account=brief.get("account"), market=brief.get("market")))
        in daily_brief_roll_notification_identities(brief)
    }
    risk_alert_rows: dict[str, Mapping[str, Any]] = {}
    valid_risk_ids = daily_brief_position_risk_alert_identities(brief)
    for row in brief.get("positions") or []:
        if not isinstance(row, Mapping):
            continue
        for alert in row.get("risk_alerts") or []:
            if not isinstance(alert, Mapping):
                continue
            identity = daily_brief_position_risk_alert_identity(
                row, account=brief.get("account"), market=brief.get("market"), alert=alert
            )
            if identity and identity in valid_risk_ids:
                risk_alert_rows[identity] = row
    selected = [index[identity] for identity in identities if identity in index]
    missing = [
        identity
        for identity in identities
        if identity not in index and identity not in roll_rows and identity not in risk_alert_rows
    ]
    if missing:
        raise ValueError("candidate alert identity is absent from the successful brief")
    shown = selected
    candidates: dict[str, list[Mapping[str, Any]]] = {
        "sell_put": [],
        "covered_call": [],
    }
    for item in shown:
        family = _lower(item.get("strategy_family"))
        representative = item.get("representative")
        if family in candidates and isinstance(representative, Mapping):
            candidates[family].append(representative)
    wheel_branch_ids = {
        str(representative.get("wheel_branch_id") or representative.get("position_lot_id") or "").strip()
        for item in shown
        if _lower(item.get("strategy_family")) == "wheel"
        and isinstance((representative := item.get("representative")), Mapping)
        and str(representative.get("wheel_branch_id") or representative.get("position_lot_id") or "").strip()
    }
    filtered = dict(brief)
    filtered["candidates"] = candidates
    filtered["wheel_batches"] = [
        dict(row)
        for row in brief.get("wheel_batches") or []
        if isinstance(row, Mapping)
        and str(row.get("wheel_branch_id") or row.get("position_lot_id") or "").strip()
        in wheel_branch_ids
    ]
    kept_positions: list[dict[str, Any]] = []
    seen_pos_ids: set[str] = set()
    for identity in identities:
        row = roll_rows.get(identity) or risk_alert_rows.get(identity)
        if row is not None:
            pos_key = str(row.get("position_lot_id") or id(row))
            if pos_key not in seen_pos_ids:
                seen_pos_ids.add(pos_key)
                kept_positions.append(dict(row))
    filtered["positions"] = kept_positions
    return filtered, max(0, len(selected) - len(shown))


def _local_time_text(value: datetime, *, trading_date: str) -> str:
    if value.date().isoformat() == trading_date:
        return value.strftime("%H:%M")
    return value.strftime("%m-%d %H:%M")


def _fixed_scan_status(brief: Mapping[str, Any], diff: Mapping[str, Any]) -> str:
    if _lower(brief.get("status")) != "ready" or brief.get("data_gaps") or brief.get("actionability") == "blocked":
        return ""
    parts = ["扫描正常"]
    if diff.get("from_revision") is not None and diff.get("changes") == [] and diff.get("material") is False:
        parts.append("与上轮相比无业务变化")
    candidates = brief.get("candidates") if isinstance(brief.get("candidates"), Mapping) else {}
    if (not any(candidates.values())
            and not any(_position_has_advice(row) for row in brief.get("positions") or [] if isinstance(row, Mapping))
            and not any(_whole_number(row.get("recommended_contracts")) or row.get("observation_candidate")
                        for row in brief.get("wheel_batches") or []
                        if isinstance(row, Mapping))):
        parts.append("本轮无符合条件的候选、平仓或移仓动作")
    return "；".join(parts) + "。" if len(parts) > 1 else ""


def _blocked_summary(brief: Mapping[str, Any]) -> str:
    reasons = {_lower(item.get("reason")) for item in brief.get("data_gaps") or [] if isinstance(item, Mapping)}
    if "coverage_missing" in reasons:
        return "本轮行情覆盖不足，暂时无法形成可靠决策。"
    if reasons & {"quote_unusable", "quote_unavailable"}:
        return "本轮可用价格不足，暂时无法形成可靠决策。"
    return "本轮关键数据不可用，暂时无法形成可靠决策。"


def _human_contract(*, expiration: Any, strike: Any, option_type: Any, market: str, currency: str | None = None) -> str:
    expiration_text = _expiration_label(expiration)
    strike_text = _strike_label(strike, market=market)
    if currency is not None:
        strike_text = native_option_amount(strike, currency, quote=True).replace(",", "")
        if "." in strike_text:
            strike_text = strike_text.rstrip("0").rstrip(".")
        if strike_text == "—":
            strike_text = ""
    option_label = _OPTION_LABELS.get(_lower(option_type))
    if not expiration_text or not strike_text or not option_label:
        return "合约信息不完整"
    return f"{expiration_text} {strike_text} {option_label}"


def _expiration_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text[:10])
    except ValueError:
        return ""
    return parsed.strftime("%m-%d")


def _strike_label(value: Any, *, market: str) -> str:
    number = _decimal(value)
    if number is None:
        return ""
    prefix = "$" if market == "US" else ("HK$" if market == "HK" else "")
    return prefix + _decimal_text(number)


def _money(value: float, *, market: str) -> str:
    sign = "-" if value < 0 else ""
    prefix = "$" if market == "US" else ("HK$" if market == "HK" else "")
    return f"{sign}{prefix}{abs(value):,.2f}"


def _percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _positive_rank(value: Any, *, fallback: int) -> int:
    try:
        rank = int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return rank if rank > 0 else fallback


def _whole_number(value: Any) -> int | None:
    number = _number(value)
    return max(0, int(number)) if number is not None else None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if result != result or result in {float("inf"), float("-inf")}:
        return None
    return result


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _decimal_text(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return format(normalized, "f").split(".", 1)[0]
    return format(normalized, "f")


@lru_cache(maxsize=32)
def _safe_zoneinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return _UTC_TZ


def resolve_daily_brief_render_limits(value: Mapping[str, Any] | None) -> dict[str, Any]:
    src = value if isinstance(value, Mapping) else {}
    threshold = _number(src.get(_CSP_LOSS_THRESHOLD))
    return {
        **({_CSP_LOSS_THRESHOLD: threshold} if threshold is not None and threshold > 0 else {}),
        "max_total_items": (src["max_total_items"]
            if type(src.get("max_total_items")) is int and 1 <= src["max_total_items"] <= _MAX_TOTAL_ITEMS
            else _MAX_TOTAL_ITEMS),
        **{key: (src[key] if type(src.get(key)) is int and 0 <= src[key] <= 20 else default)
           for key, default in (("max_close_items", _DEFAULT_MAX_ACTIONS),
                                ("max_roll_up_items", _DEFAULT_MAX_ROLL_ACTIONS),
                                ("max_roll_down_items", _DEFAULT_MAX_ROLL_ACTIONS))},
        "max_candidates_per_strategy": _positive_int(src.get("max_candidates_per_strategy"), _DEFAULT_MAX_CANDIDATES),
        "max_rejection_reasons": _positive_int(src.get("max_rejection_reasons"), _DEFAULT_MAX_REJECTIONS),
    }


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, min(parsed, 20))


def _lower(value: Any) -> str:
    return str(value or "").strip().lower()


def _upper(value: Any) -> str:
    return str(value or "").strip().upper()


def _bounded_markdown(lines: list[str]) -> str:
    return _bounded_message("\n".join(lines))


def _bounded_message(message: str, *, plain_text: bool = False) -> str:
    message = message.strip()
    if len(message) <= _MAX_MESSAGE_CHARS:
        return message
    raise ValueError("render_unavailable: unstructured Daily Brief exceeds the message budget")


__all__ = [
    "build_attribution_reminder_context",
    "build_daily_brief_user_view",
    "resolve_daily_brief_render_limits",
    "render_blocked_brief",
    "render_candidate_alert",
    "render_candidate_alert_card_blocks",
    "render_candidate_alert_card_markdown",
    "render_candidate_alert_text",
    "render_daily_brief_lifecycle",
    "render_delta_brief",
    "render_fixed_failure",
    "render_fixed_failure_text",
    "render_fixed_report",
    "render_fixed_report_card_blocks",
    "render_fixed_report_card_markdown",
    "render_fixed_report_text",
    "render_full_brief",
    "render_query_brief",
    "render_recovery_brief",
]
