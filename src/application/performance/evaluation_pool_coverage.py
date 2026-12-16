"""Endpoint allocation, option locks and the remaining deliverable quantity are distinct."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import metric, number
from domain.domain.performance.evaluation_coverage import coverage_snapshot
from domain.domain.performance.evaluation_window import precedes_cutoff
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_pool_contract import PoolGap, boundary, items, require
from src.application.performance.evaluation_scope import affects


def _obligations(options, delivery, period):
    end = period.effective_end_exclusive_at_ms
    result = []
    for lot in options:
        count = lot["contracts_open"]
        identity = lot["open_event_id"]
        for part in lot["terminal_allocations"]:
            require(not part.get("execution_gap"), "pool_call_release_unverified")
            if part["kind"] in ("cause_pending", "unknown"):
                raise PoolGap("pool_call_release_unverified")
            if part["kind"] != "assignment":
                continue
            key = part["event_id"]
            release = delivery.released_at_ms.get(key)
            uncertain = delivery.release_uncertain_from_ms.get(key)
            require(release is not None and not (uncertain and precedes_cutoff(period, uncertain, end)
                    and not precedes_cutoff(period, release, end)), "pool_call_release_unverified")
            if not precedes_cutoff(period, release, end):
                count += part["contracts"]
        if count:
            result.append({"open_event_id": identity, "contracts": count,
                           "delivery_shares_per_contract": delivery.sizes.get(identity)})
    return result


def _coverage(stmt, rows, holdings, calls):
    require(rows, "stock_inventory_baseline_missing")
    book = rows[0]
    require(all(r == book for r in rows), "stock_inventory_baseline_conflict")
    stmt.proof(book)
    require(book.get("physical_account_ref") == stmt.ref and book.get("environment") == "REAL",
            "pool_physical_account_unverified")
    lots = items(book.get("lots"), "pool_coverage_evidence_invalid")
    total = sum(holdings.values(), Decimal(0))
    require(total == number(book["total_shares"]) and len(lots) == len(holdings)
            and {r["stock_lot_id"]: number(r["shares"]) for r in lots} == holdings,
            "pool_coverage_stock_mismatch")
    allocations = items(book.get("cc_allocations"), "pool_coverage_evidence_invalid")
    for row in (*lots, *allocations):
        stmt.check_scope(row)
    known = {r["open_event_id"]: r["delivery_shares_per_contract"] for r in calls}
    for term in items(book.get("contract_terms", []), "pool_coverage_evidence_invalid"):
        if term["open_event_id"] in known:
            stmt.check_scope(term)
            require(known[term["open_event_id"]] == number(term["delivery_shares_per_contract"]),
                    "pool_coverage_terms_conflict")
    deliverable = number(book["can_sell_qty"])
    require(type(book.get("can_sell_excludes_locked")) is bool and deliverable >= 0,
            "pool_deliverable_basis_unverified")
    if book["can_sell_excludes_locked"] and calls:
        restored = sum(number(r["shares"]) for r in allocations)
        require(book.get("locked_deliverable_verified") is True and number(book["locked_deliverable"]) == restored,
                "pool_dedicated_lock_unverified")
        deliverable += restored
    result = coverage_snapshot(total_shares=total, deliverable_shares=deliverable,
                               lots=lots, calls=calls, allocations=allocations)
    return result["locked_shares"], result["unlocked_deliverable_shares"]


def share_details(stmt, book, sources):
    """End quantities depend on a verified inventory, not the opening cash or quote."""
    end = stmt.period.effective_end_exclusive_at_ms
    if (affects(stmt.scope, sources.issues) or affects(stmt.scope, sources.assigned["issues"])
            or any(s.get("unresolved_sale_at_ms") for s in book.assigned)):
        return
    try:
        physical, pooled = book.inventory_at(end, stmt.balance(end))
    except (ValueError, KeyError, ArithmeticError, TypeError):
        return
    holdings = defaultdict(dict)
    held = book.held(end)
    for lot, (symbol, n) in held.items():
        holdings[symbol][lot] = n
    for lot, n in physical.items():
        holdings[book.symbols[lot]][lot] = n
    calls, baselines = defaultdict(list), defaultdict(list)
    for lot in sources.options:
        if scope_of(lot) == stmt.scope and lot["option_type"] == "call" and lot["position_side"] == "short":
            calls[lot["symbol"]].append(lot)
    for row in sources.facts.get("stock_inventory_baselines", []):
        if (row.get("currency") and scope_of(row) == stmt.scope and row.get("at_ms") == end
                and row.get("balance_boundary", "before_events") == boundary(stmt.period)):
            baselines[canonical_contract_symbol(row["symbol"])].append(row)
    for symbol in sorted(set(holdings) | set(calls) | set(book.enabled)):
        lots = holdings[symbol]
        try:
            live = _obligations(calls[symbol], sources.delivery, stmt.period)
            if not live and not lots and symbol not in book.enabled:
                continue
            locked, free = _coverage(stmt, baselines[symbol], lots, live)
        except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, PoolGap) else "pool_coverage_evidence_invalid"
            locked = free = metric(missing=(reason,))
        yield {"kind": "shares", "at_ms": end, "symbol": symbol, "monitor_enabled": book.enabled.get(symbol),
               "active_shares": str(sum(n for k, n in lots.items() if k in physical)),
               "allocated_active_shares": str(sum(pooled.get(k, 0) for k in lots)),
               "assigned_shares": str(sum(n for k, n in lots.items() if k in held)),
               "locked_shares": locked, "unlocked_deliverable_shares": free}
