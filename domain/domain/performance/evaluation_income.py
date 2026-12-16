"""Non-trade income is recognized on rights/booked evidence, never cash twice."""
from collections import defaultdict
from decimal import Decimal
from domain.domain.performance.evaluation import has_evidence_refs, metric, number


def verified_dividend_rights(rows, *, in_window, held_from, held_until, uncertain_at):
    """Resolve each identity across the batch before choosing an economic window."""
    claims = defaultdict(list)
    rights, missing = {}, []
    for row in rows:
        if row.get("kind") != "dividend_entitlement":
            continue
        identity = row.get("entitlement_id")
        if not isinstance(identity, str) or not identity.strip():
            if type(row.get("at_ms")) is not int or in_window(row["at_ms"]):
                missing.append("dividend_right_unverified")
            continue
        claims[identity].append(row)
    for identity, group in claims.items():
        if any(type(row.get("at_ms")) is not int for row in group):
            missing.append("dividend_right_time_missing")
            continue
        dates = {row["at_ms"] for row in group}
        if not any(in_window(at) for at in dates):
            continue
        if len(dates) != 1:
            missing.append("dividend_right_conflict")
            continue
        at, = dates
        try:
            amounts = {number(row["net_amount"]) for row in group}
        except (ValueError, KeyError, TypeError):
            missing.append("dividend_amount_invalid")
            continue
        if len(amounts) != 1:
            missing.append("dividend_right_conflict")
        elif not all(has_evidence_refs(row) and row.get("net_amount_verified") is True for row in group):
            missing.append("dividend_right_unverified")
        elif uncertain_at is not None and at >= uncertain_at:
            missing.append("dividend_stock_allocation_unverified")
        elif (held_from is not None and at < held_from) or (held_until is not None and at > held_until):
            missing.append("dividend_right_outside_holding")
        else:
            rights[identity] = (at, amounts.pop())
    return rights, missing


def covers_dividend_window(row, start, end, after):
    inclusion = row.get("event_inclusion", "[start,end)")
    covers_left = row["start_at_ms"] < start or (row["start_at_ms"] == start and (after or inclusion == "[start,end)"))
    covers_right = row["end_exclusive_at_ms"] > end or (row["end_exclusive_at_ms"] == end and
                                                       (not after or inclusion == "(start,end]"))
    return inclusion in {"[start,end)", "(start,end]"} and covers_left and covers_right


def stock_dividend_contribution(rows, *, account, broker, currency, stock_lot_id, start, end,
                                balance_boundary="before_events", held_from=None, held_until=None, uncertain_at=None):
    if type(start) is not int or type(end) is not int or start > end:
        return metric(missing=("dividend_window_unverified",))
    scoped = [r for r in rows if (r.get("account"), r.get("broker"), r.get("currency")) == (account, broker, currency)
              and (r.get("stock_lot_id") == stock_lot_id or (r.get("kind") == "coverage" and r.get("all_stock_lots") is True))]
    after = balance_boundary == "after_events"
    in_window = lambda at: start < at <= end if after else start <= at < end
    proofs, missing = [], []
    for row in scoped:
        if row.get("kind") != "coverage":
            continue
        if (not isinstance(row.get("covered_kinds"), list) or type(row.get("start_at_ms")) is not int
                or type(row.get("end_exclusive_at_ms")) is not int):
            missing.append("dividend_coverage_invalid")
        elif "dividend" in row["covered_kinds"]:
            if not covers_dividend_window(row, start, end, after):
                continue
            if row.get("status") != "completeness_proven" or not has_evidence_refs(row):
                missing.append("dividend_coverage_not_complete")
            else:
                proofs.append(row)
    if not proofs:
        missing.append("stock_dividend_completeness_unproven")
    rights, issues = verified_dividend_rights(scoped, in_window=in_window, held_from=held_from,
                                               held_until=held_until, uncertain_at=uncertain_at)
    missing.extend(issues)
    # Payment is only evidence of settlement. The entitlement determines P&L.
    all_ids = {r["entitlement_id"] for r in scoped if r.get("kind") == "dividend_entitlement"
               and isinstance(r.get("entitlement_id"), str) and r["entitlement_id"].strip()}
    for receipt in scoped:
        if receipt.get("kind") == "dividend_payment":
            if type(receipt.get("at_ms")) is not int:
                missing.append("dividend_payment_time_missing")
            elif in_window(receipt["at_ms"]) and (not isinstance(receipt.get("entitlement_id"), str)
                                                   or receipt["entitlement_id"] not in all_ids):
                missing.append("dividend_payment_right_missing")
    total = sum((amount for _, amount in rights.values()), Decimal(0))
    if rights and missing and set(missing) <= {"dividend_stock_allocation_unverified", "dividend_right_outside_holding",
                                              "dividend_right_conflict"}:
        return metric(missing=missing, verified_subtotal=metric(total))
    return metric(total, missing=missing)
