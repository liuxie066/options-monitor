"""Physical stock quantities and explicit CC coverage, independent of stock source."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import metric, number


def coverage_snapshot(*, total_shares, deliverable_shares, lots, calls, allocations):
    total = number(total_shares)
    known, missing = {}, []
    for lot in lots:
        identity, quantity = lot["stock_lot_id"], number(lot["shares"])
        if identity in known or identity == "unattributed_inventory" or quantity < 0:
            missing.append("stock_lot_quantity_conflict")
        known[identity] = quantity
    unknown = total - sum(known.values(), Decimal(0))
    if total < 0 or unknown < 0:
        missing.append("stock_inventory_quantity_conflict")
    # A missing delivery basis does not change how much of the inventory
    # can already be traced to a stock lot.
    unattributed = None if missing else str(unknown)
    if deliverable_shares is None:
        missing.append("deliverable_quantity_missing")
        deliverable = None
    else:
        deliverable = number(deliverable_shares)
        # Holdings can include fractions. Never round a sale balance to
        # manufacture the number of whole shares available for delivery.
        if not 0 <= deliverable <= total or deliverable != deliverable.to_integral_value():
            missing.append("deliverable_quantity_conflict")
    known["unattributed_inventory"] = max(unknown, Decimal(0))
    call_by_id = {r["open_event_id"]: r for r in calls}
    if len(call_by_id) != len(calls):
        missing.append("duplicate_call_identity")
    by_lot, by_call = defaultdict(Decimal), defaultdict(Decimal)
    seen = set()
    for row in allocations:
        pair = row["open_event_id"], row["stock_lot_id"]
        shares = number(row["shares"])
        if pair in seen or shares <= 0 or pair[0] not in call_by_id or pair[1] not in known:
            missing.append("cc_allocation_conflict")
            continue
        seen.add(pair)
        by_call[pair[0]] += shares
        by_lot[pair[1]] += shares
    for identity, used in by_lot.items():
        if used > known[identity]:
            missing.append("stock_shares_covered_twice")
    for identity, call in call_by_id.items():
        if call.get("delivery_shares_per_contract") is None:
            missing.append("actual_delivery_terms_missing")
            continue
        per_contract = number(call["delivery_shares_per_contract"])
        if (per_contract <= 0 or per_contract != per_contract.to_integral_value()
                or by_call[identity] != per_contract * number(call["contracts"])):
            missing.append("cc_coverage_quantity_mismatch")
    locked = sum(by_call.values(), Decimal(0))
    if deliverable is not None and locked > deliverable:
        missing.append("cc_coverage_exceeds_deliverable")
    return {"held_shares": str(total) if total >= 0 else None, "unattributed_shares": unattributed,
            "locked_shares": metric(locked, missing=missing),
            "unlocked_deliverable_shares": metric(deliverable - locked if deliverable is not None else None,
                                                  missing=missing),
            "source_reclassification_changes_total": False}


def ambiguous_disposal_ranges(lots, shares):
    """Unknown disposal source is a range; never guess FIFO or acquisition method."""
    quantities = {r["stock_lot_id"]: number(r["shares"]) for r in lots}
    if len(quantities) != len(lots) or any(q < 0 for q in quantities.values()):
        raise ValueError("invalid or duplicate physical stock lot")
    disposed, total = number(shares), sum(quantities.values(), Decimal(0))
    if not 0 <= disposed <= total:
        raise ValueError("disposal exceeds physical holdings")
    return {identity: {"min_remaining": str(max(Decimal(0), quantity - disposed)),
                       "max_remaining": str(min(quantity, total - disposed))}
            for identity, quantity in quantities.items()}
