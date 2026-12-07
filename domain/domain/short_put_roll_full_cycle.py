"""Pure full-cycle premium cashflow and nominal strike-capital-day arithmetic."""

from datetime import date
import math
from decimal import Decimal
from typing import Any, Mapping


def calculate_full_cycle(
    *,
    history: Mapping[str, Any],
    evaluation_date: date,
    expiration: date,
    strike: Any,
    contracts: int,
    multiplier: int,
    currency: str,
    net_credit: Any,
) -> dict[str, Any]:
    if history.get("status") != "available":
        return dict(history)
    try:

        def number(value):
            result = Decimal(str(value))
            if not result.is_finite():
                raise ValueError("nonfinite economics")
            return result

        start = date.fromisoformat(history["opened_market_date"])
        current = date.fromisoformat(history["current_opened_market_date"])
        if type(contracts) is not int or type(multiplier) is not int:
            raise ValueError("invalid contract quantity")
        if contracts != history["contracts"] or multiplier != history["multiplier"] or currency != history["currency"]:
            raise ValueError("history identity mismatch")
        capital = number(strike) * contracts * multiplier
        if not start <= current <= evaluation_date < expiration or capital <= 0 or contracts <= 0 or multiplier <= 0:
            raise ValueError("invalid date or capital")
        if number(history["closed_capital_days"]) < 0 or number(history["current_capital"]) <= 0:
            raise ValueError("invalid history capital")
        days = (
            number(history["closed_capital_days"])
            + number(history["current_capital"]) * (evaluation_date - current).days
        )
        days += capital * (expiration - evaluation_date).days
        cash = number(history["net_cash"]) + number(net_credit)
        if days <= 0:
            raise ValueError("invalid capital days")
        result = {
            **history,
            "evaluation_market_date": evaluation_date.isoformat(),
            "new_expiration": expiration.isoformat(),
            "net_cash": float(cash),
            "net_cash_per_contract": float(cash / contracts),
            "capital_days": float(days),
            "annualized_return": float(cash * 365 / days),
            "contracts": contracts,
            "assumption": "frozen_quotes_and_estimated_fees_then_expire_worthless",
        }
        if not all(
            math.isfinite(result[k]) for k in ("net_cash", "net_cash_per_contract", "capital_days", "annualized_return")
        ):
            raise ValueError("nonfinite output")
        return result
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return {"status": "unavailable", "reason_code": "invalid_full_cycle_economics"}
