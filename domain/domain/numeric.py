"""Pure stdlib finite numeric coercion helpers for ``domain/``."""

from __future__ import annotations

import math
from numbers import Real
from typing import Any


def finite_float(value: Any) -> float | None:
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


__all__ = ["finite_float"]
