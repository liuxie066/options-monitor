"""Build dynamic allocations on the same read-only strategy report and evidence digest."""
from decimal import Decimal

from domain.domain.performance.evaluation import metric
from domain.domain.performance.evaluation_risk import strategy_calendar
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_pool_assets import ActiveBook
from src.application.performance.evaluation_pool_contract import PoolGap, Statements, boundary, require
from src.application.performance.evaluation_pool_coverage import share_details
from src.application.performance.evaluation_pool_returns import PoolAccount, segments, chain, ZERO

_INVALID = (ValueError, TypeError, KeyError, ArithmeticError, AttributeError)


def _display(row):
    return {k: str(v) if isinstance(v, Decimal) else v for k, v in row.items()}


def _reason(exc):
    return str(exc) if isinstance(exc, PoolGap) else "pool_evidence_invalid"


def _daily(members, period, currency):
    """Intersect the evidence at common actual trading boundaries, never pad a day."""
    start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
    stamps = zone = None
    refs, calendars = [], []
    for member in members.values():
        raw = member.stmt.raw
        dates = strategy_calendar(raw, start, end, period.reporting_timezone)
        tz = raw.get("calendar_timezone", period.reporting_timezone)
        require(dates, "strategy_daily_calendar_unproven")
        require(stamps is None or (stamps == dates and zone == tz), "pool_daily_calendar_conflict")
        stamps, zone = dates, tz
        refs.extend(raw["evidence_refs"])
        calendars.extend(raw["calendar_evidence_refs"])
    parts = segments(members, period, stamps)
    days, observations, group = [], [], []
    cuts = set(stamps)
    for part in parts:
        group.append(part)
        if part["end_at_ms"] in cuts:
            rate = chain(group)
            row = {"start_at_ms": group[0]["start_at_ms"], "end_at_ms": part["end_at_ms"], "daily_return": str(rate)}
            days.append({"currency": currency, "kind": "day", **row, "segments": len(group),
                         "strategy_pnl": str(sum(r["strategy_pnl"] for r in group))})
            observations.append({**row, "evidence_refs": refs})
            group = []
    return days, {"series_source": "derived_strategy_pool", "return_method": "strategy_twr",
        "strategy_scope": "overall_option_strategy", "physical_accounts": [
            {"account": a, "broker": b} for a, b, _ in sorted(members)],
        "currency": currency, "start_at_ms": start, "end_at_ms": end, "balance_boundary": boundary(period),
        "includes_unrealized": True, "boundary_flows_removed": True, "calendar_complete_verified": True,
        "daily_cutoffs_ms": stamps, "calendar_timezone": zone, "calendar_evidence_refs": calendars,
        "scope_evidence_refs": refs, "evidence_refs": refs, "observations": observations}


class DynamicAllocation:
    """Only the whole verified option scope supplies both numerator and capital."""

    def __init__(self, sources, occupation, refs):
        self.sources, self.occupation = sources, occupation
        self.statements = Statements(sources.facts.get("strategy_pool_history", []), refs, sources.period,
                                     sources.accounts, sources.broker)
        self.currencies = self.statements.members.keys()
        self.details = []
        self.exclusion_conflicts = {}

    def _book(self, key, rows, seen):
        stmt = self.statements.read(key)
        events = self.sources.events[key]
        active = self.occupation.active_stocks.get(key, [])
        # A transfer is independent of every fill. An existing security
        # receipt cannot be submitted again as a discretionary allocation.
        source_ids = {e.event_id for e in (*events, *active)}
        source_ids.update(r.get("fact_id") for r in rows if scope_of(r) == key)
        for source, event in stmt.events.items():
            require(not (event["kind"] == "transfer" and source in source_ids), "pool_source_conflict")
            require((stmt.ref, source) not in seen, "pool_source_conflict")
            seen.add((stmt.ref, source))
        for event in events:
            stmt.check_event(event)
        assets = ActiveBook(stmt, events=active,
            terminals=[e for e in events if e.event_type in ("assignment", "exercise")],
            assigned=self.sources.assigned, delivery=self.sources.delivery,
            marks=self.occupation.marks, custody=self.sources.custody)
        self.sources.check_sales(stmt, assets)
        return stmt, assets

    def _members(self, scopes, currency, rows, shares):
        declarations = self.statements.members.get(currency, set())
        require(declarations, "pool_history_missing")
        end = self.sources.period.effective_end_exclusive_at_ms
        require(end <= self.sources.snapshot.get("valuation_limit_ms", end), "pool_future_balance_unusable")
        conflicts = {m for m in declarations - scopes if self.statements.contradicts_exclusion((*m, currency))}
        self.exclusion_conflicts[currency] = conflicts
        # A missing balance, price or receipt in one account cannot erase
        # independently verified quantities and locks in another account.
        books, seen, gaps = {}, set(), []
        for a, b in sorted(scopes):
            key = a, b, currency
            try:
                stmt, assets = self._book(key, rows, seen)
                shares.extend({"account": a, "broker": b, "currency": currency, **r}
                              for r in share_details(stmt, assets, self.sources))
                books[key] = stmt, assets
            except _INVALID as exc:
                gaps.append(_reason(exc))
        require(set(self.sources.accounts) <= {a for a, _, _ in self.statements.refs},
                "pool_account_coverage_missing")
        require(not conflicts, "pool_strategy_exclusion_conflict")
        require(scopes and scopes <= declarations, "pool_account_coverage_missing")
        require(all(r["attribution"] == "excluded" or (scope_of(r)[:2] in scopes and r["currency"] == currency)
                    for r in rows), "pool_strategy_scope_unverified")
        if gaps:
            raise PoolGap(gaps[0])
        return {key: PoolAccount(stmt, self.sources, assets, rows) for key, (stmt, assets) in books.items()}

    def evaluate(self, scopes, currency, rows):
        period = self.sources.period
        summary = {"kind": "allocation", "currency": currency, "accounts_n": len(scopes)}
        self.details.append(summary)
        shares = []
        try:
            members = self._members(scopes, currency, rows, shares)
            parts = segments(members, period)
        except _INVALID as exc:
            self.details.extend(shares)
            summary["allocated_return"] = metric(missing=(_reason(exc),))
            return summary["allocated_return"], None
        result = summary["allocated_return"] = metric(chain(parts))
        start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
        summary.update(segments=len(parts), opening_equity=str(sum(m.balances[start]["allocated_equity"] for m in members.values())),
            closing_equity=str(sum(m.balances[end]["allocated_equity"] for m in members.values())),
            **{k: str(sum((r[k] for r in parts), ZERO)) for k in ("net_flow", "strategy_pnl", "excluded_active_pnl")})
        self.details.extend({"kind": "segment", "currency": currency, **_display(part)} for part in parts)
        for (account, broker, _), member in members.items():
            scope = {"account": account, "broker": broker, "currency": currency}
            self.details.extend({**scope, "kind": "balance", **_display(r)} for _, r in sorted(member.balances.items()))
            self.details.extend({**scope, "kind": "movement", **_display(r)}
                                for r in sorted(member.assets.movements, key=lambda r: r["at_ms"]))
        self.details.extend(shares)
        try:
            days, derived = _daily(members, period, currency)
        except _INVALID as exc:
            summary["derived_days"] = metric(missing=(_reason(exc),))
            return result, None
        self.details.extend(days)
        summary["derived_days"] = metric(len(days))
        return result, derived
