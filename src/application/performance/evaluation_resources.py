"""Independent native collateral upper bounds, never NAV, P&L, or a valuation cutoff."""
from collections import Counter, defaultdict

from domain.domain.performance.evaluation import number
from domain.domain.performance.evaluation_window import precedes_cutoff
from src.application.futu_position_book import evidence_digest
from src.application.performance.evaluation_attribution import scope_of


def _within(at, period):
    return (type(at) is int and getattr(period, "valuation_open_at_ms", period.effective_start_at_ms) <= at
            and precedes_cutoff(period, at, period.effective_end_exclusive_at_ms))


def _record_coverage(pool, at, observations, counter):
    """Keep totals, sellable amounts and switch states independent even when one conflicts."""
    _, symbol = pool
    reasons = counter["missing"]
    for reason in {p["reason"] for p in observations if "reason" in p}:
        reasons[reason] += 1
    ceilings = {number(p["ceiling"]) for p in observations if p.get("ceiling") is not None}
    if not ceilings:
        return
    if symbol:
        for key in ("cc_enabled", "sellable"):
            values = {p[key] for p in observations if p.get(key) is not None}
            if len(values) == 1:
                counter[key + "_count"] += 1
                if key == "cc_enabled":
                    enabled, = values
                    if key in counter and counter[key] != enabled:
                        counter["observed_changes"] += 1
                    counter.update(cc_enabled=enabled, cc_observed_at_ms=at)
            else:
                reasons[key + ("_conflict" if values else "_unverified")] += 1
    if len(ceilings) != 1 or any(p.get("absent") for p in observations):
        reasons["resource_total_conflict"] += 1
        return at, None
    counter.setdefault("first_observed_at_ms", at)
    counter["last_observed_at_ms"] = at
    counter["observation_count"] += 1
    return at, ceilings.pop()


def resource_evidence(rows, period, physical_refs, *, operator_bound):
    """Validate operator scope first. Never take these internal rows from a v1 file."""
    grouped, stocks = defaultdict(list), defaultdict(list)
    sources, refs = set(), {}
    for row in rows:
        scope = scope_of(row)
        ref = row["physical_account_ref"]
        if (operator_bound or scope in physical_refs) and physical_refs.get(scope) != ref:
            continue
        resources = row["resources"]
        cash = resources.get("cash")
        at = row["observed_at_ms"]
        key = (scope, ref, row["revision"], resources["config_sha256"])
        if cash and _within(cash["at_ms"], period):
            grouped[(scope, None), cash["at_ms"]].append(cash)
            sources.add(evidence_digest([key, cash]))
            refs[scope] = ref
        if _within(at, period):
            scope_stocks = {pos["symbol"]: {"ceiling": pos["total_shares"],
                **resources.get("stocks", {}).get(pos["symbol"], {})} for pos in row["positions"]}
            stocks[scope, at].append(scope_stocks)
            sources.add(evidence_digest([key, at, row["response_sha256"], scope_stocks]))
            refs[scope] = ref
    for (scope, at), books in stocks.items():
        for symbol in set().union(*books):
            grouped[(scope, symbol), at] = [b.get(symbol, {"absent": True}) for b in books]

    history, summaries = defaultdict(list), {}
    for (pool, at), points in sorted(grouped.items(), key=lambda pair: pair[0][1]):
        scope, symbol = pool
        if pool not in summaries:
            summaries[pool] = {"account": scope[0], "broker": scope[1], "currency": scope[2],
                               "symbol": symbol, "observation_count": 0, "missing": Counter()}
            if symbol:
                summaries[pool].update(sellable_count=0, cc_enabled_count=0, observed_changes=0)
        outcome = _record_coverage(pool, at, points, summaries[pool])
        if outcome:
            history[pool].append(outcome)
    summary = []
    for pool in sorted(summaries, key=lambda p: (p[0], p[1] or "")):
        row = summaries[pool]
        summary.append({**row, "missing": dict(sorted(row["missing"].items()))})
    return history, summary, sorted(sources), refs
