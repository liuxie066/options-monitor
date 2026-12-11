"""Pure domain rules for core position risk alerts (decoupled from optional stop-profit plugin).

Covers:
- R-144: ``same_day_expiry_disposition`` (expiry_day ITM/ATM or quote-unavailable; never OTM or settlement_pending)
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


@dataclass(frozen=True)
class _NormalizedRiskEvidence:
    option_type: str
    side: str
    lifecycle: str
    market: str
    currency: str
    exercise_style: str
    dte: int | None
    remaining_trading_sessions: int | None
    spot: float | None
    strike: float | None
    bid: float | None
    ask: float | None
    delta: float | None
    price_tick: float | None
    has_spot_strike: bool
    has_valid_quote: bool
    mid: float | None
    intrinsic: float | None
    extrinsic: float | None


def _clean_text(value: Any, *, default: str = "") -> str:
    return str(value or default).strip()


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


def _is_positive(value: float | None) -> bool:
    return value is not None and value > 0


def _normalize_risk_evidence(
    *,
    option_type: str | None,
    side: str,
    lifecycle_state: str | None,
    dte: Any,
    remaining_trading_sessions: Any,
    market: str | None,
    currency: str | None,
    exercise_style: str | None,
    spot: Any,
    strike: Any,
    bid: Any,
    ask: Any,
    delta: Any,
    price_tick: Any,
) -> _NormalizedRiskEvidence:
    opt_type = _clean_text(option_type).lower()
    spot_val = _finite_float(spot)
    strike_val = _finite_float(strike)
    bid_val = _finite_float(bid)
    ask_val = _finite_float(ask)

    has_spot_strike = _is_positive(spot_val) and _is_positive(strike_val)
    has_valid_quote = _is_positive(bid_val) and ask_val is not None and ask_val >= float(bid_val)
    mid_val = (float(bid_val) + float(ask_val)) / 2.0 if has_valid_quote else None
    intrinsic_val = (
        _intrinsic_value(opt_type, spot=float(spot_val), strike=float(strike_val))
        if has_spot_strike and opt_type in {"call", "put"}
        else None
    )
    extrinsic_val = (
        mid_val - intrinsic_val
        if mid_val is not None and intrinsic_val is not None
        else None
    )
    return _NormalizedRiskEvidence(
        option_type=opt_type,
        side=_clean_text(side, default="short").lower(),
        lifecycle=_clean_text(lifecycle_state).lower(),
        market=_clean_text(market).upper(),
        currency=_clean_text(currency).upper(),
        exercise_style=_clean_text(exercise_style, default="american").lower(),
        dte=_finite_int(dte),
        remaining_trading_sessions=_finite_int(remaining_trading_sessions),
        spot=spot_val,
        strike=strike_val,
        bid=bid_val,
        ask=ask_val,
        delta=_finite_float(delta),
        price_tick=_finite_float(price_tick),
        has_spot_strike=has_spot_strike,
        has_valid_quote=has_valid_quote,
        mid=mid_val,
        intrinsic=intrinsic_val,
        extrinsic=extrinsic_val,
    )


def _evaluate_same_day_expiry(
    ev: _NormalizedRiskEvidence,
) -> tuple[PositionRiskAlert | None, dict[str, Any]]:
    if ev.lifecycle != "expiry_day":
        return None, {}
    if ev.has_spot_strike and ev.option_type in {"call", "put"}:
        spot_val = float(ev.spot)
        strike_val = float(ev.strike)
        moneyness = _moneyness_label(ev.option_type, spot=spot_val, strike=strike_val)
        if moneyness == "otm":
            return None, {"moneyness_status": moneyness}
        label_cn = {"itm": "价内(ITM)", "atm": "贴价(ATM)"}[moneyness]
        return (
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
            ),
            {"moneyness_status": moneyness},
        )
    return (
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
        ),
        {"moneyness_status": "unavailable", "pin_risk_status": "unavailable"},
    )


def _is_short_option(ev: _NormalizedRiskEvidence) -> bool:
    return ev.side == "short" and ev.option_type in {"call", "put"}


def _is_near_expiry(
    dte_val: int | None,
    sessions_val: int | None,
    *,
    lifecycle: str = "",
) -> bool:
    return (
        lifecycle == "expiry_day"
        or (dte_val is not None and 0 <= dte_val <= 2)
        or (sessions_val is not None and 0 <= sessions_val <= 2)
    )


def _evaluate_pin_risk(
    ev: _NormalizedRiskEvidence,
) -> tuple[PositionRiskAlert | None, dict[str, Any]]:
    if not _is_near_expiry(
        ev.dte, ev.remaining_trading_sessions, lifecycle=ev.lifecycle
    ) or not _is_short_option(ev):
        return None, {}
    if not ev.has_spot_strike:
        return None, {"pin_risk_status": "unavailable"}

    spot_val = float(ev.spot)
    strike_val = float(ev.strike)
    abs_dist = abs(spot_val - strike_val)
    rel_dist = abs_dist / spot_val
    hit_rel = rel_dist <= PIN_RISK_REL_DISTANCE_THRESHOLD
    hit_us_abs = ev.market == "US" and abs_dist <= PIN_RISK_US_ABS_DISTANCE_THRESHOLD
    if not (hit_rel or hit_us_abs):
        return None, {"pin_risk_status": "clear"}

    eff_dte = (
        ev.dte
        if ev.dte is not None
        else (ev.remaining_trading_sessions if ev.remaining_trading_sessions is not None else 0)
    )
    pin_sev = SEVERITY_RED if (eff_dte is not None and eff_dte <= 1) else SEVERITY_WARN
    return (
        PositionRiskAlert(
            alert_code=ALERT_PIN_RISK,
            severity=pin_sev,
            title="到期钉住风险（Pin Risk）",
            message=(
                f"距到期仅 {eff_dte} 天且标的现价 {spot_val:g} 紧贴行权价 {strike_val:g}"
                f"（偏离 {rel_dist * 100:.2f}%），存在临到期双向指派与盘后跳空风险，建议提前评估平仓或展期。"
            ),
            details={
                "dte": ev.dte,
                "remaining_trading_sessions": ev.remaining_trading_sessions,
                "spot": spot_val,
                "strike": strike_val,
                "abs_distance": round(abs_dist, 6),
                "rel_distance": round(rel_dist, 6),
            },
        ),
        {"pin_risk_status": "triggered"},
    )


def _ex_dividend_within_window(
    *,
    ex_day: date,
    as_of_day: date | None,
    sessions_to_div: int | None,
) -> bool:
    if sessions_to_div is not None:
        return 0 <= sessions_to_div <= EX_DIV_MAX_TRADING_SESSIONS
    if as_of_day is not None:
        return 0 <= (ex_day - as_of_day).days <= EX_DIV_MAX_CALENDAR_DAYS_FALLBACK
    return False


def _ex_dividend_in_date_bounds(
    *,
    ex_day: date,
    as_of_day: date | None,
    exp_day: date | None,
) -> bool:
    if exp_day is not None and ex_day > exp_day:
        return False
    if as_of_day is not None and ex_day < as_of_day:
        return False
    return True


def _match_ex_dividend_event(
    event: Any,
    *,
    currency_norm: str,
    extrinsic_val: float,
    as_of_day: date | None,
    exp_day: date | None,
) -> tuple[date, float, str, str] | None:
    if not isinstance(event, Mapping):
        return None
    ex_day = _parse_iso_date(event.get("ex_div_date"))
    div_amt = _finite_float(event.get("expected_dividend"))
    div_ccy = _clean_text(event.get("currency")).upper()
    if ex_day is None or not _is_positive(div_amt) or not div_ccy or not currency_norm or div_ccy != currency_norm:
        return None
    if not _ex_dividend_in_date_bounds(ex_day=ex_day, as_of_day=as_of_day, exp_day=exp_day):
        return None
    sessions_to_div = _finite_int(event.get("trading_sessions_until"))
    if not _ex_dividend_within_window(ex_day=ex_day, as_of_day=as_of_day, sessions_to_div=sessions_to_div):
        return None
    div_amt_val = float(div_amt)
    if extrinsic_val >= div_amt_val:
        return None
    coverage = _clean_text(event.get("coverage"), default="announced_only_unverified_forward")
    return ex_day, div_amt_val, div_ccy, coverage


def _is_ex_dividend_eligible_call(ev: _NormalizedRiskEvidence) -> bool:
    if ev.exercise_style != "american" or ev.side != "short" or ev.option_type != "call":
        return False
    if not ev.has_spot_strike or not ev.has_valid_quote or ev.extrinsic is None:
        return False
    return _strictly_itm("call", spot=float(ev.spot), strike=float(ev.strike))


def _evaluate_cc_ex_dividend(
    ev: _NormalizedRiskEvidence,
    *,
    as_of_date: date | str | None,
    expiration: date | str | None,
    ex_dividend_events: Iterable[Mapping[str, Any]] | None,
) -> PositionRiskAlert | None:
    if not _is_ex_dividend_eligible_call(ev):
        return None
    spot_val = float(ev.spot)
    strike_val = float(ev.strike)
    extrinsic_val = float(ev.extrinsic)
    as_of_day = _parse_iso_date(as_of_date)
    exp_day = _parse_iso_date(expiration)

    for event in ex_dividend_events or ():
        matched = _match_ex_dividend_event(
            event,
            currency_norm=ev.currency,
            extrinsic_val=extrinsic_val,
            as_of_day=as_of_day,
            exp_day=exp_day,
        )
        if matched is None:
            continue
        ex_day, div_amt, div_ccy, coverage = matched
        return PositionRiskAlert(
            alert_code=ALERT_CC_EX_DIVIDEND,
            severity=SEVERITY_RED,
            title="价内 Short Call 除息提前指派风险",
            message=(
                f"美式价内 Short Call（现价 {spot_val:g} > 行权价 {strike_val:g}）将于 {ex_day.isoformat()} 除息，"
                f"预计每股现金股息 {div_amt:g} {div_ccy} 高于当前时间价值约 {extrinsic_val:.4f} {ev.currency}，"
                "存在较高的除息前提前指派风险（风险提醒，不代表必然被行权），请核查是否需提前平仓或展期。"
            ),
            details={
                "ex_div_date": ex_day.isoformat(),
                "expected_dividend": div_amt,
                "currency": ev.currency,
                "extrinsic_value": round(extrinsic_val, 6),
                "intrinsic_value": round(ev.intrinsic or 0.0, 6),
                "coverage": coverage,
            },
        )
    return None


def _evaluate_deep_itm_parity(ev: _NormalizedRiskEvidence) -> PositionRiskAlert | None:
    if not _is_short_option(ev) or not ev.has_spot_strike:
        return None
    spot_val = float(ev.spot)
    strike_val = float(ev.strike)
    if not _strictly_itm(ev.option_type, spot=spot_val, strike=strike_val):
        return None

    deep_delta = ev.delta is not None and abs(ev.delta) > DEEP_ITM_DELTA_THRESHOLD
    near_parity = (
        ev.extrinsic is not None
        and _is_positive(ev.price_tick)
        and ev.extrinsic <= DEEP_ITM_EXTRINSIC_TICK_MULTIPLE * float(ev.price_tick)
    )
    if not (deep_delta or near_parity):
        return None

    return PositionRiskAlert(
        alert_code=ALERT_DEEP_ITM_PARITY,
        severity=SEVERITY_WARN,
        title="提前指派风险提醒",
        message=(
            f"现价 {spot_val:g}，{'低于' if ev.option_type == 'put' else '高于'}行权价 {strike_val:g}。"
            "当前持仓触发提前指派风险提醒，请核验账户"
            f"{'交割资金' if ev.option_type == 'put' else '正股持仓'}准备。"
        ),
        details={
            "delta": ev.delta,
            "extrinsic_value": round(ev.extrinsic, 6) if ev.extrinsic is not None else None,
            "price_tick": ev.price_tick,
            "triggered_by_delta": deep_delta,
            "triggered_by_parity": near_parity,
        },
    )


def _evaluate_combo_leg_guard(
    *,
    strategy_group_id: str | None,
    combo_family: str | None,
    leg_role: str | None,
    paired_leg_contract: str | None,
    paired_leg_role: str | None,
) -> PositionRiskAlert | None:
    group_id = _clean_text(strategy_group_id)
    paired = _clean_text(paired_leg_contract)
    if not group_id or not paired:
        return None

    family_norm = _clean_text(combo_family).lower()
    paired_role_norm = _clean_text(paired_leg_role).lower()
    leg_role_norm = _clean_text(leg_role).lower()
    is_cc_lp_protective = (
        family_norm == "cc_lp"
        or paired_role_norm == "long_put"
        or leg_role_norm == "protective_put"
    )
    if is_cc_lp_protective:
        return PositionRiskAlert(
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
    return PositionRiskAlert(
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

    diagnostics: dict[str, Any] = {
        "schema_version": POSITION_RISK_ALERTS_SCHEMA_VERSION,
        "moneyness_status": "not_applicable",
        "pin_risk_status": "not_applicable",
        "dividend_evidence_status": str(dividend_evidence_status or "not_checked"),
    }
    evidence = _normalize_risk_evidence(
        option_type=option_type,
        side=side,
        lifecycle_state=lifecycle_state,
        dte=dte,
        remaining_trading_sessions=remaining_trading_sessions,
        market=market,
        currency=currency,
        exercise_style=exercise_style,
        spot=spot,
        strike=strike,
        bid=bid,
        ask=ask,
        delta=delta,
        price_tick=price_tick,
    )

    # Already expired -> settlement_pending must NEVER trigger same-day expiry or live pin alerts
    if evidence.lifecycle == "settlement_pending":
        return (), SEVERITY_NONE, diagnostics

    alerts: list[PositionRiskAlert] = []
    # 1. R-144: Same-day expiry disposition (expiry_day only)
    expiry_alert, expiry_diag = _evaluate_same_day_expiry(evidence)
    diagnostics.update(expiry_diag)
    if expiry_alert is not None:
        alerts.append(expiry_alert)

    # 2. R-124: Pin risk warning (0 <= dte <= 2 or 0 <= remaining_trading_sessions <= 2)
    pin_alert, pin_diag = _evaluate_pin_risk(evidence)
    diagnostics.update(pin_diag)
    if pin_alert is not None:
        alerts.append(pin_alert)

    # 3. R-12 / R-23: American Short Call ex-dividend early assignment risk (RED only, strictly ITM)
    ex_div_alert = _evaluate_cc_ex_dividend(
        evidence,
        as_of_date=as_of_date,
        expiration=expiration,
        ex_dividend_events=ex_dividend_events,
    )
    if ex_div_alert is not None:
        alerts.append(ex_div_alert)

    # 4. R-122: Deep ITM parity assignment risk
    deep_itm_alert = _evaluate_deep_itm_parity(evidence)
    if deep_itm_alert is not None:
        alerts.append(deep_itm_alert)

    # 5. R-80: Multi-leg association guard (accurate cc_lp protective vs csp_lc participation wording)
    combo_alert = _evaluate_combo_leg_guard(
        strategy_group_id=strategy_group_id,
        combo_family=combo_family,
        leg_role=leg_role,
        paired_leg_contract=paired_leg_contract,
        paired_leg_role=paired_leg_role,
    )
    if combo_alert is not None:
        alerts.append(combo_alert)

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
