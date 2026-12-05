"""Finite decimal parsing kept after assignment and buyback pending inference retired.

Funds capacity now counts aggregate pending cash once and deducts withdrawal
reserves (see docs/WITHDRAWAL_RESERVES.md); it no longer infers assignment or
buyback credits from order history.
"""
from decimal import Decimal, InvalidOperation


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = Decimal(str(value))
        return value if value.is_finite() else None
    except (ValueError, InvalidOperation):
        return None
