"""Pandas-aware numeric coercion helpers for src/application.

Consolidates the byte-identical ``_float`` / ``_safe_float`` copies that were
re-implemented per module without eagerly importing pandas at module load time.
``pd.NA`` / ``pd.NaT`` fail ``float()`` with ``TypeError`` and ``NaN`` values
fail ``math.isnan()``, preserving pandas-NA semantics at pure-Python speed.
Callers bind their own local name, e.g.::

    from src.application.numeric_helpers import float_or_none as _float
"""

from __future__ import annotations

import math
from typing import Any


def float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if math.isnan(parsed):
        return None
    return parsed


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if math.isnan(parsed):
        return None
    return parsed


__all__ = [
    "float_or_none",
    "safe_float",
]
