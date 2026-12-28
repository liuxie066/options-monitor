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
COHORT_V5_CONTRACT_VERSIONS = ("v4", "v5")
COHORT_V5_TIME_FIELDS = ("opening_start", "opening_end", "observation_date")
COHORT_V5_FILTER_FIELDS = ("leg_type", "strategy")
COHORT_V5_VIEWS = ("summary", "groups", "rows")


def is_v5_opening_cohort_payload(payload: dict[str, Any]) -> bool:
    """Deterministically identify whether a request selects v5 opening_cohort semantics."""
    if payload.get("basis") != "opening_cohort":
        return False
    version = payload.get("contract_version")
    if version == "v5":
        return True
    if version == "v4":
        return False
    return any(payload.get(k) not in (None, "") for k in ("opening_start", "opening_end"))
