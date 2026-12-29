"""Lightweight pure-stdlib enum contracts shared across portfolio domain, application, and CLI specs."""
from __future__ import annotations

ASSIGNMENT_SCENARIOS: tuple[str, ...] = ("short_put", "short_call", "all_short")
PORTFOLIO_GREEKS_SOURCE_MODES: tuple[str, ...] = ("live_read", "frozen_run")

__all__ = [
    "ASSIGNMENT_SCENARIOS",
    "PORTFOLIO_GREEKS_SOURCE_MODES",
]
