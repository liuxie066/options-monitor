"""Pure domain rules for core position risk alerts (decoupled from optional stop-profit plugin).

Covers:
- R-144: ``same_day_expiry_disposition`` (expiry_day only; never settlement_pending)
- R-124: ``pin_risk_warning`` (0 <= dte <= 2 near strike; explicit unavailable when spot missing)
- R-12/R-23: ``cc_ex_dividend_early_assignment`` (American + Short Call + strictly ITM + same currency + extrinsic < dividend)
- R-122: ``deep_itm_parity_assignment`` (strictly ITM short option with |delta| > 0.95 or extrinsic <= 2 * price_tick)
- R-80: ``combo_leg_association_guard`` (accurate cc_lp protective leg vs csp_lc participation leg wording)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
import json
import math
from numbers import Real
from typing import Any, Iterable, Mapping

POSITION_RISK_ALERTS_SCHEMA_VERSION = "position_risk_alerts.v1"

ALERT_SAME_DAY_EXPIRY = "same_day_expiry_disposition"
ALERT_PIN_RISK = "pin_risk_warning"
ALERT_CC_EX_DIVIDEND = "cc_ex_dividend_early_assignment"
ALERT_DEEP_ITM_PARITY = "deep_itm_parity_assignment"
ALERT_COMBO_LEG_GUARD = "combo_leg_association_guard"

SEVERITY_NONE = "none"
SEVERITY_WARN = "warn"
SEVERITY_RED = "red"
SEVERITY_ORDER: dict[str, int] = {
    SEVERITY_NONE: 0,
    SEVERITY_WARN: 1,
    SEVERITY_RED: 2,
}

PIN_RISK_REL_DISTANCE_THRESHOLD = 0.015
PIN_RISK_US_ABS_DISTANCE_THRESHOLD = 0.50
EX_DIV_MAX_TRADING_SESSIONS = 3
EX_DIV_MAX_CALENDAR_DAYS_FALLBACK = 4
DEEP_ITM_DELTA_THRESHOLD = 0.95
DEEP_ITM_EXTRINSIC_TICK_MULTIPLE = 2.0


@dataclass(frozen=True)
class PositionRiskAlert:
    alert_code: str
    severity: str
    title: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Real):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _finite_int(value: Any) -> int | None:
    num = _finite_float(value)
    if num is None or int(num) != num:
        return None
    return int(num)


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _highest_severity(alerts: Iterable[PositionRiskAlert]) -> str:
    best = SEVERITY_NONE
    for alert in alerts:
        sev = str(alert.severity or SEVERITY_NONE).strip().lower()
        if SEVERITY_ORDER.get(sev, 0) > SEVERITY_ORDER.get(best, 0):
            best = sev
    return best


def _moneyness_label(option_type: str, *, spot: float, strike: float) -> str:
    diff_pct = abs(spot - strike) / spot if spot > 0 else 0.0
    if diff_pct <= 0.005:
        return "atm"
    if option_type == "call":
        return "itm" if spot > strike else "otm"
    return "itm" if spot < strike else "otm"


def _strictly_itm(option_type: str, *, spot: float, strike: float) -> bool:
    if option_type == "call":
        return spot > strike
    if option_type == "put":
        return spot < strike
    return False


def _intrinsic_value(option_type: str, *, spot: float, strike: float) -> float:
    if option_type == "call":
        return max(0.0, spot - strike)
    if option_type == "put":
        return max(0.0, strike - spot)
    return 0.0


def evaluate_position_risk_alerts(
    *,
    option_type: str | None,
    side: str = "short",
    lifecycle_state: str | None = None,
    dte: Any = None,
    remaining_trading_sessions: Any = None,
    market: str | None = None,
    currency: str | None = None,
    exercise_style: str | None = "american",
    spot: Any = None,
    strike: Any = None,
    bid: Any = None,
    ask: Any = None,
    delta: Any = None,
    price_tick: Any = None,
    as_of_date: date | str | None = None,
    expiration: date | str | None = None,
    ex_dividend_events: Iterable[Mapping[str, Any]] | None = None,
    dividend_evidence_status: str | None = None,
    strategy_group_id: str | None = None,
    combo_family: str | None = None,
    leg_role: str | None = None,
    paired_leg_contract: str | None = None,
    paired_leg_role: str | None = None,
) -> tuple[tuple[PositionRiskAlert, ...], str, dict[str, Any]]:
    """Evaluate pure position risk alerts for one open short option lot.

    Never depends on optional stop-profit plugin availability. Never guesses
    missing quotes: when quotes are unavailable for an expiry-day or near-expiry
    position, emits explicit ``unavailable`` status diagnostics while still
    emitting date-grounded expiry alerts.
    """

    alerts: list[PositionRiskAlert] = []
    diagnostics: dict[str, Any] = {
        "schema_version": POSITION_RISK_ALERTS_SCHEMA_VERSION,
        "moneyness_status": "not_applicable",
        "pin_risk_status": "not_applicable",
        "dividend_evidence_status": str(dividend_evidence_status or "not_checked"),
    }

    opt_type = str(option_type or "").strip().lower()
    side_norm = str(side or "short").strip().lower()
    lifecycle = str(lifecycle_state or "").strip().lower()
    market_norm = str(market or "").strip().upper()
    currency_norm = str(currency or "").strip().upper()
    style_norm = str(exercise_style or "american").strip().lower()

    dte_val = _finite_int(dte)
    sessions_val = _finite_int(remaining_trading_sessions)
    spot_val = _finite_float(spot)
    strike_val = _finite_float(strike)
    bid_val = _finite_float(bid)
    ask_val = _finite_float(ask)
    delta_val = _finite_float(delta)
    tick_val = _finite_float(price_tick)

    has_spot_strike = (
        spot_val is not None and spot_val > 0 and strike_val is not None and strike_val > 0
    )
    has_valid_quote = (
        bid_val is not None and bid_val > 0 and ask_val is not None and ask_val >= bid_val
    )
    mid_val = (bid_val + ask_val) / 2.0 if has_valid_quote else None
    intrinsic_val = (
        _intrinsic_value(opt_type, spot=spot_val, strike=strike_val)
        if has_spot_strike and opt_type in {"call", "put"}
        else None
    )
    extrinsic_val = (
        mid_val - intrinsic_val
        if mid_val is not None and intrinsic_val is not None
        else None
    )

    # Already expired -> settlement_pending must NEVER trigger same-day expiry or live pin alerts
    if lifecycle == "settlement_pending":
        return (), SEVERITY_NONE, diagnostics

    # 1. R-144: Same-day expiry disposition (expiry_day only)
    if lifecycle == "expiry_day":
        if has_spot_strike and opt_type in {"call", "put"}:
            moneyness = _moneyness_label(opt_type, spot=spot_val, strike=strike_val)
            diagnostics["moneyness_status"] = moneyness
            label_cn = {"itm": "价内(ITM)", "atm": "贴价(ATM)", "otm": "价外(OTM)"}[moneyness]
            alerts.append(
                PositionRiskAlert(
                    alert_code=ALERT_SAME_DAY_EXPIRY,
                    severity=SEVERITY_RED,
                    title="当日到期处置提醒",
                    message=(
                        f"今日到期（DTE=0），当前标的价格 {spot_val:g} / 行权价 {strike_val:g}（{label_cn}），"
                        "请在收盘前明确平仓、展期或接货/交割处置方案，避免收盘前流动性恶化与指派不确定性。"
                    ),
                    details={
                        "dte": 0,
                        "spot": spot_val,
                        "strike": strike_val,
                        "moneyness_status": moneyness,
                    },
                )
            )
        else:
            diagnostics["moneyness_status"] = "unavailable"
            diagnostics["pin_risk_status"] = "unavailable"
            alerts.append(
                PositionRiskAlert(
                    alert_code=ALERT_SAME_DAY_EXPIRY,
                    severity=SEVERITY_RED,
                    title="当日到期处置提醒（行情不可用）",
                    message=(
                        "今日到期（DTE=0），当前行情不可用，请立即核验标的最新价与价内外状态，"
                        "并在收盘前完成平仓、展期或交割准备。"
                    ),
                    details={
                        "dte": 0,
                        "moneyness_status": "unavailable",
                        "pin_risk_status": "unavailable",
                    },
                )
            )

    # 2. R-124: Pin risk warning (0 <= dte <= 2 or 0 <= remaining_trading_sessions <= 2)
    near_expiry = (dte_val is not None and 0 <= dte_val <= 2) or (
        sessions_val is not None and 0 <= sessions_val <= 2
    )
    if near_expiry and side_norm == "short" and opt_type in {"call", "put"}:
        if has_spot_strike:
            abs_dist = abs(spot_val - strike_val)
            rel_dist = abs_dist / spot_val
            hit_rel = rel_dist <= PIN_RISK_REL_DISTANCE_THRESHOLD
            hit_us_abs = market_norm == "US" and abs_dist <= PIN_RISK_US_ABS_DISTANCE_THRESHOLD
            if hit_rel or hit_us_abs:
                eff_dte = dte_val if dte_val is not None else sessions_val
                pin_sev = SEVERITY_RED if (eff_dte is not None and eff_dte <= 1) else SEVERITY_WARN
                diagnostics["pin_risk_status"] = "triggered"
                alerts.append(
                    PositionRiskAlert(
                        alert_code=ALERT_PIN_RISK,
                        severity=pin_sev,
                        title="到期钉住风险（Pin Risk）",
                        message=(
                            f"距到期仅 {eff_dte} 天且标的现价 {spot_val:g} 紧贴行权价 {strike_val:g}"
                            f"（偏离 {rel_dist * 100:.2f}%），存在临到期双向指派与盘后跳空风险，建议提前评估平仓或展期。"
                        ),
                        details={
                            "dte": dte_val,
                            "remaining_trading_sessions": sessions_val,
                            "spot": spot_val,
                            "strike": strike_val,
                            "abs_distance": round(abs_dist, 6),
                            "rel_distance": round(rel_dist, 6),
                        },
                    )
                )
            else:
                diagnostics["pin_risk_status"] = "clear"
        else:
            diagnostics["pin_risk_status"] = "unavailable"

    # 3. R-12 / R-23: American Short Call ex-dividend early assignment risk (RED only, strictly ITM)
    if (
        style_norm == "american"
        and side_norm == "short"
        and opt_type == "call"
        and has_spot_strike
        and _strictly_itm("call", spot=spot_val, strike=strike_val)
        and has_valid_quote
        and extrinsic_val is not None
    ):
        as_of_day = _parse_iso_date(as_of_date)
        exp_day = _parse_iso_date(expiration)
        for event in ex_dividend_events or ():
            if not isinstance(event, Mapping):
                continue
            ex_day = _parse_iso_date(event.get("ex_div_date"))
            div_amt = _finite_float(event.get("expected_dividend"))
            div_ccy = str(event.get("currency") or "").strip().upper()
            sessions_to_div = _finite_int(event.get("trading_sessions_until"))
            if ex_day is None or div_amt is None or div_amt <= 0:
                continue
            if currency_norm and div_ccy and div_ccy != currency_norm:
                continue
            if not div_ccy or not currency_norm:
                continue
            if exp_day is not None and ex_day > exp_day:
                continue
            if as_of_day is not None and ex_day < as_of_day:
                continue
            within_window = False
            if sessions_to_div is not None:
                within_window = 0 <= sessions_to_div <= EX_DIV_MAX_TRADING_SESSIONS
            elif as_of_day is not None:
                within_window = 0 <= (ex_day - as_of_day).days <= EX_DIV_MAX_CALENDAR_DAYS_FALLBACK
            if not within_window:
                continue
            if extrinsic_val < div_amt:
                alerts.append(
                    PositionRiskAlert(
                        alert_code=ALERT_CC_EX_DIVIDEND,
                        severity=SEVERITY_RED,
                        title="价内 Short Call 除息提前指派风险",
                        message=(
                            f"美式价内 Short Call（现价 {spot_val:g} > 行权价 {strike_val:g}）将于 {ex_day.isoformat()} 除息，"
                            f"预计每股现金股息 {div_amt:g} {div_ccy} 高于当前时间价值约 {extrinsic_val:.4f} {currency_norm}，"
                            "存在较高的除息前提前指派风险（风险提醒，不代表必然被行权），请核查是否需提前平仓或展期。"
                        ),
                        details={
                            "ex_div_date": ex_day.isoformat(),
                            "expected_dividend": div_amt,
                            "currency": currency_norm,
                            "extrinsic_value": round(extrinsic_val, 6),
                            "intrinsic_value": round(intrinsic_val or 0.0, 6),
                            "coverage": str(event.get("coverage") or "announced_only_unverified_forward"),
                        },
                    )
                )
                break

    # 4. R-122: Deep ITM parity assignment risk
    if side_norm == "short" and opt_type in {"call", "put"} and has_spot_strike and _strictly_itm(opt_type, spot=spot_val, strike=strike_val):
        deep_delta = delta_val is not None and abs(delta_val) > DEEP_ITM_DELTA_THRESHOLD
        near_parity = (
            extrinsic_val is not None
            and tick_val is not None
            and tick_val > 0
            and extrinsic_val <= DEEP_ITM_EXTRINSIC_TICK_MULTIPLE * tick_val
        )
        if deep_delta or near_parity:
            alerts.append(
                PositionRiskAlert(
                    alert_code=ALERT_DEEP_ITM_PARITY,
                    severity=SEVERITY_WARN,
                    title="深度价内趋近零时间价值提醒",
                    message=(
                        f"短腿处于深度价内（现价 {spot_val:g} / 行权价 {strike_val:g}），"
                        "提前指派风险升高，请提前核验账户交割资金或正股持仓准备。"
                    ),
                    details={
                        "delta": delta_val,
                        "extrinsic_value": round(extrinsic_val, 6) if extrinsic_val is not None else None,
                        "price_tick": tick_val,
                        "triggered_by_delta": deep_delta,
                        "triggered_by_parity": near_parity,
                    },
                )
            )

    # 5. R-80: Multi-leg association guard (accurate cc_lp protective vs csp_lc participation wording)
    group_id = str(strategy_group_id or "").strip()
    paired = str(paired_leg_contract or "").strip()
    family_norm = str(combo_family or "").strip().lower()
    paired_role_norm = str(paired_leg_role or "").strip().lower()
    leg_role_norm = str(leg_role or "").strip().lower()
    if group_id and paired:
        is_cc_lp_protective = (
            family_norm == "cc_lp"
            or paired_role_norm == "long_put"
            or leg_role_norm == "protective_put"
        )
        if is_cc_lp_protective:
            alerts.append(
                PositionRiskAlert(
                    alert_code=ALERT_COMBO_LEG_GUARD,
                    severity=SEVERITY_WARN,
                    title="cc_lp 组合保护腿护栏",
                    message=(
                        f"🛡️ cc_lp 组合保护腿护栏：配对保护腿 {paired} 仍在持仓中，"
                        "严禁孤立平掉保护腿导致下行裸露敞口。"
                    ),
                    details={
                        "strategy_group_id": group_id,
                        "combo_family": "cc_lp",
                        "paired_leg_contract": paired,
                        "paired_leg_role": "long_put",
                        "single_leg_unwind_prohibited": True,
                    },
                )
            )
        else:
            alerts.append(
                PositionRiskAlert(
                    alert_code=ALERT_COMBO_LEG_GUARD,
                    severity=SEVERITY_WARN,
                    title="csp_lc 组合关联腿提醒",
                    message=(
                        f"🔗 csp_lc 组合关联腿：配对参与腿 {paired} 仍在持仓中，"
                        "如需调整建议整组评估。"
                    ),
                    details={
                        "strategy_group_id": group_id,
                        "combo_family": family_norm or "csp_lc",
                        "paired_leg_contract": paired,
                        "paired_leg_role": paired_role_norm or "participation_call",
                        "single_leg_unwind_prohibited": False,
                    },
                )
            )

    alert_tuple = tuple(alerts)
    return alert_tuple, _highest_severity(alert_tuple), diagnostics


def serialize_position_risk_alerts(alerts: Iterable[PositionRiskAlert | Mapping[str, Any]]) -> str:
    payload: list[dict[str, Any]] = []
    for item in alerts:
        if isinstance(item, PositionRiskAlert):
            payload.append(item.to_dict())
        elif isinstance(item, Mapping):
            payload.append(dict(item))
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_position_risk_alerts(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


def highest_severity_from_row(row: Mapping[str, Any]) -> str:
    explicit = str(row.get("highest_risk_alert_severity") or "").strip().lower()
    if explicit in SEVERITY_ORDER:
        return explicit
    alerts = parse_position_risk_alerts(row.get("risk_alerts_json") or row.get("risk_alerts"))
    best = SEVERITY_NONE
    for alert in alerts:
        sev = str(alert.get("severity") or SEVERITY_NONE).strip().lower()
        if SEVERITY_ORDER.get(sev, 0) > SEVERITY_ORDER.get(best, 0):
            best = sev
    return best


def select_position_risk_alert_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    min_severity: str = SEVERITY_RED,
) -> list[dict[str, Any]]:
    """Read-only selector for position risk alert rows (strictly separate from close-advice close selector)."""

    threshold = SEVERITY_ORDER.get(str(min_severity or SEVERITY_RED).strip().lower(), 2)
    selected: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sev = highest_severity_from_row(row)
        if SEVERITY_ORDER.get(sev, 0) >= threshold:
            selected.append(dict(row))
    selected.sort(
        key=lambda item: (
            -SEVERITY_ORDER.get(highest_severity_from_row(item), 0),
            str(item.get("symbol") or ""),
            str(item.get("expiration") or ""),
            str(item.get("position_lot_id") or ""),
        )
    )
    return selected


__all__ = [
    "ALERT_CC_EX_DIVIDEND",
    "ALERT_COMBO_LEG_GUARD",
    "ALERT_DEEP_ITM_PARITY",
    "ALERT_PIN_RISK",
    "ALERT_SAME_DAY_EXPIRY",
    "DEEP_ITM_DELTA_THRESHOLD",
    "DEEP_ITM_EXTRINSIC_TICK_MULTIPLE",
    "EX_DIV_MAX_CALENDAR_DAYS_FALLBACK",
    "EX_DIV_MAX_TRADING_SESSIONS",
    "PIN_RISK_REL_DISTANCE_THRESHOLD",
    "PIN_RISK_US_ABS_DISTANCE_THRESHOLD",
    "POSITION_RISK_ALERTS_SCHEMA_VERSION",
    "PositionRiskAlert",
    "SEVERITY_NONE",
    "SEVERITY_ORDER",
    "SEVERITY_RED",
    "SEVERITY_WARN",
    "evaluate_position_risk_alerts",
    "highest_severity_from_row",
    "parse_position_risk_alerts",
    "select_position_risk_alert_rows",
    "serialize_position_risk_alerts",
]
