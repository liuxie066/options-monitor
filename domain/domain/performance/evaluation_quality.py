"""Complete cycles are a separate population from current period contributions."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import metric, number
from domain.domain.money import quantize_money


def _branch_lot(lot, paired_legs):
    """A verified group is a link on the leg, not a second economic owner."""
    pair = paired_legs.get(lot["open_event_id"])
    if not pair or lot.get("attribution") != "verified":
        return lot
    family, leg = pair
    return {**lot, "strategy": leg, "leg": leg, "original_strategy": family}


def _resolve_roll_links(links, by_close, by_open):
    close_targets, open_sources, compatible_edges = defaultdict(set), defaultdict(set), {}
    for close_id, open_id, compatible in set(links):
        close_targets[close_id].add(open_id)
        open_sources[open_id].add(close_id)
        pair = (close_id, open_id)
        compatible_edges[pair] = compatible_edges.get(pair, True) and bool(compatible)
    successors, predecessors, ambiguous, disputed_closes = {}, {}, set(), set()
    for (close_id, open_id), compatible in compatible_edges.items():
        if len(close_targets[close_id]) != 1 or len(open_sources[open_id]) != 1 or len(by_close[close_id]) != 1:
            ambiguous.add(open_id)
            disputed_closes.add(close_id)
            continue
        predecessor, _ = by_close[close_id][0]
        successor = by_open.get(open_id)
        if (successor is None or successor.get("terminal_allocations") is None
                or (not successor["terminal_allocations"] and successor.get("contracts_open", 0) <= 0)
                or predecessor.get("strategy") != successor.get("strategy")
                or any(lot.get("attribution", "verified") != "verified" for lot in (predecessor, successor))):
            ambiguous.add(open_id)
            disputed_closes.add(close_id)
            continue
        successors[close_id], predecessors[open_id] = open_id, close_id
        if not compatible:
            ambiguous.add(open_id)
    cycle_opens = set()
    for start_open in list(predecessors):
        seen, cur = {}, start_open
        while cur in predecessors and cur not in seen:
            seen[cur] = len(seen)
            cur = by_close[predecessors[cur]][0][0]["open_event_id"]
        if cur in seen:
            cycle_opens.update(node for node, idx in seen.items() if idx >= seen[cur])
    for open_id in cycle_opens:
        close_id = predecessors.pop(open_id)
        successors.pop(close_id, None)
        ambiguous.add(open_id)
        disputed_closes.add(close_id)
    return successors, predecessors, ambiguous, disputed_closes


def cycle_branches(lots, links, *, paired_legs=None):
    """Allocate the earlier roll result only to its explicitly linked successor."""
    if paired_legs:
        lots = [_branch_lot(lot, paired_legs) for lot in lots]
    by_close = defaultdict(list)
    for lot in lots:
        for terminal in lot.get("terminal_allocations") or []:
            by_close[terminal["event_id"]].append((lot, terminal))
    by_open = {lot["open_event_id"]: lot for lot in lots if lot.get("open_event_id") is not None}
    successors, predecessors, ambiguous, disputed_closes = _resolve_roll_links(links, by_close, by_open)

    def carry_share(lot, terminal, total):
        remaining_qty, remaining = Decimal(lot["contracts_opened"]), total
        for item in sorted(lot["terminal_allocations"], key=lambda r: (r["closed_at_ms"], r["allocation_id"])):
            quantity = Decimal(item["contracts"])
            portion = remaining if quantity == remaining_qty else quantize_money(total * quantity / Decimal(lot["contracts_opened"]))
            if terminal is not None and item["allocation_id"] == terminal["allocation_id"]:
                return portion
            remaining_qty -= quantity
            remaining -= portion
        if terminal is None:
            return remaining
        raise ValueError("terminal allocation is missing")

    def carry(open_id, visited=()):
        if open_id in ambiguous or open_id in visited:
            return metric(missing=("roll_branch_allocation_unverified",))
        close_id = predecessors.get(open_id)
        if close_id is None:
            return metric(Decimal(0))
        prior, terminal = by_close[close_id][0]
        previous = carry(prior["open_event_id"], (*visited, open_id))
        if previous["value"] is None or terminal["option_pnl"]["value"] is None:
            return metric(missing=("roll_chain_fee_or_allocation_missing",))
        return metric(number(terminal["option_pnl"]["value"]) + carry_share(prior, terminal, number(previous["value"])))

    def lineage(open_id):
        path = []
        while open_id not in ambiguous and open_id not in path:
            path.append(open_id)
            if open_id not in predecessors:
                return tuple(reversed(path))
            open_id = by_close[predecessors[open_id]][0][0]["open_event_id"]
        return ()

    result = []
    for lot in lots:
        terminals = lot.get("terminal_allocations")
        if terminals is None:
            result.append(lot)
            continue
        carried = carry(lot["open_event_id"])
        path = lineage(lot["open_event_id"])
        first = by_open[path[0]] if path else None
        common = {**lot, "chain_open_ids": path,
                  "roll_close_ids": tuple(predecessors[key] for key in path[1:]),
                  "cycle_source_open_event_id": first["open_event_id"] if first else None,
                  "cycle_opened_at_ms": first["opened_at_ms"] if first else None}
        # An unallocated roll cannot prove the prior P&L. Its own verified
        # destination still belongs to the pair for drill-down.
        paired = lot if "original_strategy" in lot else next(
            (by_open[k] for k in path if "original_strategy" in by_open[k]), None)
        if paired:
            common.update(group_strategy=paired["original_strategy"], leg=paired["leg"])
        for terminal in terminals:
            if terminal["event_id"] in successors:
                continue
            own = terminal["option_pnl"]
            disputed = terminal["event_id"] in disputed_closes
            value = (None if disputed else
                     number(own["value"]) + carry_share(lot, terminal, number(carried["value"]))
                     if own["value"] is not None and carried["value"] is not None else None)
            extra_missing = (["roll_branch_allocation_unverified"] if disputed
                             else [] if value is not None else ["roll_chain_fee_or_allocation_missing"])
            result.append({**common, "option_closed": True, "assigned": terminal["kind"] in {"assignment", "exercise"},
                           "allocation_disputed": bool(terminal.get("execution_gap")),
                           "sample_id": terminal["allocation_id"], "sample_contracts": terminal["contracts"],
                           "delivered_at_ms": terminal.get("delivered_at_ms"),
                           "receipt_verified": terminal.get("receipt_verified", False),
                           "closed_at_ms": terminal["closed_at_ms"], "terminal_close_event_id": terminal["event_id"],
                           "cycle_option_pnl": metric(value, missing=own["missing_reasons"] + carried["missing_reasons"]
                                                      + extra_missing)})
        if lot["contracts_open"] > 0:
            own = lot["remaining_option_pnl"]
            value = None
            if own["value"] is not None and carried["value"] is not None:
                value = number(own["value"]) + carry_share(lot, None, number(carried["value"]))
            result.append({**common, "option_closed": False, "assigned": False, "closed_at_ms": None,
                           "allocation_disputed": bool(lot.get("terminal_execution_reasons")),
                           "sample_contracts": lot["contracts_open"],
                           "cycle_option_pnl": metric(value, missing=own["missing_reasons"] + carried["missing_reasons"])})
    return result


def cycle_state(branch, stocks, in_window):
    """Classify a terminal allocation using its own delivery and completion dates."""
    terminal = branch.get("terminal_close_event_id")
    close_at = branch["closed_at_ms"]
    if branch.get("allocation_disputed"):
        return ("pending" if close_at is None or in_window(close_at) else "historical_unresolved"), None
    if branch.get("delivered_at_ms") is not None:
        close_at = max(close_at, branch["delivered_at_ms"])
    receipt = branch["assigned"] and branch["option_type"] == "put" and branch["position_side"] == "short"
    if not receipt:
        stocks = []
    sale_gap = max((r["unresolved_sale_at_ms"] for r in stocks if r.get("unresolved_sale_at_ms")), default=None)
    # A verified receipt establishes the physical holding and its exit date.
    # Missing receipt fees still block the net amount through cycle_stock_pnl.
    received = receipt and branch.get("receipt_verified") and len(stocks) == 1
    missing_delivery = branch.get("delivery_events", {}).get(terminal) is False and not received
    if missing_delivery or (receipt and not stocks) or sale_gap is not None:
        at = sale_gap if sale_gap is not None else close_at
        return ("pending" if at is not None and in_window(at) else "historical_unresolved"), None
    if not branch["option_closed"] or any(not r["cycle_closed"] for r in stocks):
        return "open", None
    if any(r.get("closed_at_ms") is None for r in stocks):
        return "pending", None
    if stocks:
        close_at = max([close_at or 0] + [r["closed_at_ms"] for r in stocks])
    return ("closed" if close_at is not None and in_window(close_at) else "outside"), close_at


def _combined(parts):
    problems = [reason for part in parts for reason in part["missing_reasons"]]
    if problems or any(part["value"] is None for part in parts):
        return metric(missing=problems or ("complete_cycle_evidence_missing",))
    return metric(sum((number(part["value"]) for part in parts), Decimal(0)))


def _lifetime(fills):
    states = {r["state"] for r in fills}
    if states <= {"outside", "historical_unresolved"}:
        state = "historical_unresolved" if "historical_unresolved" in states else "outside"
    elif states & {"pending", "historical_unresolved"}:
        return "pending", None
    elif "open" in states:
        return "open", None
    else:
        state = "closed"
    return state, max((r["at"] for r in fills if r["at"] is not None), default=None)


def _outcome(fills, lifetime, additional):
    state, closed_at = lifetime
    net = _combined([part for row in fills for part in row["parts"]] + additional)
    if state == "closed" and net["value"] is None:
        state = "pending"
    if state in ("pending", "historical_unresolved") and net["value"] is not None:
        net = metric(missing=("complete_cycle_evidence_missing",))
    return {"branch": fills[0]["branch"], "fills": fills, "state": state, "at": closed_at, "net": net}


def group_outcome(outcome, family):
    """Project a group drill-down after voting. Never allocate an undivided order amount by count."""
    members = [f for f in outcome["fills"] if f["branch"].get("group_strategy") == family]
    if not members:
        return None
    if len(members) == len(outcome["fills"]):
        return outcome
    gaps = ([metric(missing=("branch_income_allocation_unverified",))]
            if any(f.get("allocation_gap") for f in members) else [])
    return _outcome(members, _lifetime(members), gaps)


def _outcomes(branches, stock_lots, in_window, branch_income):
    """Group executions before filtering by the last economic completion time."""
    stocks = defaultdict(list)
    for stock in stock_lots:
        stocks[stock["source_option_lot_id"]].append(stock)
    groups, claims = defaultdict(list), defaultdict(set)
    for index, branch in enumerate(branches):
        key = branch.get("branch_key", index)
        related = []
        if branch["assigned"] and branch["position_side"] == "short" and branch["option_type"] == "put":
            terminal = branch.get("terminal_close_event_id")
            related = [s for s in stocks[branch["lot_id"]] if not terminal or s.get("source_assignment_event_id") == terminal]
        state, at = cycle_state(branch, related, in_window)
        parts = [branch["cycle_option_pnl"]]
        for stock in related:
            parts.extend((stock["cycle_stock_pnl"], stock.get("cycle_income_pnl",
                           metric(missing=("stock_dividend_completeness_unproven",)))))
        if branch.get("order_disputed"):
            parts.append(metric(missing=("branch_order_conflict",)))
        groups[key].append({"branch": branch, "state": state, "at": at, "parts": parts, "stocks": related})
        for source in branch.get("chain_open_ids", ()):
            claims[source].add(key)

    # Eligibility belongs to the economic branch, not to each fill. Resolve
    # the last completion before deciding whether an income claim is shared.
    lifetimes = {key: _lifetime(fills) for key, fills in groups.items()}
    extras = defaultdict(list)
    for row in branch_income:
        at = row["at_ms"]
        keys = {k for k in claims[row["open_event_id"]]
                if type(at) is not int or lifetimes[k][1] is None or at <= lifetimes[k][1]}
        value = row["value"]
        if value["value"] is not None and not number(value["value"]):
            continue  # an already included charge has no remaining allocation
        for key in keys:
            item = value if len(keys) == 1 else metric(missing=("branch_income_allocation_unverified",))
            extras[key].append((item, row["open_event_id"]))

    for key, fills in groups.items():
        additional = []
        for amount, source in extras[key]:
            targets = [r for r in fills if source in r["branch"]["chain_open_ids"]]
            if len(targets) == 1:
                targets[0]["parts"].append(amount)
            else:
                # An order-level amount can settle a single economic branch,
                # but does not prove a distribution across its original fills.
                additional.append(amount)
                for row in targets:
                    row["allocation_gap"] = True
        yield _outcome(fills, lifetimes[key], additional)


def _record_allocations(details, outcome):
    """Preserve the original allocation IDs and quantities used by capital proofs."""
    for fill in outcome["fills"]:
        lot = fill["branch"]
        strategy = lot.get("original_strategy", lot["strategy"])
        identity = (lot["account"], lot["broker"], lot["currency"], strategy,
                    "strategy_cycle" if strategy in {"csp", "cc"} else "option_trade")
        detail = details.setdefault(identity, {**dict(zip(("account", "broker", "currency", "strategy", "evaluation_object"), identity)),
                                              "samples": [], "pending_n": 0, "historical_unresolved_n": 0, "open_n": 0})
        state = fill["state"]
        if state == "outside":
            continue
        net = _combined(fill["parts"])
        if state == "closed" and (net["value"] is None or fill.get("allocation_gap")):
            state = "pending"
        if state != "closed":
            detail[state + "_n"] += 1
            continue
        detail["samples"].append({"sample_id": lot["sample_id"], "contracts": lot["sample_contracts"],
            "source_open_event_id": lot["cycle_source_open_event_id"], "opening_at_ms": lot["cycle_opened_at_ms"],
            "completed_at_ms": fill["at"], "net_pnl": net["value"], "terminal_event_id": lot["terminal_close_event_id"]})


def cycle_quality(option_lots, stock_lots, *, start, end, include_end=False, roll_links=(), branches=None,
                  sample_groups=None, branch_income=(), outcomes=None):
    in_window = lambda at: start < at <= end if include_end else start <= at < end
    samples, pending, opened, historical = defaultdict(list), defaultdict(int), defaultdict(list), defaultdict(int)
    details = {}
    holding_pending = defaultdict(int)
    if branches is None:
        branches = cycle_branches(option_lots, roll_links)
    for outcome in _outcomes(branches, stock_lots, in_window, branch_income):
        if sample_groups is not None:
            _record_allocations(details, outcome)
        state, lot = outcome["state"], outcome["branch"]
        key = lot["strategy"], lot["currency"]
        if state == "outside":
            continue
        if lot["strategy"] in {"long_call", "long_put"}:
            # Retain the leg's reconciliation rows, never an extra vote.
            if outcomes is not None and state != "historical_unresolved":
                outcomes.append(outcome)
            continue
        # A disputed delivery or sale can hide a still-held position. Missing
        # P&L on a known exit alone does not make the holding indeterminate.
        if state in ("pending", "historical_unresolved") and any(
                f["state"] in ("open", "pending", "historical_unresolved") for f in outcome["fills"]):
            holding_pending[key] += 1
        if state == "historical_unresolved":
            historical[key] += 1
            continue
        if outcomes is not None:
            outcomes.append(outcome)
        value = outcome["net"]["value"]
        if state == "open":
            opened[key].append(number(value) if value is not None else None)
        elif state == "pending":
            pending[key] += 1
        else:
            samples[key].append(number(value))
    result = []
    for key in sorted(set(samples) | set(pending) | set(opened) | set(historical), key=lambda k: tuple(str(v or "") for v in k)):
        values = samples[key]
        wins, losses = [v for v in values if v > 0], [v for v in values if v < 0]
        count = len(values)
        held = [v for v in opened[key] if v is not None]
        incomplete = bool(pending[key] or historical[key])
        status = "partial_warning" if incomplete else "observed"
        unavailable = metric(missing=("complete_cycle_evidence_missing",)) if incomplete else metric(status="not_applicable")
        result.append({"strategy": key[0], "currency": key[1], "sample_n": count, "wins": len(wins),
                       "sample_unit": "economic_branch", "evaluation_object": "strategy_cycle" if key[0] in {"csp", "cc"} else "option_trade",
                       "losses": len(losses), "breakeven_n": count - len(wins) - len(losses),
                       "open_n": len(opened[key]), "pending_n": pending[key], "historical_unresolved_n": historical[key],
                       "holding_pending_n": holding_pending[key],
                       "open_wins": sum(v > 0 for v in held), "open_losses": sum(v < 0 for v in held),
                       "open_breakeven_n": held.count(0), "open_pending_n": len(opened[key]) - len(held),
                       "win_rate": metric(Decimal(len(wins)) / count, status=status) if count else unavailable,
                       "payoff_ratio": metric((sum(wins) / len(wins)) / (-sum(losses) / len(losses)), status=status)
                                         if wins and losses else unavailable,
                       "expectancy": metric(sum(values) / count, status=status) if count else unavailable})
    if sample_groups is not None:
        sample_groups.extend(details.values())
    return result


def branch_rates(cycles, *, pending_attribution_lots=0):
    """Both fractions use exactly the same closed sample. Subtract before rounding."""
    def total(key):
        return sum(r[key] for r in cycles)

    wins, count = total("wins"), total("sample_n")
    open_gaps = total("open_pending_n")
    uncertain = sum(r.get("holding_pending_n", 0) for r in cycles)
    current_wins = wins + total("open_wins")
    current_count = count + total("open_n") - open_gaps
    partial = bool(total("pending_n") or total("historical_unresolved_n") or pending_attribution_lots)
    sample_only = partial or bool(open_gaps)

    def ratio(w, n, incomplete):
        details = {"numerator": w, "denominator": n}
        if n:
            return metric(Decimal(w) / n, status="partial_warning" if incomplete else "observed", **details)
        if incomplete:
            return metric(missing=("complete_cycle_evidence_missing",), **details)
        return metric(status="not_applicable", **details)

    impact = (metric(Decimal(100 * (current_wins * count - wins * current_count)) / (count * current_count),
                     status="partial_warning" if sample_only else "observed") if count
              else metric(status="not_applicable"))
    return {"closed_n": count, "pending_attribution_lots": pending_attribution_lots,
            **({"holding_pending_n": uncertain} if uncertain else {}),
            **{k: total(k) for k in ("open_n", "pending_n", "breakeven_n", "open_wins", "open_losses",
                                     "open_breakeven_n", "open_pending_n", "historical_unresolved_n")},
            "completed_win_rate": ratio(wins, count, partial),
            "current_profit_share": ratio(current_wins, current_count, sample_only),
            "open_impact_pp": impact, "sample_only": sample_only}
