"""Lightweight pure-stdlib enum contracts shared across performance domain, application, and CLI specs."""
from __future__ import annotations

EVALUATION_VIEWS: tuple[str, ...] = (
    "overview",
    "behavior",
    "collateral",
    "strategy",
    "symbol",
    "cycle",
    "trade",
    "gaps",
    "account",
    "capital",
)
EVALUATION_STRATEGIES: tuple[str, ...] = (
    "csp",
    "cc",
    "long_call",
    "long_put",
    "csp_lc",
    "cc_lp",
    "unattributed",
    "other",
)
EVALUATION_PERIODS: tuple[str, ...] = (
    "day",
    "week",
    "quarter",
    "rolling30",
    "rolling90",
    "rolling1y",
    "inception",
)
PERFORMANCE_PERIODS: tuple[str, ...] = ("mtd", "ytd", "month", "year", *EVALUATION_PERIODS)
COHORT_V5_CONTRACT_VERSIONS: tuple[str, ...] = ("v4", "v5")
COHORT_LEG_TYPES: tuple[str, ...] = ("sell_put", "sell_call", "buy_put", "buy_call")
COHORT_STRATEGIES: tuple[str, ...] = ("csp", "cc", "csp_lc", "cc_lp", "wheel", "unassigned")

__all__ = [
    "COHORT_LEG_TYPES",
    "COHORT_STRATEGIES",
    "COHORT_V5_CONTRACT_VERSIONS",
    "EVALUATION_PERIODS",
    "EVALUATION_STRATEGIES",
    "EVALUATION_VIEWS",
    "PERFORMANCE_PERIODS",
]
