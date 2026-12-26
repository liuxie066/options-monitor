"""Collateral is a property of concurrent obligations. It never assigns a strategy."""
from collections import Counter, defaultdict
from decimal import DecimalException

from domain.domain.performance.evaluation import has_evidence_refs, number
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_behavior import direction
from src.application.performance.evaluation_scope import affects


SUFFICIENT = "sufficient"
SHORT = "insufficient_observed"
UNKNOWN = "unknown"
NA = "not_applicable"


def _unit(lot, size):
    if size is None:
        return None
    try:
        demand = size * number(lot["strike"]) if lot["option_type"] == "put" else size
        return demand if demand > 0 else None
    except (ValueError, TypeError, KeyError, DecimalException):
        return None


def _released_at(terminal, delivery):
    if terminal["kind"] in ("cause_pending", "unknown"):
        return None
    if terminal["kind"] not in ("assignment", "exercise"):
        return terminal["closed_at_ms"]
    # A terminal depletes the option lot, but the broker may deliver stock later.
    return delivery.released_at_ms.get(terminal["event_id"])


def _resource(item, cash):
    """Free is a proven lower bound. Only a verified total can prove a shortage."""
    if not item or item.get("resource_verified") is not True or item.get("free_excludes_reserved") is not True:
        return None
    try:
        free = number(item["free_cash" if cash else "free_shares"])
        upper = number(item["total_cash" if cash else "total_shares"]) if item.get("total_verified") is True else None
        allocated = {}
        for lock in item.get("reservations", []):
            event = lock["open_event_id"]
            value = number(lock["amount"])
            count = lock["contracts"]
            if (not isinstance(event, str) or not event or event in allocated or value <= 0
                    or type(count) is not int or count <= 0 or not has_evidence_refs(lock)):
                return None
            allocated[event] = (value, count)
        # A fractional total only bounds the inventory. The independently
        # proven free quantity and each dedicated lock must be whole shares.
        if not cash and any(v < 0 or v != v.to_integral_value()
                            for v in [free, *(a for a, _ in allocated.values())]):
            return None
        if upper is not None and free + sum(v for v, _ in allocated.values()) > upper:
            return None
        return free, upper, allocated
    except (TypeError, ValueError, KeyError, AttributeError, DecimalException):
        return None


def _point_result(proven, units, resource, *, pool_complete, uncertain):
    free, upper, locked = resource
    # An unmatched lock is not fungible. It also cannot invalidate an
    # independently proven ceiling below a different lot's minimum demand.
    verified = {k: lock for k, lock in locked.items() if not uncertain[k] and lock[1] <= proven.get(k, 0)}
    required = {}
    locked_total = sum(value for value, _ in verified.values())
    for identity, quantity in proven.items():
        per_contract = units[identity]
        value, count = verified.get(identity, (0, 0))
        required[identity] = per_contract * quantity - min(value, count * per_contract)
    pooled = free is not None and pool_complete and len(verified) == len(locked) and sum(required.values()) <= free
    outcomes = {}
    for identity, demand in required.items():
        if demand == 0 or pooled:
            outcomes[identity] = SUFFICIENT
        elif upper is not None and upper - locked_total < demand:
            outcomes[identity] = SHORT
        else:
            outcomes[identity] = UNKNOWN
    return outcomes


def _combined(samples):
    """A native ceiling can constrain a proven allocation, never replace its lower bound."""
    if any(r is None for _, _, r, _ in samples):
        return None
    uppers = {r[1] for _, _, r, _ in samples if r[1] is not None}
    if len(uppers) > 1:
        return None
    upper = next(iter(uppers), None)
    allocations = [(r[0], r[2]) for _, _, r, _ in samples if r[0] is not None]
    if not allocations:
        return None, upper, {}
    free, locks = allocations[0]
    if any(item != allocations[0] for item in allocations):
        return None
    if upper is not None and free + sum(v for v, _ in locks.values()) > upper:
        return None
    return free, upper, locks


def _evidence(custody, pool, limit, native):
    for at, upper in native:
        yield at, at + 1, (None, upper, {}) if upper is not None else None, False
    scope, symbol = pool
    kind = "cash" if symbol is None else "stock"
    for row in custody.get((scope, kind), ()):
        at = row["observed_at_ms"]
        if row["balance_boundary"] != "after_events" or at >= limit:
            continue
        end = row.get("valid_until_ms")
        continuous = row.get("continuous_verified") is True and type(end) is int and end > at
        if symbol is not None and row.get("_positions_malformed"):
            yield at, min(limit, end if continuous else at + 1), None, continuous
            continue
        item = row if symbol is None else row["by_symbol"].get(symbol)
        if symbol is not None and symbol not in row["by_symbol"]:
            continue  # A missing symbol is not an observation of zero shares.
        if symbol is not None and row.get("_native_futu") and not row.get("_revision_conflict"):
            continue  # The verified native point is consumed once through the independent channel above.
        if (item and not row.get("_revision_conflict") and not any(k in item for k in (
                "resource_verified", "total_verified", "free_cash", "free_shares", "reservations"))):
            continue  # A valuation alone makes no claim about available collateral.
        yield at, min(limit, end if continuous else at + 1), _resource(item, symbol is None), continuous


def _pool_history(pool, members, observations, limit, issues, native=()):
    """Sweep the whole pool, including pre-window positions and delayed deliveries."""
    changes, starts, ends = defaultdict(list), defaultdict(list), defaultdict(list)
    units, evidence = {}, list(_evidence(observations, pool, limit, native))
    result = {}
    for identity, (lot, unit, releases, pending) in members.items():
        units[identity] = unit
        opened = lot["opened_at_ms"]
        changes[opened].append((identity, lot["contracts_opened"], 0))
        for at, contracts, uncertain_from in releases:
            # One physical receipt can span several consecutive writer ticks.
            # Do not infer either a debit or an outstanding obligation between them.
            if uncertain_from is not None:
                changes[uncertain_from].append((identity, 0, contracts))
            if at < limit:
                changes[at].append((identity, -contracts, -contracts if uncertain_from is not None else 0))
        for at, contracts in pending:
            changes[at].append((identity, 0, contracts))
        result[identity] = {"opening": UNKNOWN, "sustained": True, "samples": {}, "reasons": set()}
    for index, (at, end, _, _) in enumerate(evidence):
        starts[at].append(index)
        ends[end].append(index)
    active, uncertain, observing = Counter(), Counter(), set()
    times = sorted(set(changes) | set(starts) | set(ends) | {limit})
    invalid = affects(pool[0], issues)
    for at in times:
        if at >= limit:
            break
        for key, delta, unresolved in changes.get(at, ()):
            active[key] += delta
            uncertain[key] += unresolved
            if not active[key]:
                del active[key]
        observing.difference_update(ends.get(at, ()))
        observing.update(starts.get(at, ()))
        if not active:
            continue
        resource = None
        samples = [evidence[i] for i in observing]
        proven = {k: n - uncertain[k] for k, n in active.items() if units[k] is not None and n > uncertain[k]}
        incomplete = invalid or proven != active
        if not samples:
            reason = "collateral_observation_missing"
        else:
            resource = _combined(samples)
            reason = "collateral_allocation_unverified" if resource else "collateral_evidence_conflict_or_unverified"
        # An unrelated unresolved delivery prevents pooled sufficiency. It cannot
        # increase a verified cash ceiling below one known obligation's demand.
        outcomes = _point_result(proven, units, resource, pool_complete=not incomplete,
                                 uncertain=uncertain) if resource else {}
        for key in active:
            entry = result[key]
            status = outcomes.get(key, UNKNOWN)
            if at == members[key][0]["opened_at_ms"]:
                entry["opening"] = status
            if status == UNKNOWN:
                entry["reasons"].add(reason)
                if incomplete:
                    entry["reasons"].add("obligation_quantity_or_release_unverified")
            if status != SUFFICIENT or not any(x[3] for x in samples):
                entry["sustained"] = False
            for stamp, _, proof, _ in samples:
                # An interval with only a lower bound does not inherit the
                # shortage witnessed by a single, later total.
                observed = UNKNOWN if status == SHORT and proof[1] is None else status
                previous = entry["samples"].get(stamp)
                if previous in (None, UNKNOWN) or observed == SHORT:
                    entry["samples"][stamp] = observed
    return result


def _report(lot, state):
    item = {k: lot[k] for k in ("account", "broker", "currency", "symbol", "strategy", "open_event_id",
                                 "opened_at_ms", "contracts_opened", "contracts_open")}
    item["behavior"] = direction(lot)
    samples = state["samples"] if state else {}
    counts = Counter(samples.values())
    if lot.get("terminal_execution_reasons"):
        item["contracts_open"] = None
    if state is None:
        opening = lifetime = NA
    else:
        opening = state["opening"]
        lifetime = (SHORT if counts[SHORT] else SUFFICIENT if samples and state["sustained"] else UNKNOWN)
    reasons = set(state["reasons"]) if state else set()
    if opening == UNKNOWN:
        reasons.add("opening_collateral_unverified")
    if lifetime == UNKNOWN:
        reasons.add("continuous_collateral_unverified")
    return {**item, "opening": opening, "lifetime": lifetime, "first_observed_at_ms": min(samples, default=None),
            "last_observed_at_ms": max(samples, default=None), "observation_count": len(samples),
            "sufficient_count": counts[SUFFICIENT], "insufficient_count": counts[SHORT],
            "reasons": sorted(reasons)}


def collateral_report(lots, delivery, period, custody, disputed_events, projection_issues, displayed, *, native=None):
    after = getattr(period, "balance_boundary", "before_events") == "after_events"
    limit = period.effective_end_exclusive_at_ms + int(after)
    first = period.effective_start_at_ms + int(after)
    pools = defaultdict(dict)
    show = set(displayed)
    for lot in lots:
        key = lot["open_event_id"]
        if lot["position_side"] != "short":
            continue
        scope = scope_of(lot)
        symbol = lot["symbol"] if lot["option_type"] == "call" else None
        unit = None if key in disputed_events else _unit(lot, delivery.sizes.get(key))
        releases, pending = [], []
        for terminal in lot["terminal_allocations"]:
            identity = terminal["event_id"]
            release = None if identity in disputed_events else _released_at(terminal, delivery)
            if release is None:
                pending.append((terminal["closed_at_ms"], terminal["contracts"]))
            else:
                releases.append((release, terminal["contracts"], delivery.release_uncertain_from_ms.get(identity)))
        if any(at > first for at, _, _ in releases) or pending:
            show.add(key)
        pools[scope, symbol][key] = lot, unit, releases, pending
    states = {}
    for pool, members in pools.items():
        if show.intersection(members):
            states.update(_pool_history(pool, members, custody, limit, projection_issues, (native or {}).get(pool, ())))
    return [_report(lot, states.get(lot["open_event_id"])) for lot in lots if lot["open_event_id"] in show]


def collateral_summary(rows):
    def totals(key):
        counts = Counter(row[key] for row in rows)
        return {status: counts[status] for status in (SUFFICIENT, SHORT, UNKNOWN, NA)}
    observed = [row for row in rows if row["observation_count"]]
    return {"opening": totals("opening"), "lifetime": totals("lifetime"),
            "first_observed_at_ms": min((row["first_observed_at_ms"] for row in observed), default=None),
            "last_observed_at_ms": max((row["last_observed_at_ms"] for row in observed), default=None)}
