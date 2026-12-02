from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from domain.domain.candidate_defaults import DEFAULT_MAX_ABS_DELTA, DEFAULT_MIN_NET_DELIVERY_STEP_PCT, validate_max_abs_delta


INSURANCE_UNDERWRITING_PROFILE = "insurance_underwriting"


@dataclass(frozen=True)
class InsuranceUnderwritingConfig:
    strategy: str = INSURANCE_UNDERWRITING_PROFILE
    min_annualized_return: float = 0.10
    min_net_income: float = 50.0
    min_iv_rv_ratio: float = 1.10
    min_iv_minus_rv: float = 0.05
    min_strike: float | None = None
    max_strike: float | None = None
    min_dte: int | None = None
    max_dte: int | None = None
    max_spread_ratio: float = 0.40
    max_abs_delta: float | None = DEFAULT_MAX_ABS_DELTA
    min_strike_cost_multiplier: float = 1.02
    min_net_delivery_step_pct: float = DEFAULT_MIN_NET_DELIVERY_STEP_PCT
    max_symbol_concentration_after: float | None = None
    max_total_short_put_concentration_after: float | None = None

    def __post_init__(self) -> None:
        validate_max_abs_delta(self.max_abs_delta)
        for field_name in ("max_symbol_concentration_after", "max_total_short_put_concentration_after"):
            val = getattr(self, field_name)
            if val is not None:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0.0 < float(val) <= 1.0):
                    raise ValueError(f"{field_name} must be within (0, 1]")

    @property
    def enabled(self) -> bool:
        return normalize_underwriting_strategy(self.strategy) == INSURANCE_UNDERWRITING_PROFILE


def normalize_underwriting_strategy(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == INSURANCE_UNDERWRITING_PROFILE:
        return INSURANCE_UNDERWRITING_PROFILE
    return text


def evaluate_underwriting_candidate(
    row: dict[str, Any],
    *,
    mode: str,
    cfg: InsuranceUnderwritingConfig,
) -> dict[str, Any]:
    mode_norm = _mode(mode)
    fields = underwriting_fields(row, mode=mode_norm, cfg=cfg)
    from domain.domain.engine.candidate_engine import evaluate_opening_candidate_policy

    decision = evaluate_opening_candidate_policy(
        {**row, **fields},
        mode=mode_norm,
        min_dte=cfg.min_dte,
        max_dte=cfg.max_dte,
        min_strike=_first_float(row, "effective_min_strike", "policy_min_strike")
        if mode_norm == "call"
        else cfg.min_strike,
        max_strike=cfg.max_strike,
        min_annualized_return=cfg.min_annualized_return,
        min_net_premium_cny=cfg.min_net_income,
        min_iv_rv_ratio=cfg.min_iv_rv_ratio,
        min_iv_minus_rv=cfg.min_iv_minus_rv,
        max_spread_ratio=cfg.max_spread_ratio,
        max_abs_delta=cfg.max_abs_delta,
        max_symbol_concentration_after=cfg.max_symbol_concentration_after,
        max_total_short_put_concentration_after=cfg.max_total_short_put_concentration_after,
        require_earnings_evidence=True,
        reject_known_earnings=True,
    )
    return build_underwriting_result(fields, decision)


def build_underwriting_result(fields: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """Project the canonical opening decision into the existing underwriting API."""
    if bool(decision.get("accepted")):
        return {
            "accepted": True,
            "rule": "candidate_engine_policy_accepted",
            "fields": fields,
            "opening_decision": decision,
        }
    reject = dict((decision.get("rejects") or [{}])[0])
    result = _reject(
        str(reject.get("reason") or "candidate_engine_policy_rejected"),
        reject.get("metric_value"),
        reject.get("threshold"),
        fields,
        message=str(reject.get("message") or "Candidate Engine policy rejected candidate"),
    )
    result["opening_decision"] = decision
    return result


def underwriting_fields(
    row: dict[str, Any],
    *,
    mode: str,
    cfg: InsuranceUnderwritingConfig,
) -> dict[str, Any]:
    mode_norm = _mode(mode)
    iv_rv_ratio, iv_minus_rv = _vol_edge(row)
    resolved_min_strike = (
        _first_float(row, "effective_min_strike", "policy_min_strike")
        if mode_norm == "call"
        else cfg.min_strike
    )
    out: dict[str, Any] = {
        "strategy_profile": INSURANCE_UNDERWRITING_PROFILE,
        "insurance_underwriting_mode": mode_norm,
        "short_gamma_profile": "short_gamma",
        "short_vega_profile": "short_vega",
        "iv_rv_ratio": _round_or_none(iv_rv_ratio),
        "iv_minus_rv": _round_or_none(iv_minus_rv),
        "policy_min_dte": cfg.min_dte,
        "policy_max_dte": cfg.max_dte,
        "policy_min_strike": resolved_min_strike,
        "policy_max_strike": cfg.max_strike,
        "policy_min_annualized_return": cfg.min_annualized_return,
        "policy_min_net_premium_cny": cfg.min_net_income,
        "policy_min_iv_rv_ratio": cfg.min_iv_rv_ratio,
        "policy_min_iv_minus_rv": cfg.min_iv_minus_rv,
        "policy_max_spread_ratio": cfg.max_spread_ratio,
        "policy_max_abs_delta": cfg.max_abs_delta,
    }
    if mode_norm == "put":
        out["strike_safety_margin_pct"] = _strike_safety_margin(row, cfg=cfg)
        out["net_assignment_discount_pct"] = _net_assignment_discount(row)
    return out


def rank_underwriting_candidates(
    rows: list[dict[str, Any]],
    *,
    mode: str,
    cfg: InsuranceUnderwritingConfig | None = None,
) -> list[dict[str, Any]]:
    mode_norm = _mode(mode)
    enriched: list[dict[str, Any]] = []
    for row in rows:
        payload = dict(row)
        from domain.domain.strategy_identity import validate_strategy_identity

        identity = validate_strategy_identity(payload, mode=mode_norm)
        if identity is not None and identity["template"] != f"{'csp' if mode_norm == 'put' else 'cc'}_baseline":
            raise ValueError("underwriting compatibility ranking requires a baseline template")
        if cfg is not None:
            cfg_canonical = {
                k: v
                for k, v in asdict(cfg).items()
                if not (
                    k in {"max_symbol_concentration_after", "max_total_short_put_concentration_after"}
                    and v is None
                )
            }
            if identity is not None and {**identity["effective_parameters"], **identity["strike_inputs"]} != cfg_canonical:
                raise ValueError("underwriting config conflicts with strategy identity")
            payload.update(underwriting_fields(payload, mode=mode_norm, cfg=cfg))
        enriched.append(payload)

    from domain.domain.engine.candidate_engine import rank_candidate_rows

    return rank_candidate_rows(enriched, mode=mode_norm)


def underwriting_rank_key(row: dict[str, Any], *, mode: str) -> tuple[Any, ...]:
    """Canonical typed underwriting sort tuple used by ranking provenance."""

    mode_norm = _mode(mode)
    from domain.domain.engine.candidate_engine import build_candidate_rank_key

    return tuple(
        build_candidate_rank_key(row, mode=mode_norm)["sort_tuple"]
    )


def _reject(
    rule: str,
    metric_value: Any,
    threshold: Any,
    fields: dict[str, Any],
    *,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "accepted": False,
        "rule": rule,
        "metric_value": metric_value,
        "threshold": threshold,
        "fields": fields,
        "message": message or rule,
    }


def _vol_edge(row: dict[str, Any]) -> tuple[float | None, float | None]:
    ratio = _float(row.get("iv_rv_ratio"))
    spread = _float(row.get("iv_minus_rv"))
    iv = _first_float(row, "implied_volatility", "iv")
    rv = _first_float(row, "term_matched_rv")
    if ratio is None and iv is not None and rv is not None and rv > 0:
        ratio = iv / rv
    if spread is None and iv is not None and rv is not None:
        spread = iv - rv
    return ratio, spread


def _strike_safety_margin(row: dict[str, Any], *, cfg: InsuranceUnderwritingConfig) -> float | None:
    max_strike = _first_float(row, "max_strike")
    if max_strike is None:
        max_strike = cfg.max_strike
    strike = _float(row.get("strike"))
    if max_strike is None or strike is None or max_strike <= 0:
        return None
    return round((max_strike - strike) / max_strike, 6)


def _net_assignment_discount(row: dict[str, Any]) -> float | None:
    spot = _first_float(row, "spot")
    breakeven = _first_float(row, "breakeven")
    if spot is None or spot <= 0 or breakeven is None:
        return None
    return round((spot - breakeven) / spot, 6)


def _first_float(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = _float(row.get(key))
        if value is not None:
            return value
    return None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        import math

        parsed = float(value)
        if not math.isfinite(parsed):
            return None
        return parsed
    except Exception:
        return None


def _round_or_none(value: float | None) -> float | None:
    return round(value, 6) if value is not None else None


def _mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == "call":
        return "call"
    return "put"
