"""Verify allocated shares against effective stock fills and actual physical deliveries."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.ledger.events import lot_id_for_open_event
from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.performance.evaluation import number
from domain.domain.performance.evaluation_window import precedes_cutoff
from domain.domain.performance.models import StockInstrumentKey
from domain.domain.trade_contract_identity import canonical_contract_symbol, stock_settlement_side
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_custody import book_mark_candidates
from src.application.performance.evaluation_pool_contract import (
    PoolGap, amount, boundary, identifier, items, require,
)
from src.application.performance.evaluation_sources import strict_price


@dataclass(frozen=True)
class Fill:
    at: int
    lot: str
    symbol: str
    side: str
    shares: Decimal
    price: Decimal
    fee: Decimal


def _symbol(row):
    require(identifier(row.get("symbol")), "pool_stock_identity_unverified")
    symbol = canonical_contract_symbol(row["symbol"])
    require(symbol, "pool_stock_identity_unverified")
    return symbol


def _fill(event):
    fee = fee_fact_for_event(event)
    require(fee.basis == FeeBasis.ACTUAL and fee.amount is not None, "pool_actual_stock_fee_missing")
    return Fill(event.event_time_ms, lot_id_for_open_event(event) if event.is_open else event.target_lot_id,
                event.contract_key.underlying_symbol, event.side, event.contracts, event.price, fee.amount)


def _delivered(event, target, delivery):
    at = delivery.released_at_ms.get(event.event_id)
    require(at and event.event_id not in delivery.release_uncertain_from_ms, "pool_delivery_time_unverified")
    receipt = delivery.settlements[event.event_id]
    cash = [c for c in cash_facts_for_trade_event(event) if c.fact_kind.startswith("stock_settlement_")]
    require(len(cash) == 2 and all(c.amount is not None and c.currency == event.currency for c in cash),
            "pool_delivery_cash_unverified")
    shares, price = number(receipt["shares"]), number(receipt["price"])
    require(cash[0].amount == shares * price, "pool_delivery_cash_unverified")
    return Fill(at, target, event.contract_key.underlying_symbol, "sell", shares, price, -cash[1].amount)


def _active_fills(stmt, events, terminals, delivery, assigned):
    """One effective sale may be represented both as stock and as an option receipt."""
    period = stmt.period
    native = {e.event_id: e for e in events}
    symbols = {}
    start = period.effective_start_at_ms
    opening = defaultdict(Decimal)
    active = {}
    referenced = {r.get("source_event_id") for r in stmt.events.values() if r["kind"] == "active_fill"}
    for event in events:
        stmt.check_event(event)
        if event.is_open:
            lot = lot_id_for_open_event(event)
            require(lot and event.side == "buy" and event.raw_payload.get("acquisition_method") == "active_buy",
                    "pool_active_origin_unverified")
            symbols[lot] = event.contract_key.underlying_symbol
        else:
            lot = event.target_lot_id
            require(event.event_type == "close" and event.side == "sell" and lot in symbols
                    and event.contract_key.underlying_symbol == symbols[lot], "pool_stock_allocation_unverified")
        prior = precedes_cutoff(period, event.event_time_ms, start)
        if prior:
            opening[lot] += event.contracts if event.is_open else -event.contracts
        if not prior or event.event_id in referenced:
            active[event.event_id] = _fill(event)
    linked = {}
    for row in stmt.events.values():
        if row["kind"] == "active_fill" and "delivery_event_id" in row:
            identity = row["delivery_event_id"]
            require(identifier(identity) and identity not in linked, "pool_delivery_overlap")
            linked[identity] = row
    reflected = {r["stock_event_id"] for r in assigned["sales"] if scope_of(r) == stmt.scope}
    require(not symbols.keys() & {r["stock_lot_id"] for r in assigned["lots"] if scope_of(r) == stmt.scope},
            "pool_inventory_overlap")
    for event in terminals:
        identity = event.event_id
        receipt = delivery.settlements.get(identity)
        key = event.contract_key
        if stock_settlement_side(event.event_type, key.option_type, event.position_side) != "sell":
            continue
        # A rejected disposition is not proof that all the shares were
        # retained, even if the option itself closed before this window.
        if not receipt:
            require(key.underlying_symbol not in symbols.values(), "pool_delivery_allocation_unverified")
            continue
        if identity in reflected:
            require(receipt.get("target_stock_lot_id") not in symbols, "pool_inventory_overlap")
            continue
        at = delivery.released_at_ms.get(identity)
        if at and not precedes_cutoff(period, at, period.effective_end_exclusive_at_ms):
            continue
        if event.contract_key.underlying_symbol not in symbols.values():
            continue
        target = receipt.get("target_stock_lot_id")
        require(target in symbols and identity in linked, "pool_delivery_allocation_unverified")
        stmt.check_event(event)
        fill = _delivered(event, target, delivery)
        proof = linked.pop(identity)
        source = proof.get("source_event_id")
        require(identifier(source) and fill.symbol == symbols[target], "pool_delivery_allocation_unverified")
        if source in native:
            require(_fill(native[source]) == fill, "pool_delivery_overlap")
        else:
            require(source == identity, "pool_delivery_allocation_unverified")
            # A second representation of the same sale requires an explicit
            # link to the native fill. Never subtract an ambiguous copy.
            require(not any(e.event_time_ms == fill.at and e.target_lot_id == target
                            and e.contracts == fill.shares and e.price == fill.price for e in events),
                    "pool_delivery_overlap")
            if precedes_cutoff(period, fill.at, start):
                opening[target] -= fill.shares
        active[source] = fill
    require(not linked, "pool_delivery_allocation_unverified")
    return symbols, {lot: n for lot, n in opening.items() if n}, active


def _inventory(stmt, balance, symbols):
    physical, pooled = {}, {}
    for row in items(balance.get("active_positions"), "pool_active_inventory_missing"):
        stmt.check_scope(row)
        lot = row.get("stock_lot_id")
        require(identifier(lot) and lot not in physical and symbols.get(lot) == _symbol(row),
                "pool_active_inventory_conflict")
        physical[lot] = number(row["shares"])
        pooled[lot] = number(row["pool_shares"])
        require(0 <= pooled[lot] <= physical[lot] and physical[lot] > 0, "pool_active_inventory_conflict")
    return physical, pooled


def _verify_payment(row, fill, internal):
    """Only the confirmed cash portion of an outside fill crosses the boundary."""
    require(0 <= internal <= fill.shares and fill.shares > 0 and fill.price >= 0
            and row.get("stock_lot_id") == fill.lot and _symbol(row) == fill.symbol
            and row.get("side") == fill.side and number(row["shares"]) == fill.shares
            and row["at_ms"] == fill.at, "pool_stock_allocation_unverified")
    at = row.get("cash_at_ms")
    require(type(at) is int and at >= fill.at, "pool_flow_time_unverified")
    net = amount(row, "pool_cash", "pool_cash_movement_unverified")
    signed = -fill.price if fill.side == "buy" else fill.price
    total = signed * fill.shares - fill.fee
    if internal == fill.shares:
        inside = total
    elif not internal:
        inside = Decimal(0)
    else:
        fee = amount(row, "internal_fee", "pool_split_fee_unverified")
        require(0 <= fee <= fill.fee, "pool_split_fee_unverified")
        inside = signed * internal - fee
    require(min(inside, total) <= net <= max(inside, total), "pool_cash_movement_mismatch")
    return at, inside, net - inside


class ActiveBook:
    """The event list is only a proof of pool membership, never another trade source."""

    def __init__(self, stmt, *, events, terminals, assigned, delivery, marks, custody):
        self.stmt, self.period = stmt, stmt.period
        self.marks, self.custody = defaultdict(list), custody
        for row in marks:
            if isinstance(row.get("instrument_key"), str):
                self.marks[row["instrument_key"]].append(row)
        self.assigned = [s for s in assigned["lots"] if scope_of(s) == stmt.scope]
        self.sales = [s for s in assigned["sales"] if scope_of(s) == stmt.scope]
        self.symbols, physical, fills = _active_fills(stmt, events, terminals, delivery, assigned)
        start = self.period.effective_start_at_ms
        initial, pooled = _inventory(stmt, stmt.balance(start), self.symbols)
        require(initial == physical, "pool_active_inventory_conflict")
        self.enabled, effective_from = {}, {}
        for row in items(stmt.raw.get("monitors"), "pool_monitor_history_missing"):
            stmt.proof(row)
            symbol = _symbol(row)
            at = row.get("effective_from_ms")
            require(type(at) is int and at > 0 and precedes_cutoff(self.period, at, start)
                    and type(row.get("enabled")) is bool and symbol not in self.enabled, "pool_monitor_history_unverified")
            self.enabled[symbol] = row["enabled"]
            effective_from[symbol] = at
        # Only lots held before shutdown can have been retained. Check
        # against the original opening, even if its cash settled earlier
        # or a later sale has removed the lot from opening inventory.
        outside_lots = set()
        for event in events:
            if event.is_open and precedes_cutoff(self.period, event.event_time_ms, start):
                symbol = event.contract_key.underlying_symbol
                if self.enabled.get(symbol) is False and event.event_time_ms >= effective_from[symbol]:
                    outside_lots.add(lot_id_for_open_event(event))
        for lot, n in physical.items():
            symbol = self.symbols[lot]
            require(symbol in self.enabled, "pool_monitor_history_missing")
            require(not self.enabled[symbol] or n == pooled[lot], "pool_monitored_shares_incomplete")
            require(lot not in outside_lots or not pooled[lot], "pool_active_inventory_conflict")
        self.states = []
        self.initial = physical.copy(), pooled.copy()
        self.movements = []
        self.conversions = []
        self.flows = defaultdict(Decimal)
        self.batches = {}
        steps = defaultdict(list)
        for row in stmt.events.values():
            at = row["at_ms"]
            if row["kind"] == "active_fill":
                fill = fills.pop(row.get("source_event_id"), None)
                require(fill, "pool_stock_source_unverified")
                if precedes_cutoff(self.period, at, start):
                    # The stock is already in opening inventory. Recheck the
                    # original membership without applying the fill again.
                    internal = amount(row, "in_pool_shares", "pool_stock_allocation_unverified")
                    cash_at, inside, outside = _verify_payment(row, fill, internal)
                    if precedes_cutoff(self.period, cash_at, start):
                        require(row.get("delivery_event_id"), "pool_cash_time_outside_window")
                        continue
                    require(fill.symbol in effective_from, "pool_monitor_history_missing")
                    require(effective_from[fill.symbol] < fill.at, "pool_monitor_history_unverified")
                    self._check_membership(fill, internal)
                    require(fill.lot not in outside_lots or not internal, "pool_stock_allocation_unverified")
                    self._payment(row, fill, cash_at, inside, outside)
                    continue
            else:
                fill = None
            require(self.period.contains(at), "pool_flow_outside_window")
            steps[at].append((row, fill))
        require(not fills, "pool_stock_payment_missing")
        for at, group in sorted(steps.items()):
            changed = set()
            for row, fill in group:
                if row["kind"] == "transfer":
                    require(row.get("transfer_type") == "external_cash" and "source_event_id" not in row,
                            "pool_transfer_source_unverified")
                    cash = amount(row, "net_amount", "pool_cash_movement_unverified")
                    require(cash != 0, "pool_transfer_source_unverified")
                    self._move(row, at, "transfer", cash)
                    continue
                symbol = _symbol(row)
                require(symbol in self.enabled, "pool_monitor_history_missing")
                if any(r["kind"] == "monitor" and _symbol(r) == symbol for r, _ in group):
                    require(symbol not in changed, "pool_simultaneous_membership_unverified")
                changed.add(symbol)
                if fill:
                    self._trade(row, fill, physical, pooled)
                else:
                    self._switch(row, symbol, physical, pooled)
            self.states.append((at, physical.copy(), pooled.copy()))

    def _move(self, row, at, kind, external, *, internal=0, **details):
        if external:
            token = row.get("batch_id")
            if at in self.batches:
                require(identifier(token) and token == self.batches[at], "pool_simultaneous_flow_unverified")
            self.batches[at] = token
            self.flows[at] += external
        self.movements.append({"at_ms": at, "movement": kind, "net_flow": external,
                               "internal_cash": internal, **details})

    def _check_membership(self, fill, internal):
        # Monitoring covers all shares. After it stops, a sale can still
        # include specifically retained shares, but a new buy cannot.
        if self.enabled[fill.symbol]:
            require(internal == fill.shares, "pool_stock_allocation_unverified")
        elif fill.side == "buy":
            require(not internal, "pool_stock_allocation_unverified")

    def _trade(self, row, fill, physical, pooled):
        lot, n = fill.lot, fill.shares
        internal = amount(row, "in_pool_shares", "pool_stock_allocation_unverified")
        cash_at, inside, outside = _verify_payment(row, fill, internal)
        self._check_membership(fill, internal)
        if fill.side == "buy":
            require(lot not in physical, "pool_stock_allocation_unverified")
            physical[lot], pooled[lot] = n, internal
        else:
            require(lot in physical and internal <= pooled[lot] and n - internal <= physical[lot] - pooled[lot],
                    "pool_stock_allocation_unverified")
            physical[lot] -= n
            pooled[lot] -= internal
            if physical[lot] == 0:
                del physical[lot], pooled[lot]
        self._payment(row, fill, cash_at, inside, outside)

    def _payment(self, row, fill, cash_at, inside, outside):
        # A sale may precede both boundaries while its cash follows both.
        # In that window it supplies only an outstanding receivable.
        if inside:
            self.conversions.append((fill.at, cash_at, inside, bool(outside and cash_at == fill.at)))
        if self.period.contains(cash_at):
            self._move(row, cash_at, "active_" + fill.side, outside, internal=inside, trade_at_ms=fill.at,
                       symbol=fill.symbol, shares=fill.shares, in_pool_shares=number(row["in_pool_shares"]))

    def check_unsettled(self, at, net):
        # A bridge of changes alone cannot detect the same omitted asset at
        # both ends. Verify the signed pending sum without adding it twice.
        pending = [value for trade, cash, value, _ in self.conversions
                   if precedes_cutoff(self.period, trade, at) and not precedes_cutoff(self.period, cash, at)]
        if pending:
            require(sum(pending) == net, "pool_equity_bridge_mismatch")

    def _switch(self, row, symbol, physical, pooled):
        enabled = row.get("enabled")
        require(type(enabled) is bool and enabled != self.enabled[symbol], "pool_monitor_history_unverified")
        self.enabled[symbol] = enabled
        changed = Decimal(0)
        if enabled:
            require(not row.get("exits"), "pool_monitor_allocation_unverified")
            for lot, n in physical.items():
                if self.symbols[lot] == symbol:
                    changed += n - pooled[lot]
                    pooled[lot] = n
        else:
            seen = set()
            for exit_row in items(row.get("exits"), "pool_monitor_allocation_unverified"):
                self.stmt.check_scope(exit_row)
                lot = exit_row.get("stock_lot_id")
                n = number(exit_row["shares"])
                require(lot not in seen and lot in pooled and self.symbols[lot] == symbol
                        and 0 < n <= pooled[lot], "pool_monitor_allocation_unverified")
                seen.add(lot)
                changed -= n
                pooled[lot] -= n
        at = row["at_ms"]
        remaining = sum(n for lot, n in pooled.items() if self.symbols[lot] == symbol)
        value = self._stock_value(symbol, at, physical, changed, offset=remaining - changed) if changed else Decimal(0)
        self._move(row, at, "monitor_on" if enabled else "monitor_off", value, symbol=symbol, shares=changed)

    def held(self, at):
        result = {}
        for stock in self.assigned:
            lot = stock["stock_lot_id"]
            if not precedes_cutoff(self.period, stock["assigned_at_ms"], at):
                continue
            sold = sum(number(s["shares"]) for s in self.sales if s["stock_lot_id"] == lot
                       and precedes_cutoff(self.period, s["event_at"], at))
            shares = number(stock["shares_opened"]) - sold
            if shares:
                result[lot] = (stock["symbol"], shares)
        return result

    def bound_mark(self, instrument, at):
        """Check the actual selected sources, never superseded or out-of-window prices."""
        scope = self.stmt.scope
        key = instrument.instrument_key
        selected = []
        quote = strict_price(self.marks[key], instrument_key=key, at_ms=at, account=scope[0],
                             broker=scope[1], balance_boundary=boundary(self.period), selected_marks=selected)
        for mark in selected:
            self.stmt.check_scope(mark, price=True)
            self.stmt.check_scope(mark["raw"], price=True)
        return quote

    def _stock_value(self, symbol, at, physical, shares, *, offset=0):
        scope = self.stmt.scope
        side = boundary(self.period)
        n = sum(q for k, q in physical.items() if self.symbols[k] == symbol)
        assigned = sum(q for s, q in self.held(at).values() if s == symbol)
        n += assigned
        for row in self.custody.get((scope, "stock"), ()):
            if row["observed_at_ms"] != at or row["balance_boundary"] != side:
                continue
            if row.get("_positions_invalid") or (row.get("_revision_conflict") and symbol in row["by_symbol"]):
                raise PoolGap("pool_stock_price_conflict")
        prices, complete = book_mark_candidates(self.custody, scope, symbol, n, at=at, boundary=side)
        require(len(prices) <= 1, "pool_stock_price_conflict")
        book = prices.pop() if prices else None
        quote = self.bound_mark(StockInstrumentKey(symbol, scope[2]), at)
        if quote["value"] is not None:
            mark = number(quote["value"])
            require(book is None or mark == book.unit_price, "pool_stock_price_conflict")
            require(mark > 0, "pool_active_price_missing")
            if book is None or not book.needs_allocation:
                return shares * mark
        elif quote["missing_reasons"] != ["book_mark_at_cutoff_missing"]:
            raise PoolGap("pool_stock_price_conflict")
        require(complete and book is not None, "pool_active_price_missing")
        # The assigned-stock projection already owns the first shares. A
        # monitor switch adds or removes only the change in the active slice.
        return book.portion(assigned + offset, shares)

    def _check_holdings(self, at, physical):
        """A mark alone cannot overrule a same-cut, complete physical position."""
        books = self.custody.get((self.stmt.scope, "stock"), ())
        if not books:
            return
        required = defaultdict(Decimal)
        for lot, n in physical.items():
            required[self.symbols[lot]] += n
        for symbol, n in self.held(at).values():
            required[symbol] += n
        for row in books:
            if row["observed_at_ms"] != at or row["balance_boundary"] != boundary(self.period):
                continue
            for symbol in required.keys() | self.enabled.keys():
                item = row["by_symbol"].get(symbol, {"total_shares": 0})
                require(item and not row.get("_revision_conflict") and not row.get("_positions_invalid")
                        and number(item["total_shares"]) == required[symbol],
                        "pool_custody_inventory_conflict")
                self.stmt.check_scope(item)

    def inventory_at(self, at, balance):
        state = self.initial
        for stamp, physical, pooled in self.states:
            if not precedes_cutoff(self.period, stamp, at):
                break
            state = physical, pooled
        require(state == _inventory(self.stmt, balance, self.symbols), "pool_active_inventory_conflict")
        physical, pooled = state
        self._check_holdings(at, physical)
        return physical, pooled

    def value(self, at, balance, assigned_symbols):
        physical, pooled = self.inventory_at(at, balance)
        quantities = defaultdict(Decimal)
        for lot, n in pooled.items():
            quantities[self.symbols[lot]] += n
        # Assigned values are already in the strategy projection. Validate the
        # same prices here but multiply only the independently allocated shares.
        for symbol in assigned_symbols:
            if not quantities.get(symbol):
                self._stock_value(symbol, at, physical, 0)
        return sum((self._stock_value(s, at, physical, n) for s, n in quantities.items() if n), Decimal(0))
