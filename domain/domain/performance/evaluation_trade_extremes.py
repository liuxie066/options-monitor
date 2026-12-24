"""Loss extrema consume canonical complete samples, never reconstruct their PnL."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import has_evidence_refs, metric, number


def trade_extremes(groups, proofs, *, account, broker, currency, projection_conflict=False, assigned_conflict=False):
    populations = []
    scoped = [g for g in groups if (g["account"], g["broker"], g["currency"]) == (account, broker, currency)]
    coverage_missing = ["effective_trade_projection_conflict"] if projection_conflict else []
    if assigned_conflict:
        coverage_missing.append("assigned_stock_projection_unverified")
    for group in scoped:
        missing = ["effective_trade_projection_conflict"] if projection_conflict else []
        if assigned_conflict and group["strategy"] in {"csp", "csp_lc"}:
            missing.append("assigned_stock_projection_unverified")
        if group["pending_n"] or group["historical_unresolved_n"]:
            missing.append("complete_cycle_population_unverified")
        samples = group["samples"]
        identity = {k: group[k] for k in ("account", "broker", "currency", "strategy", "evaluation_object")}
        if missing or not samples:
            result = metric(missing=missing) if missing else metric(status="not_applicable")
            populations.append({**identity, "sample_n": len(samples), "pending_n": group["pending_n"],
                **{key: result for key in ("max_loss_amount", "max_loss_rate", "longest_losing_count", "longest_run_loss_amount")}})
            continue
        losses = [r for r in samples if number(r["net_pnl"]) < 0]
        def interval(sample):
            return {"sample_id": sample["sample_id"], "opening_at_ms": sample["opening_at_ms"], "completed_at_ms": sample["completed_at_ms"]}
        maximum = max((-number(r["net_pnl"]) for r in losses), default=Decimal(0))
        amount = metric(maximum, intervals=[interval(r) for r in losses if -number(r["net_pnl"]) == maximum])
        rates, capital_missing, zero_capital = [], [], False
        for sample in losses:
            found = [r for r in proofs if r.get("kind") == "opening_occupied_capital" and r.get("sample_id") == sample["sample_id"]
                     and (r.get("account"), r.get("broker"), r.get("currency")) == (account, broker, currency)]
            try:
                capitals = set()
                if not found:
                    raise ValueError("opening occupation missing")
                for row in found:
                    if (row.get("actual_verified") is not True or not has_evidence_refs(row)
                            or row.get("source_open_event_id") != sample["source_open_event_id"]
                            or type(row.get("opening_at_ms")) is not int or row["opening_at_ms"] != sample["opening_at_ms"]
                            or number(row.get("contracts")) != number(sample["contracts"])):
                        raise ValueError("opening occupation branch mismatch")
                    value = number(row.get("occupied_capital"))
                    if value < 0:
                        raise ValueError("negative occupation")
                    capitals.add(value)
                if len(capitals) != 1:
                    raise ValueError("opening occupation conflict")
                capital = next(iter(capitals))
                if capital == 0:
                    zero_capital = True
                else:
                    rates.append((-number(sample["net_pnl"]) / capital, sample))
            except (ValueError, TypeError, KeyError, ArithmeticError):
                capital_missing.append("actual_opening_occupation_missing_or_conflicting")
        if capital_missing:
            rate = metric(missing=capital_missing)
        elif zero_capital:
            rate = metric(status="not_applicable", reason="zero_opening_occupation")
        else:
            maximum_rate = max((value for value, _ in rates), default=Decimal(0))
            rate = metric(maximum_rate, intervals=[interval(r) for value, r in rates if value == maximum_rate])
        times = defaultdict(list)
        for sample in samples:
            times[sample["completed_at_ms"]].append(sample)
        ambiguous = any(any(number(r["net_pnl"]) < 0 for r in rows) and any(number(r["net_pnl"]) >= 0 for r in rows)
                        for rows in times.values())
        longest, current, runs = 0, [], []
        for _at, rows in sorted(times.items()):
            if all(number(r["net_pnl"]) < 0 for r in rows):
                current.extend(rows)
            else:
                if current:
                    runs.append(current)
                current = []
        if current:
            runs.append(current)
        longest = max((len(r) for r in runs), default=0)
        periods = [{"sample_ids": sorted(r["sample_id"] for r in run),
                    "first_completion_at_ms": min(r["completed_at_ms"] for r in run),
                    "last_completion_at_ms": max(r["completed_at_ms"] for r in run),
                    "cumulative_loss_amount": str(-sum((number(r["net_pnl"]) for r in run), Decimal(0)))}
                   for run in runs if len(run) == longest]
        count_metric = metric(missing=("simultaneous_loss_nonloss_order_unconfirmed",)) if ambiguous else metric(longest, periods=periods)
        run_amount = metric(missing=("simultaneous_loss_nonloss_order_unconfirmed",)) if ambiguous else metric(
            periods if periods else Decimal(0))
        populations.append({**identity, "sample_n": len(samples), "pending_n": 0, "max_loss_amount": amount,
                            "max_loss_rate": rate, "longest_losing_count": count_metric, "longest_run_loss_amount": run_amount})
    return {"coverage": metric(len(populations), missing=coverage_missing), "populations": populations,
            "sample_unit": "terminal_allocation_branch", "open_samples_excluded": True}
