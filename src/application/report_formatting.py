from __future__ import annotations


def pct(v, digits: int = 2) -> str:
    import pandas as pd

    if pd.isna(v):
        return "-"
    return f"{float(v) * 100:.{digits}f}%"


def num(v, digits: int = 2) -> str:
    import pandas as pd

    if pd.isna(v):
        return "-"
    return f"{float(v):,.{digits}f}"


def strike_text(v) -> str:
    import pandas as pd

    if pd.isna(v):
        return "-"
    fv = float(v)
    return str(int(fv)) if fv.is_integer() else f"{fv:.2f}"


def attribution_pending_text(row) -> str:
    """Describe the arbiter's result without mistaking every pending row for a choice."""
    reasons = set(row.get("reason_codes") or [])
    if row.get("status") == "conflict":
        return "归属冲突，需核对"
    if "combo_proposal_expired" in reasons:
        return "组合提案已过期，需重新核验确认"
    if reasons == {"combo_confirmation_required"}:
        return "归属待确认，OM Bot 查看"
    if "awaiting_ledger_commit" in reasons and reasons <= {
        "awaiting_ledger_commit",
        "wheel_call_narrowed_by_cost_floor_and_scan",
    }:
        if row.get("rules_enabled") and row.get("selected_candidate_id"):
            return "系统归属处理中"
        return "归属待确认，OM Bot 查看"
    if reasons == {
        "capacity_authority_unavailable",
        "wheel_call_narrowed_by_cost_floor_and_scan",
    }:
        if row.get("rules_enabled"):
            return "归属待核对"
        return "归属待确认，OM Bot 查看"
    if reasons == {"multiple_strategy_candidates"}:
        return "归属待确认，OM Bot 查看"
    if "attribution_evidence_incomplete" in reasons:
        return "归属证据不足，需核对"
    return "归属暂受阻，需核对" if reasons else "归属待核对"


def native_option_currency(value=None, *, symbol=None, market=None) -> str:
    """Keep supplied native currency, otherwise use canonical symbol identity."""
    import pandas as pd
    from domain.domain.option_position_identity import normalize_currency
    from domain.domain.symbol_identity import symbol_currency
    if not pd.isna(value) and str(value or "").strip().lower() not in {"", "nan", "none", "null"}:
        return normalize_currency(value)
    return symbol_currency(symbol) or {"HK": "HKD", "US": "USD"}.get(str(market or "").upper(), "")


def native_option_amount(value, currency: str, *, quote: bool = False) -> str:
    """Format a supplied native amount; quotes retain sub-cent precision."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    try:
        currency = native_option_currency(currency)
        if not currency:
            return "—"
        amount = Decimal(str(value))
        if not amount.is_finite() or isinstance(value, bool) or (quote and amount <= 0):
            return "—"
        if not quote:
            amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return "—"
    prefix = {"HKD": "HK$", "USD": "$", "CNY": "¥"}.get(currency, currency + " ")
    digits = max(2, -amount.normalize().as_tuple().exponent) if quote else 2
    return f"{'-' if amount < 0 else ''}{prefix}{abs(amount):,.{digits}f}"
