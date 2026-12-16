"""One read-only view of economic openings, before splitting their strategy ownership."""
from collections import Counter, defaultdict
from decimal import Decimal, DecimalException

from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.performance.evaluation import metric, number
from domain.domain.trade_execution import (
    execution_identity_from_input, ledger_execution_event_set_is_complete,
    structured_deal_keys_from_ledger_event,
)
from src.application.performance.evaluation_attribution import (
    lifecycle_allocation_key, lifecycle_fifo_complete as _fifo_complete, scope_of,
)
from src.application.performance.evaluation_strategy import contribution_subtotal
from src.application.performance.evaluation_stock_fees import group_adjustments


def unproven_executions(events, *, disputed_events=()):
    """An order may have several fills. One fill may have several valid allocations."""
    claims, manual = defaultdict(list), defaultdict(list)
    suspect = set(disputed_events)
    for event in events:
        if event.asset_type != "option":
            continue
        row = event.to_dict()
        raw = row["raw_payload"]
        # An assignment can carry two deals. The stock source is allocated to
        # the physical delivery, sometimes across multiple option terminals.
        # Keep every option identity, including its completion metadata.
        if event.event_type in ("assignment", "exercise") and "stock_settlement" in raw:
            raw = row["raw_payload"] = {k: v for k, v in raw.items() if k != "stock_settlement"}
        keys = structured_deal_keys_from_ledger_event(row, include_legacy_execution_identity=True)
        identity = execution_identity_from_input(raw.get("execution_input"))
        if identity:
            keys.add(identity)
        if not keys and "broker_deal_completion" in raw:
            suspect.add(event.event_id)
        elif not keys and "close_target_resolution" in raw:
            root = raw.get("fee_order_group_id")
            group = ("fifo", root) if isinstance(root, str) and root.strip() else lifecycle_allocation_key(event)
            manual[event.contract_key.account, event.contract_key.broker, event.currency, group].append(row)
        for key in keys:
            claims[key].append(row)
    for group in claims.values():
        if len(group) == 1 and not {"broker_deal_completion", "close_target_resolution"}.intersection(
                group[0]["raw_payload"]):
            continue
        try:
            if ledger_execution_event_set_is_complete(group):
                continue
        except (ValueError, TypeError, AttributeError, KeyError, ArithmeticError):
            pass
        suspect.update(r["event_id"] for r in group)
    for group in manual.values():
        try:
            if _fifo_complete(group):
                continue
        except (ValueError, TypeError, AttributeError, KeyError, ArithmeticError):
            pass
        suspect.update(r["event_id"] for r in group)
    return suspect


def withhold_unverified(lots, conflicts, reasons):
    """Withhold doubtful money before reusing these lots for attribution or cycles."""
    for lot in lots:
        if lot["open_event_id"] not in conflicts:
            continue
        reason = reasons.get(lot["open_event_id"], "execution_allocation_unverified")
        lot["execution_gap"] = reason
        lot.update(attribution="pending", verified_contracts=0,
                   attribution_reasons=sorted(set(lot["attribution_reasons"]) | {reason}))
        for key in ("period_pnl", "period_net_cashflow", "cycle_option_pnl", "period_realized_pnl", "remaining_option_pnl"):
            lot[key] = metric(missing=[*lot[key]["missing_reasons"], reason])


def direction(lot):
    side = {"short": "sell", "long": "buy"}.get(lot["position_side"])
    kind = lot["option_type"]
    return f"{side}_{kind}" if side and kind in ("put", "call") else "unclassified"


_OPENING_STRATEGIES = {"sell_put": "csp", "sell_call": "cc", "buy_call": "long_call", "buy_put": "long_put"}


def classify_openings(lots, ownership, assigned, delivery_gaps, disputed):
    """Classify the effective opening once, keeping the historical proof as a separate observation."""
    intents = {}
    for lot in lots:
        identity = lot["open_event_id"]
        evidence = {k: lot[k] for k in ("strategy", "attribution", "verified_contracts",
                                        "attribution_reasons", "attribution_sources")}
        original = ownership[identity]
        if "ordinary_origin" in original:
            evidence["ordinary_origin"] = original["ordinary_origin"]
        if original["attribution"] == "verified" and evidence["attribution"] != "verified":
            evidence["opening_strategy"] = original["strategy"]
        intents[identity] = lot["intent"] = evidence
        base = _OPENING_STRATEGIES.get(direction(lot))
        if not base or identity in disputed:
            lot.update(strategy="unattributed", attribution="pending", verified_contracts=0,
                       attribution_reasons=[lot.get("execution_gap", "opening_direction_unverified")])
        else:
            lot["opening_strategy"] = base
            if lot["attribution"] != "excluded":
                if "leg" in lot and lot["attribution"] == "verified":
                    lot["group_strategy"] = evidence["strategy"]
                lot.update(strategy=base, attribution="verified", verified_contracts=lot["contracts_opened"],
                           attribution_reasons=[], classification_source="opening_direction")
        ownership[identity] = {k: lot[k] for k in original}
    for row in [*assigned["lots"], *delivery_gaps]:
        parent = ownership.get(row.get("open_event_id"))
        if parent:
            row.update(strategy=parent["strategy"], attribution=parent["attribution"], intent=intents[row["open_event_id"]],
                       attribution_reasons=parent["attribution_reasons"])


def _amounts(rows, reasons, orders=()):
    subtotal = contribution_subtotal(rows)
    # Whole-order evidence is additive only when *all* of its stock sources
    # are in this slice. No individual lot or cycle receives the group amount.
    adjustments = []
    if orders:
        keys = {(scope_of(r), r.get("stock_lot_id")) for r in rows if r["source_kind"] == "stock"}
        adjustments = [o for o in orders if all((o["scope"], lot) in keys for lot in o["lots"])]
        if adjustments:
            total = sum(o["amount"] for o in adjustments)
            if subtotal["value"] is not None:
                total += number(subtotal["value"])
            subtotal = metric(total, source_n=subtotal.get("source_n", 0), order_n=len(adjustments))
    missing = [reason for row in rows for reason in row["value"]["missing_reasons"]]
    if not rows:
        missing.append("no_verified_contributions")
    return {"known_subtotal": subtotal,
            **({"order_adjustments": [o["summary"] for o in adjustments]} if adjustments else {}),
            "net_pnl": metric(subtotal["value"], missing=missing + reasons)}


def _gap_counts(rows):
    """One occurrence per source and reason, independently of any later strategy split."""
    counts = Counter()
    for row in rows:
        reasons = set(row["value"]["missing_reasons"])
        if row.get("missing_price_at"):
            reasons.difference_update(("book_mark_at_cutoff_missing", "qualified_quote_missing"))
            reasons.update(f"{end}_{row['source_kind']}_price_missing" for end in row["missing_price_at"])
        counts.update(reasons)
    return dict(sorted(counts.items()))


def _unique_sources(originals, entries):
    """Keep every disputed link in diagnostics, but count the economic source only once."""
    disputed = defaultdict(list)
    sources = []
    for row in originals:
        if row.get("fact_id") and "non_trade_source_conflict" in row["value"]["missing_reasons"]:
            disputed[scope_of(row), row["fact_id"]].append(row)
        else:
            sources.append(row)
    ambiguous, affected = set(), set()
    for key, claims in disputed.items():
        parents = {r.get("open_event_id") for r in claims}
        if len(parents) == 1:
            sources.append(claims[0])
            continue
        ambiguous.add(key)
        affected.update(r["open_event_id"] for r in claims if r.get("behavior"))
        sources.append({**claims[0], "open_event_id": None, "opening_group": "unlinked", "behavior": None})
    if ambiguous:
        for row in entries:
            if (scope_of(row), row.get("fact_id")) in ambiguous:
                row["opening_group"] = "unlinked"
    return sources, affected


def _summarize(rows, openings, conflicts, period, issues, affected, orders):
    """Count an opening once even when stock and dividend sources outlive the option."""
    by_id = {r["open_event_id"]: openings[r["open_event_id"]] for r in rows
             if r.get("open_event_id") in openings and r.get("behavior")}
    by_id.update((key, openings[key]) for key in affected)
    disputed = by_id.keys() & conflicts
    eligible = [lot for key, lot in by_id.items() if key not in disputed]
    uncertain = sum(bool(lot.get("terminal_execution_reasons")) for lot in eligible)
    missing = {r["open_event_id"] for r in rows if r.get("open_event_id") in by_id and r["value"]["value"] is None}
    valid = [r for r in rows if r.get("behavior") and r.get("open_event_id") in by_id and r["open_event_id"] not in disputed]
    orphan_count = sum(not r.get("behavior") or r.get("open_event_id") not in by_id for r in rows)
    reasons = list(issues)
    if affected:
        reasons.append("non_trade_source_conflict")
        missing.update(affected)
    reasons.extend(by_id[identity]["execution_gap"] for identity in disputed)
    if orphan_count:
        reasons.append("behavior_parent_unverified")
    if any(direction(lot) == "unclassified" for lot in by_id.values()):
        reasons.append("opening_direction_unverified")
    components = defaultdict(list)
    for row in valid:
        kind = row["source_kind"]
        if kind == "delivery":
            kind = "stock"
        components[kind if kind in ("option", "stock", "dividend") else "other_net_income"].append(row)
    known = {r["open_event_id"] for r in valid
             if r["value"].get("verified_subtotal", r["value"])["value"] is not None}
    return {**_amounts(valid, reasons, orders),
            "components": {k: _amounts(group, [], orders) for k, group in components.items()},
            "lots": len(eligible), "contracts": sum(lot["contracts_opened"] for lot in eligible),
            "new_lots": sum(period.contains(lot["opened_at_ms"]) for lot in eligible),
            "new_contracts": sum(lot["contracts_opened"] for lot in eligible if period.contains(lot["opened_at_ms"])),
            "open_lots": None if uncertain else sum(lot["contracts_open"] > 0 for lot in eligible),
            "open_contracts": None if uncertain else sum(lot["contracts_open"] for lot in eligible),
            "unverified_execution_lots": len(disputed) + uncertain, "unlinked_sources": orphan_count,
            "missing_lots": len(missing | disputed), "fully_unpriced_lots": len(by_id.keys() - known),
            "sources": len(rows), "missing_sources": sum(r["value"]["value"] is None for r in rows),
            "gap_counts": _gap_counts(rows),
            "verified_strategy_lots": sum(lot["attribution"] == "verified" for lot in eligible),
            "classified_lots": sum("opening_strategy" in lot for lot in eligible),
            "classified_contracts": sum(lot["contracts_opened"] for lot in eligible if "opening_strategy" in lot),
            "documented_lots": sum(lot["intent"]["attribution"] == "verified" for lot in eligible),
            "documented_contracts": sum(lot["intent"]["verified_contracts"] for lot in eligible),
            "disputed_pair_lots": sum(any(reason.startswith("strategy_group_")
                                      for reason in lot["intent"]["attribution_reasons"]) for lot in eligible),
            "pending_strategy_lots": sum(lot["attribution"] in ("partial", "pending") for lot in eligible)}


def _with_openings(rows, openings, conflicts, period, issues, affected, orders):
    """Partition admitted period facts. Never rerun the ledger with carry-in removed."""
    total = _summarize(rows, openings, conflicts, period, issues, affected, orders)
    suspended = defaultdict(set)
    for key in affected:
        suspended["new" if period.contains(openings[key]["opened_at_ms"]) else "carry_in"].add(key)
    groups = {"new": [], "carry_in": [], "unlinked": []}
    for row in rows:
        groups[row["opening_group"]].append(row)
    by_opening = {}
    for name, sources in groups.items():
        if name == "unlinked" and not sources:
            continue
        part = _summarize(sources, openings, conflicts, period, issues, suspended[name], orders)
        by_opening[name] = {key: part[key] for key in (
            "lots", "contracts", "open_lots", "open_contracts", "unverified_execution_lots",
            "sources", "missing_sources", "missing_lots", "gap_counts", "known_subtotal", "net_pnl")}
        if "order_adjustments" in part:
            by_opening[name]["order_adjustments"] = part["order_adjustments"]
        if not sources and not issues and not suspended[name]:
            for key in ("known_subtotal", "net_pnl"):
                by_opening[name][key] = metric(status="not_applicable")
        if name == "unlinked":
            # Shown for follow-up only. An unproved option link cannot bring
            # separate account income into the behavior subtotal.
            by_opening[name]["withheld_amount"] = contribution_subtotal(sources)
    return {**total, "by_opening": by_opening}


def _estimated_fees(assigned, period, stock_events, orders):
    """Memo only. An estimate never releases a missing actual fee in lot economics."""
    sums = defaultdict(list)
    legacy = defaultdict(list)
    for raw in stock_events:
        fee = raw.get("fee_provenance")
        if (isinstance(fee, dict) and fee.get("basis") == "estimated" and fee.get("amount") is None
                and isinstance(raw.get("stock_event_id"), str)):
            key = (raw.get("account"), normalize_broker(raw.get("broker")), normalize_currency(raw.get("currency")),
                   raw["stock_event_id"])
            legacy[key].append(raw)
    seen = set()
    covered = {(o["scope"], i) for o in orders for i in o["sales"]}
    for sale in assigned["sales"]:
        if (scope_of(sale), sale["stock_event_id"]) in covered:
            continue
        if not period.contains(sale["event_at"]):
            continue
        if sale.get("fee_basis") == "estimated":
            sums[sale["currency"]].append(number(sale["fees"]))
            continue
        key = (*scope_of(sale), sale["stock_event_id"])
        if sale.get("fee_basis") != "missing" or key in seen or len(legacy.get(key, ())) != 1:
            continue
        raw = legacy[key][0]
        try:
            amount = number(raw.get("fees"))
            if amount > 0 and raw.get("trade_time_ms") == sale["event_at"]:
                sums[sale["currency"]].append(amount)
                seen.add(key)
        except (ValueError, DecimalException):
            continue
    return {currency: metric(sum(values, Decimal(0)), status="estimated", count=len(values),
                             legacy_count=sum(k[2] == currency for k in seen)) for currency, values in sums.items()}


def behavior_report(homepage, entries, originals, lots, conflicts, period, projection_issues, assigned, stock_events,
                    *, shared_fees=(), fee_preview=None):
    openings = {lot["open_event_id"]: lot for lot in lots}
    groups = defaultdict(list)
    for row in [*entries, *originals]:
        lot = openings.get(row.get("open_event_id"))
        row["opening_group"] = "unlinked"
        if lot and scope_of(row) == scope_of(lot):
            row["opening_group"] = "new" if period.contains(lot["opened_at_ms"]) else "carry_in"
            row["behavior"] = direction(lot)
            if row["open_event_id"] in conflicts:
                row["execution_gap"] = lot["execution_gap"]
    sources, affected = _unique_sources(originals, entries)
    suspended = defaultdict(set)
    for key in affected:
        lot = openings[key]
        suspended[lot["currency"], direction(lot)].add(key)
    for row in sources:
        groups[row["currency"], row.get("behavior") or "unclassified"].append(row)
    orders = group_adjustments(shared_fees, assigned, sources, conflicts, period, fee_preview)
    estimates = _estimated_fees(assigned, period, stock_events, orders)
    output = []
    for home in homepage:
        currency = home["currency"]
        issues = []
        if any(r.get("currency") in (currency, None, "") and r["source_kind"] != "stock" for r in projection_issues):
            issues.append("effective_trade_projection_conflict")
        if any(r.get("currency") in (currency, None, "") for r in assigned["issues"]):
            issues.append("assigned_stock_projection_unverified")
        selected = []
        currency_affected = set()
        breakdown = []
        for behavior in ("sell_put", "sell_call", "buy_put", "buy_call", "unclassified"):
            group = groups[currency, behavior]
            blocked = suspended[currency, behavior]
            if not group and not blocked:
                continue
            selected.extend(group)
            currency_affected.update(blocked)
            summary = _with_openings(group, openings, conflicts, period, issues, blocked, orders)
            breakdown.append({"behavior": behavior, **summary})
            output.append({"currency": currency, **breakdown[-1]})
        if any(not r["currency"] for r in originals):
            issues.append("currency_unproven")
        total = _with_openings(selected, openings, conflicts, period, issues, currency_affected, orders)
        home["behavior"] = {**total, "by_behavior": breakdown, "estimated_stock_sale_fees": estimates.get(currency)}
    return output
