from __future__ import annotations

import math
from typing import Any

from domain.domain.close_advice_contracts import (
    CLOSE_POLICY_VERSIONS,
    DECISION_EVIDENCE_COMPLETE,
    DECISION_EVIDENCE_NOT_EVALUABLE,
    DEFAULT_CLOSE_POLICY,
    EXPIRY_HOLD_MAX_ABS_DELTA,
    EXPIRY_HOLD_MAX_TRADING_SESSIONS,
    FEE_USABLE_STATUSES,
    RECOMMENDATION_CLOSE,
    RECOMMENDATION_HOLD,
    RECOMMENDATION_NOT_EVALUABLE,
    STRICT_CLOSE_POLICY_VERSION,
    STRICT_MAX_REMAINING_ANNUALIZED_RETURN,
    STRICT_MIN_NET_CAPTURE_RATIO,
    V4_CLOSE_POLICY_VERSION,
    CloseAdviceInput,
    UserProvidedCloseAdviceInput,
    safe_float,
    safe_int,
)
from domain.domain.option_position_identity import normalize_account


class PositionAdviceUnavailableError(RuntimeError):
    """The Position Advice evaluator could not be loaded."""


def require_position_advice_plugin() -> Any:
    """Lazily return the built-in Position Advice domain policy module."""
    from domain.domain import position_advice

    return position_advice


def evaluate_close_advice(inp: CloseAdviceInput) -> dict[str, Any]:
    """Evaluate through the built-in Position Advice policy, loaded on first use."""
    from domain.domain.position_advice.policy import evaluate_close_advice as _evaluate

    return _evaluate(inp)


def evaluate_user_provided_close_advice(inp: UserProvidedCloseAdviceInput) -> dict[str, Any]:
    """Account-free close scenario through the built-in policy's shared economics."""
    from domain.domain.position_advice.policy import (
        evaluate_user_provided_close_advice as _evaluate,
    )

    return _evaluate(inp)


def evaluate_user_provided_short_put_roll(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from domain.domain.position_advice.short_put_roll import (
        evaluate_user_provided_short_put_roll as _evaluate,
    )

    return _evaluate(*args, **kwargs)


def evaluate_conditional_covered_call_roll(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from domain.domain.position_advice.covered_call_roll import (
        evaluate_conditional_covered_call_roll as _evaluate,
    )

    return _evaluate(*args, **kwargs)


def sort_advice_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows or [],
        key=lambda row: (
            0
            if str(row.get("recommendation_state") or "").strip().lower()
            == RECOMMENDATION_CLOSE
            else 1
            if str(row.get("recommendation_state") or "").strip().lower()
            == RECOMMENDATION_HOLD
            else 2,
            safe_float(row.get("remaining_max_annualized_return"))
            if safe_float(row.get("remaining_max_annualized_return")) is not None
            else math.inf,
            -(safe_float(row.get("net_capture_ratio")) or 0.0),
            str(row.get("account") or ""),
            str(row.get("symbol") or ""),
            str(row.get("position_lot_id") or ""),
            str(row.get("input_id") or ""),
        ),
    )


def has_complete_close_metrics(row: dict[str, Any]) -> bool:
    basis = safe_float(row.get("capital_basis"))
    metric = "remaining_max_annualized_return"
    if row.get("policy_version") == V4_CLOSE_POLICY_VERSION:
        if row.get("option_type") not in ("put", "call"):
            return False
        if row["option_type"] == "call":
            metric = "unlock_cost_rate"
        delta = safe_float(row.get("delta"))
        if (delta is None or abs(delta) > 1 or (safe_int(row.get("dte")) or 0) <= 0
                or (safe_float(row.get("ask")) or 0) <= 0
                or (safe_float(row.get("strike")) or 0) <= 0
                or safe_float(row.get("otm_distance")) is None
                or safe_float(row.get("estimated_pnl_if_close_net")) is None
                or (safe_float(row.get("all_in_close_cost")) or 0) <= 0
                or row.get("currency") not in ("USD", "HKD")):
            return False
    rate = safe_float(row.get(metric))
    capture = safe_float(row.get("net_capture_ratio"))
    return (
        basis is not None
        and basis > 0
        and rate is not None
        and rate >= 0
        and capture is not None
    )


def select_close_advice_notification_rows(
    rows: list[dict[str, Any]],
    *,
    max_items_per_account: int = 5,
) -> list[dict[str, Any]]:
    """Select only current-policy CLOSE rows with complete decision metrics."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in sort_advice_rows(rows):
        if "assessment_mode" in row and row["assessment_mode"] != "current":
            continue
        if str(row.get("policy_version") or "").strip() not in CLOSE_POLICY_VERSIONS.values():
            continue
        if str(row.get("evaluation_status") or "").strip().lower() != "priced":
            continue
        if (
            str(row.get("decision_evidence_status") or "").strip().lower()
            != DECISION_EVIDENCE_COMPLETE
        ):
            continue
        if (
            str(row.get("recommendation_state") or "").strip().lower()
            != RECOMMENDATION_CLOSE
        ):
            continue
        if not has_complete_close_metrics(row):
            continue
        account = normalize_account(row.get("account")) or "当前账户"
        grouped.setdefault(account, []).append(row)

    selected: list[dict[str, Any]] = []
    for account_rows in grouped.values():
        selected.extend(
            account_rows[:max_items_per_account]
            if max_items_per_account > 0
            else account_rows
        )
    return selected
