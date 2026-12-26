"""Exact balance windows retain their original timestamps and inclusion semantics."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal


def precedes_cutoff(period, event_at_ms, cutoff_ms):
    return event_at_ms <= cutoff_ms if getattr(period, "balance_boundary", "before_events") == "after_events" else event_at_ms < cutoff_ms


def window_matches(row, *, start, end, balance_boundary):
    after = balance_boundary == "after_events"
    return (row.get("start_at_ms") == start and row.get("end_at_ms" if after else "end_exclusive_at_ms") == end
            and row.get("event_inclusion", "[start,end)") == ("(start,end]" if after else "[start,end)"))


@dataclass(frozen=True)
class EvaluationWindow:
    kind: str
    effective_start_at_ms: int
    effective_end_exclusive_at_ms: int

    def __post_init__(self):
        if (self.kind not in {"observation", "statement"} or type(self.effective_start_at_ms) is not int
                or type(self.effective_end_exclusive_at_ms) is not int
                or not 0 < self.effective_start_at_ms < self.effective_end_exclusive_at_ms):
            raise ValueError("invalid exact evaluation window")

    @property
    def balance_boundary(self):
        return "after_events" if self.kind == "observation" else "before_events"

    @property
    def reporting_timezone(self):
        return "UTC"

    @property
    def valuation_open_at_ms(self):
        return self.effective_start_at_ms

    @property
    def valuation_end_at_ms(self):
        return self.effective_end_exclusive_at_ms

    @property
    def is_current(self):
        return False

    @property
    def statistic_days(self):
        return Decimal(self.effective_end_exclusive_at_ms - self.effective_start_at_ms) / Decimal(86400000)

    @property
    def requested_start_date(self):
        return datetime.fromtimestamp(self.effective_start_at_ms / 1000, timezone.utc).date().isoformat()

    @property
    def requested_end_date(self):
        return datetime.fromtimestamp(self.effective_end_exclusive_at_ms / 1000, timezone.utc).date().isoformat()

    def contains(self, timestamp_ms):
        if self.kind == "observation":
            return self.effective_start_at_ms < timestamp_ms <= self.effective_end_exclusive_at_ms
        return self.effective_start_at_ms <= timestamp_ms < self.effective_end_exclusive_at_ms

    def to_dict(self):
        return {"kind": self.kind, "start_at_ms": self.effective_start_at_ms,
                "end_at_ms": self.effective_end_exclusive_at_ms, "reporting_timezone": "UTC",
                "event_inclusion": "(start,end]" if self.kind == "observation" else "[start,end)",
                "balance_boundary": self.balance_boundary, "elapsed_days": str(self.statistic_days)}


def evaluation_calendar_window(kind, base):
    """Use the same inclusive reporting date and clock as the legacy YTD request."""
    from datetime import date, timedelta
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    last = date.fromisoformat(base.requested_end_date)
    if kind == "week":
        first = last - timedelta(days=last.weekday())
    elif kind == "quarter":
        first = last.replace(month=1 + (last.month - 1) // 3 * 3, day=1)
    elif kind == "rolling1y":
        end = last + timedelta(days=1)
        try:
            first = end.replace(year=end.year - 1)
        except ValueError:  # An exclusive leap-day end has no prior-year counterpart.
            first = end.replace(year=end.year - 1, day=28)
    elif kind in ("day", "rolling30", "rolling90"):
        first = last - timedelta(days={"day": 0, "rolling30": 29, "rolling90": 89}[kind])
    elif kind == "inception":
        # The verified start is resolved only after account authorization.
        return replace(base, kind=kind)
    else:
        raise ValueError("unsupported evaluation period")
    at = int(datetime.combine(first, datetime.min.time(), ZoneInfo(base.reporting_timezone)).timestamp() * 1000)
    return replace(base, kind=kind, requested_start_date=first.isoformat(), effective_start_at_ms=at,
                   valuation_open_at_ms=at - 1)


def _has_evidence_refs(row, field="evidence_refs"):
    refs = row.get(field)
    return isinstance(refs, list) and bool(refs) and all(isinstance(v, str) and v.strip() for v in refs)


def inception_window(period, facts, accounts, broker):
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    raw = facts.get("physical_account_bindings")
    if raw is None:
        raw = []
    if not isinstance(raw, list) or any(not isinstance(r, dict) for r in raw):
        raise ValueError("strategy_inception_unverified")
    raw_bindings = [r for r in raw if r.get("account") in accounts
                    and (not broker or r.get("broker") == broker)]
    by_scope = {}
    for row in raw_bindings:
        if any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("account", "broker", "currency")):
            raise ValueError("strategy_inception_unverified")
        identity = (row["account"], row["broker"], row["currency"])
        if identity in by_scope and by_scope[identity] != row:
            raise ValueError("strategy_inception_unverified")
        by_scope[identity] = row
    bindings = list(by_scope.values())
    if ({r["account"] for r in bindings} != set(accounts) or not bindings or any(
            r.get("_binding_conflict")
            or type(r.get("strategy_inception_at_ms")) is not int
            or not _has_evidence_refs(r, "strategy_inception_evidence_refs")
            or r.get("strategy_history_complete_verified") is not True
            or not 0 < r["strategy_inception_at_ms"] < period.effective_end_exclusive_at_ms for r in bindings)):
        raise ValueError("strategy_inception_unverified")
    at = min(r["strategy_inception_at_ms"] for r in bindings)
    first = datetime.fromtimestamp(at / 1000, ZoneInfo(period.reporting_timezone)).date().isoformat()
    return replace(period, requested_start_date=first, effective_start_at_ms=at, valuation_open_at_ms=at - 1)
