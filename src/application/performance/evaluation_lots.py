"""Lot contributions and cycle amounts share canonical allocations, never legacy totals."""
from domain.domain.performance.evaluation_window import precedes_cutoff
from collections import defaultdict
from decimal import Decimal, DecimalException

from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.performance.evaluation import metric, number
from domain.domain.performance.models import OptionInstrumentKey
from src.application.futu_position_book import option_terms
from src.application.performance.evaluation_sources import evaluation_marks, strict_price


def _remaining(opened, allocations, period, at):
    if not precedes_cutoff(period, opened.event_time_ms, at):
        return 0
    return opened.contracts - sum(a.contracts for a in allocations if precedes_cutoff(period, a.closed_at_ms, at))


def _broker_option_price(book, instrument, side, size, sizes):
    """Resolve the multiplier from outstanding ledger terms, never from market value."""
    if book.get("_revision_conflict") or book.get("_positions_invalid"):
        return None
    if "observed_contracts" not in book:
        rows = [r for r in book["option_positions"] if r["instrument_key"] == instrument.instrument_key]
        if len(rows) == 1 and rows[0]["side"] == side and rows[0]["contracts"] == size:
            return rows[0]["price"]
        return None
    terms = option_terms(instrument.symbol, instrument.option_type, instrument.strike,
                         instrument.expiration_ymd, instrument.currency)
    matching = [r for r in book["observed_contracts"] if tuple(r["terms"]) == terms]
    if len(matching) != 1 or len(sizes[terms]) != 1:
        return None
    item, = matching
    if item.get("side") != side or item.get("contracts") != size:
        return None
    try:
        if item.get("multiplier") is not None and number(item["multiplier"]) != instrument.multiplier:
            return None
        price = number(item["nominal_price"])
        signed = -size if side == "short" else size
        if price > 0 and number(item["market_value"]) == price * signed * instrument.multiplier:
            return price
    except (KeyError, ValueError, TypeError, DecimalException):
        pass
    return None


def _archived_option_marks(custody, projection, allocations, opens, period):
    """An entire instrument/side must reconcile before pricing any of its lots."""
    if not custody or getattr(period, "balance_boundary", None) != "after_events":
        return []
    marks = []
    for at in (period.effective_start_at_ms, period.effective_end_exclusive_at_ms):
        books = defaultdict(list)
        for (scope, kind), rows in custody.items():
            if kind != "stock":
                continue
            for row in rows:
                if (row["observed_at_ms"] == at and row["balance_boundary"] == "after_events"
                        and ("option_positions" in row or "observed_contracts" in row
                             or row.get("_revision_conflict") or row.get("_positions_invalid"))):
                    books[scope].append(row)
        if not books:
            continue
        outstanding = defaultdict(int)
        sizes = defaultdict(lambda: defaultdict(set))
        for lot in projection.lots:
            key = lot.contract_key
            scope = key.account, key.broker, lot.currency
            if lot.asset_type != "option" or scope not in books:
                continue
            size = _remaining(opens[lot.open_event_id], allocations[lot.lot_id], period, at)
            if size > 0:
                instrument = OptionInstrumentKey.from_contract_key(key, currency=lot.currency, multiplier=lot.multiplier)
                terms = option_terms(instrument.symbol, instrument.option_type, instrument.strike,
                                     instrument.expiration_ymd, instrument.currency)
                sizes[scope][terms].add(instrument.multiplier)
                outstanding[scope, instrument, lot.position_side] += size
        for (scope, instrument, side), size in outstanding.items():
            opposite = "long" if side == "short" else "short"
            if (scope, instrument, opposite) in outstanding:
                continue
            prices = set()
            for book in books[scope]:
                price = _broker_option_price(book, instrument, side, size, sizes[scope])
                if price is None:
                    break
                prices.add(number(price))
            else:
                if len(prices) == 1:
                    marks.append({"account": scope[0], "broker": scope[1], "instrument_key": instrument.instrument_key,
                                  "fact_id": f"archive:{book['snapshot_id']}:{instrument.instrument_key}",
                                  "price_basis": "broker_book", "balance_boundary": "after_events",
                                  "effective_at_ms": at, "price": str(prices.pop()), "_origin": "supplement"})
    return marks


def _isolate_terminals(row, opened, allocations, period, gaps):
    """A rejected exit cannot establish a position balance or erase an independent exit."""
    reasons = set()
    for terminal in row["terminal_allocations"]:
        reason = gaps.get(terminal["event_id"])
        if reason:
            reasons.add(reason)
            terminal["execution_gap"] = reason
            terminal["option_pnl"] = metric(missing=[*terminal["option_pnl"]["missing_reasons"], reason])
    if not reasons:
        return
    row["terminal_execution_reasons"] = sorted(reasons)
    start = period.effective_start_at_ms
    carried = not period.contains(opened.event_time_ms)
    prior_gap = any(a.close_event_id in gaps and precedes_cutoff(period, a.closed_at_ms, start) for a in allocations)
    # A verified opening mark prices a proved in-window exit per contract.
    # An uncertain earlier release cannot certify the whole position value.
    opening = row["opening_signed_value"]["value"]
    quantity = _remaining(opened, allocations, period, start)
    if prior_gap:
        row["opening_signed_value"] = metric(missing=reasons)
    verified, realized = [], []
    for terminal, allocation in zip(row["terminal_allocations"], allocations, strict=True):
        if terminal.get("execution_gap") or not period.contains(allocation.closed_at_ms):
            continue
        net = terminal["option_pnl"]["value"]
        if net is not None:
            realized.append(number(net))
            if not carried:
                verified.append(number(net))
        # A carried share entered this period at the opening mark. Premium
        # and fees attributed to the prior year must stay in the prior year.
        if (carried and opening is not None and quantity > 0 and allocation.close_fee.basis == FeeBasis.ACTUAL
                and allocation.close_type not in ("cause_pending", "unknown")):
            verified.append(allocation.close_amount_gross - allocation.close_fee.amount
                            - number(opening) * allocation.contracts / quantity)
    for key in ("period_pnl", "period_realized_pnl", "period_net_cashflow", "closing_signed_value",
                "cycle_option_pnl", "remaining_option_pnl"):
        parts = verified if key == "period_pnl" else realized if key == "period_realized_pnl" else []
        partial = {"verified_subtotal": metric(sum(parts), source_n=len(parts))} if parts else {}
        row[key] = metric(missing=[*row[key]["missing_reasons"], *reasons], **partial)


def option_lot_contributions(snapshot, facts, *, projection, period, accounts, broker, ownership, archive_custody=None,
                             terminal_gaps=None):
    endpoint = projection
    opens = {r.event_id: r for r in endpoint.effective_open_events}
    allocations = defaultdict(list)
    for allocation in endpoint.allocations:
        allocations[allocation.target_lot_id].append(allocation)
    marks, rows = evaluation_marks(snapshot, facts), []
    marks.extend(_archived_option_marks(archive_custody, endpoint, allocations, opens, period))
    terminal_cash = {e.event_id: [c for c in cash_facts_for_trade_event(e) if c.fact_kind.startswith("stock_settlement_")]
                     for e in endpoint.effective_cash_events if e.event_type in {"assignment", "exercise"}}
    for lot in endpoint.lots:
        key = lot.contract_key
        if lot.asset_type != "option" or key.account not in accounts or (broker and key.broker != broker):
            continue
        opened = opens[lot.open_event_id]
        sign = Decimal(1) if lot.position_side == "short" else Decimal(-1)
        fee = fee_fact_for_event(opened)
        full_missing, period_missing = [], []
        if not lot.currency:
            full_missing.append("currency_unproven")
            period_missing.append("currency_unproven")
        opening_fee = fee.amount if fee.basis == FeeBasis.ACTUAL else None
        if opening_fee is None:
            full_missing.append("actual_open_fee_missing")
            if period.contains(opened.event_time_ms):
                period_missing.append("actual_open_fee_missing")
        opening_cash = sign * opened.price * opened.multiplier * opened.contracts
        cycle_cash = opening_cash - (opening_fee or 0)
        period_cash = cycle_cash if period.contains(opened.event_time_ms) else Decimal(0)
        realized, realization_gaps, deliveries = Decimal(0), [], {}
        for allocation in allocations[lot.lot_id]:
            close_fee = allocation.close_fee.amount if allocation.close_fee.basis == FeeBasis.ACTUAL else None
            problems = []
            if close_fee is None:
                problems.append("actual_close_fee_missing")
            if allocation.close_type in {"cause_pending", "unknown"}:
                problems.append("terminal_cause_unverified")
            if allocation.close_type in {"assignment", "exercise"}:
                delivery = terminal_cash.get(allocation.close_event_id, [])
                deliveries[allocation.close_event_id] = len(delivery) == 2 and all(
                    c.amount is not None and c.currency == lot.currency for c in delivery)
                if allocation.close_amount_gross:
                    problems.append("physical_settlement_option_cash_invalid")
            cash = allocation.close_amount_gross - (close_fee or 0)
            cycle_cash += cash
            full_missing.extend(problems)
            if period.contains(allocation.closed_at_ms):
                period_cash += cash
                period_missing.extend(problems)
                if allocation.realized_pnl_net is None:
                    realization_gaps.append("actual_cycle_fee_missing")
                else:
                    realized += allocation.realized_pnl_net
        values, at_missing = [], []
        for at in (period.effective_start_at_ms, period.effective_end_exclusive_at_ms):
            quantity = _remaining(opened, allocations[lot.lot_id], period, at)
            if quantity <= 0:
                values.append(Decimal(0))
                at_missing.append([])
            else:
                if not lot.currency:
                    values.append(Decimal(0))
                    at_missing.append(["currency_unproven"])
                    continue
                instrument = OptionInstrumentKey.from_contract_key(key, currency=lot.currency, multiplier=lot.multiplier)
                price = strict_price(marks, instrument_key=instrument.instrument_key, at_ms=at,
                                     account=key.account, broker=key.broker,
                                     balance_boundary=getattr(period, "balance_boundary", "before_events"))
                values.append(-sign * quantity * lot.multiplier * number(price["value"]) if price["value"] is not None else Decimal(0))
                at_missing.append(price["missing_reasons"])
        # The roll chain needs the unresolved share only. Subtract the ledger's
        # actual allocations, including their rounding, not the closed P&L.
        remaining = metric(status="not_applicable")
        if lot.contracts_open:
            allocated = allocations[lot.lot_id]
            open_problems = list(at_missing[1])
            if opening_fee is None or any(a.allocated_open_fee.amount is None for a in allocated):
                open_problems.append("actual_open_fee_missing")
            unallocated = opening_cash - (opening_fee or 0) - sum(
                a.open_amount_gross - (a.allocated_open_fee.amount or 0) for a in allocated)
            remaining = metric(unallocated + values[1], missing=open_problems)
        active = lot.contracts_open > 0 or period.contains(opened.event_time_ms) or any(
            period.contains(a.closed_at_ms) for a in allocations[lot.lot_id])
        rows.append({"lot_id": lot.lot_id, "open_event_id": lot.open_event_id, "account": key.account,
                     "broker": key.broker, "symbol": key.underlying_symbol, "currency": lot.currency,
                     **ownership[opened.event_id], "option_type": key.option_type, "period_active": active,
                     "position_side": lot.position_side, "multiplier": str(lot.multiplier), "strike": str(key.strike),
                     "expiration_ymd": key.expiration_ymd,
                     "delivery_events": deliveries,
                     "period_realized_pnl": metric(realized, missing=period_missing + realization_gaps),
                     "opened_at_ms": lot.opened_at_ms, "closed_at_ms": max((a.closed_at_ms for a in allocations[lot.lot_id]), default=None),
                     "contracts_open": lot.contracts_open, "contracts_opened": lot.contracts_opened,
                     "period_pnl": metric(period_cash + values[1] - values[0], missing=period_missing + at_missing[0] + at_missing[1]),
                     "period_net_cashflow": metric(period_cash, missing=[r for r in period_missing if r != "terminal_cause_unverified"]),
                     "opening_signed_value": metric(values[0], missing=at_missing[0]),
                     "closing_signed_value": metric(values[1], missing=at_missing[1]),
                     "cycle_option_pnl": metric(cycle_cash + values[1], missing=full_missing + at_missing[1]),
                     "remaining_option_pnl": remaining,
                     "option_closed": lot.contracts_open == 0,
                     "assigned": any(a.close_type in {"assignment", "exercise"} for a in allocations[lot.lot_id]),
                     "terminal_allocations": [{"event_id": a.close_event_id, "allocation_id": a.allocation_id,
                                               "contracts": a.contracts, "kind": a.close_type,
                                               "option_pnl": metric(a.realized_pnl_net, missing=
                                                   (("terminal_cause_unverified",) if a.close_type in {"cause_pending", "unknown"} else ())
                                                   + (() if a.realized_pnl_net is not None else ("actual_cycle_fee_missing",))),
                                               "closed_at_ms": a.closed_at_ms} for a in allocations[lot.lot_id]]})
        if terminal_gaps:
            _isolate_terminals(rows[-1], opened, allocations[lot.lot_id], period, terminal_gaps)
    return rows


def aggregate_option_period(lots, *, diagnostics=()):
    if diagnostics:
        return {"by_currency": {}, "coverage": metric(missing=("effective_trade_projection_conflict",)),
                "semantics": "period_cash_plus_signed_market_value_change", "diagnostics": list(diagnostics)}
    if any(not lot["currency"] for lot in lots):
        return {"by_currency": {}, "coverage": metric(missing=("currency_unproven",)),
                "semantics": "period_cash_plus_signed_market_value_change", "diagnostics": []}
    groups = defaultdict(list)
    for lot in lots:
        groups[lot["currency"]].append(lot)
    result = {}
    for currency, rows in sorted(groups.items()):
        def total(key):
            return None if any(r[key]["value"] is None for r in rows) else str(sum((number(r[key]["value"]) for r in rows), Decimal(0)))
        result[currency] = metric(number(total("period_pnl")) if total("period_pnl") is not None else None,
            missing=[reason for r in rows for reason in r["period_pnl"]["missing_reasons"]],
            net_cashflow=total("period_net_cashflow"), opening_signed_value=total("opening_signed_value"),
            closing_signed_value=total("closing_signed_value"))
    return {"by_currency": result, "coverage": metric(len(result)),
            "semantics": "period_cash_plus_signed_market_value_change", "diagnostics": []}
