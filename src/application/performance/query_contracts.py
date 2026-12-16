"""Capability errors; public adapters retain their own exception envelopes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class PerformanceQueryError(Exception):
    code: str
    message: str
    hint: str | None = None
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        result = {"code": self.code, "message": self.message}
        if self.hint:
            result["hint"] = self.hint
        if self.details:
            result["details"] = self.details
        return result


EVALUATION_VIEWS = ("overview", "behavior", "collateral", "strategy", "symbol", "cycle", "trade", "gaps", "account", "capital")
EVALUATION_STRATEGIES = ("csp", "cc", "long_call", "long_put", "csp_lc", "cc_lp", "unattributed", "other")
EVALUATION_PERIODS = ("day", "week", "quarter", "rolling30", "rolling90", "rolling1y", "inception")
PERFORMANCE_PERIODS = ("mtd", "ytd", "month", "year", *EVALUATION_PERIODS)
EVALUATION_FILTERS = ("eval_view", "eval_strategy", "eval_symbol")
EXACT_WINDOW_FIELDS = ("window_kind", "start_at_ms", "end_at_ms")
