"""Apply the same effective strategy sources to period, flow and daily boundaries."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.assigned_stock import assigned_stock_event_time_ms, assigned_stock_sale_allocations
from domain.domain.performance.evaluation import number
from domain.domain.performance.evaluation_income import covers_dividend_window
from domain.domain.performance.evaluation_window import EvaluationWindow, precedes_cutoff
from domain.domain.performance.models import OptionInstrumentKey
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_lots import option_lot_contributions
from src.application.performance.evaluation_pool_contract import PoolGap, boundary, cash_parts, require
from src.application.performance.evaluation_scope import affects, scoped_inventory
from src.application.performance.evaluation_stock_fees import verify_native_sale

ZERO = Decimal(0)


def _outstanding(lot, window, at):
    return precedes_cutoff(window, lot["opened_at_ms"], at) and lot["contracts_opened"] > sum(
        t["contracts"] for t in lot["terminal_allocations"] if precedes_cutoff(window, t["closed_at_ms"], at))


def _used(lot, window):
    """Final open quantity is not the quantity at an earlier flow or day boundary."""
    return (_outstanding(lot, window, window.effective_start_at_ms) or window.contains(lot["opened_at_ms"])
            or any(window.contains(t["closed_at_ms"]) for t in lot["terminal_allocations"]))


def _known(value):
    if value["value"] is None:
        reasons = value["missing_reasons"]
        raise PoolGap(reasons[0] if reasons else "pool_strategy_pnl_incomplete")
    return number(value["value"])


class EconomicSources:
    """One approved population. Only valuations and event inclusion change between slices."""

    def __init__(self, snapshot, facts, period, projection, ownership, options, assigned, delivery, custody,
                 *, use_archive, accounts, broker, issues):
        self.snapshot, self.facts, self.period = snapshot, facts, period
        self.projection, self.ownership = projection, ownership
        self.options, self.assigned, self.delivery = options, assigned, delivery
        self.custody, self.use_archive = custody, use_archive
        self.accounts, self.broker, self.issues = accounts, broker, issues
        self.events = defaultdict(list)
        for event in projection.effective_cash_events:
            self.events[event.contract_key.account, event.contract_key.broker, event.currency].append(event)
        self.slices = {}

    def check_sales(self, stmt, assets):
        """Check the executed parent quantity once and every allocated portion used by the pool."""
        lots = {r["stock_lot_id"] for r in assets.assigned if r["period_active"] and r["attribution"] != "excluded"}
        sales = {r["stock_event_id"]: r for r in assets.sales if r["stock_lot_id"] in lots
                 and r["stock_event_id"] not in self.delivery.settlements}
        if not sales:
            return
        matched = set()
        for row in self.snapshot["assigned_stock_events"]:
            if (row.get("event_type") != "sale" or row.get("account") != stmt.scope[0]
                    or not precedes_cutoff(self.period, assigned_stock_event_time_ms(row),
                                           self.period.effective_end_exclusive_at_ms)):
                continue
            if not any(r.get("stock_event_id") in sales for r in row.get("sale_allocations", [row])):
                continue
            children = [r for r in assigned_stock_sale_allocations(row) if r["stock_event_id"] in sales]
            parent_symbol = sales[children[0]["stock_event_id"]]["symbol"]
            for source in [row, *children] if "sale_allocations" in row else [row]:
                stmt.check_source(source)
                if isinstance(source.get("fee_provenance"), dict):
                    stmt.check_source(source["fee_provenance"])
            try:
                verify_native_sale(row, stmt.ref, stmt.scope[2], parent_symbol)
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                raise PoolGap("pool_physical_account_unverified") from exc
            for child in children:
                identity = child["stock_event_id"]
                require(identity not in matched, "pool_source_conflict")
                matched.add(identity)
        require(matched == sales.keys(), "pool_stock_source_unverified")

    def check_income(self, stmt, entries):
        """Trace only recognized rights, coverage proofs and linked charges, never unrelated account income."""
        start, end = self.period.effective_start_at_ms, self.period.effective_end_exclusive_at_ms
        dividend_lots = {r["stock_lot_id"] for r in entries.values() if r["source_kind"] == "dividend"}
        linked = {(key, r["source_kind"]) for key, r in entries.items()
                  if r["source_kind"] not in ("option", "stock", "dividend")}
        for row in self.facts.get("corporate_actions_and_income", ()):
            if scope_of(row) != stmt.scope:
                continue
            lot, kind = row.get("stock_lot_id"), row.get("kind")
            if kind == "coverage":
                if (dividend_lots and (row.get("all_stock_lots") is True or lot in dividend_lots)
                        and "dividend" in row["covered_kinds"]
                        and covers_dividend_window(row, start, end, boundary(self.period) == "after_events")):
                    stmt.check_source(row)
            elif kind == "dividend_entitlement":
                if lot in dividend_lots and self.period.contains(row["at_ms"]):
                    stmt.check_source(row)
            elif (isinstance(row.get("fact_id"), str) and isinstance(kind, str)
                  and (row["fact_id"].strip(), kind) in linked):
                stmt.check_source(row)

    def _period_rows(self, window):
        bounds = window.effective_start_at_ms, window.effective_end_exclusive_at_ms
        if bounds not in self.slices:
            if bounds == (self.period.effective_start_at_ms, self.period.effective_end_exclusive_at_ms):
                options, assigned = self.options, self.assigned
            else:
                options = option_lot_contributions(self.snapshot, self.facts, projection=self.projection, period=window,
                    accounts=self.accounts, broker=self.broker, ownership=self.ownership,
                    archive_custody=self.custody if self.use_archive else None)
                assigned = scoped_inventory(self.snapshot, self.facts, period=window, accounts=self.accounts,
                    broker=self.broker, custody=self.custody, delivery=self.delivery) if self.assigned["lots"] else self.assigned
            self.slices[bounds] = (
                {(scope_of(r), "option:" + r["lot_id"]): r for r in options if _used(r, window)},
                {(scope_of(r), r["stock_lot_id"]): r for r in assigned["lots"]},
                assigned["issues"])
        return self.slices[bounds]

    def sample(self, scope, entries, window):
        options, stocks, issues = self._period_rows(window)
        require(not affects(scope, issues), "assigned_stock_projection_unverified")
        values = {}
        opening, closing = [ZERO, ZERO], [ZERO, ZERO]
        for identity, row in entries.items():
            kind = row["source_kind"]
            if kind == "option":
                lot = options.get((scope, identity))
                if lot is None:
                    continue
                values[identity] = _known(lot["period_pnl"])
                index = 0
            elif kind in ("stock", "dividend"):
                lot = stocks.get((scope, row["stock_lot_id"]))
                if lot is None:
                    require(not precedes_cutoff(window, row["assigned_at_ms"], window.effective_end_exclusive_at_ms),
                            "pool_inventory_projection_missing")
                    continue
                if not lot["period_active"]:
                    continue
                if kind == "dividend":
                    values[identity] = _known(lot["period_income_pnl"])
                    continue
                values[identity] = _known(lot["period_stock_pnl"])
                index = 1
            else:
                require(type(row.get("at_ms")) is int, "pool_income_time_missing")
                if window.contains(row["at_ms"]):
                    values[identity] = _known(row["value"])
                continue
            opening[index] += _known(lot["opening_signed_value"])
            closing[index] += _known(lot["closing_signed_value"])
        return values, opening, closing


class PoolAccount:
    def __init__(self, stmt, sources, assets, entries):
        self.stmt, self.sources, self.assets = stmt, sources, assets
        self.entries = {}
        require(not affects(stmt.scope, sources.issues), "effective_trade_projection_conflict")
        for row in entries:
            if row["attribution"] == "excluded" or scope_of(row) != stmt.scope:
                continue
            require(row["attribution"] == "verified", "strategy_ownership_pending")
            _known(row["value"])
            require(row["fact_id"] not in self.entries, "pool_source_conflict")
            self.entries[row["fact_id"]] = row
        sources.check_income(stmt, self.entries)
        self.expected = {key: _known(r["value"]) for key, r in self.entries.items()}
        self.balances = {}

    def verify_flow_order(self, cuts):
        # A before-events balance supports allocating the flow before the
        # coincident trade. An after-events balance supports the reverse.
        # Without evidence of that order the divisor itself is ambiguous.
        stamps = set()
        dividends = set()
        for row in self.entries.values():
            stamps.update((row.get("opened_at_ms"), row.get("assigned_at_ms"), row.get("at_ms")))
            stamps.update(t["closed_at_ms"] for t in row.get("terminals", ()))
            stamps.update(s["event_at"] for s in row.get("sales", ()))
            if row["source_kind"] == "dividend":
                dividends.add(row["stock_lot_id"])
        for row in self.sources.facts.get("corporate_actions_and_income", ()):
            if (row.get("kind") == "dividend_entitlement" and scope_of(row) == self.stmt.scope
                    and row.get("stock_lot_id") in dividends):
                stamps.add(row["at_ms"])
        stamps.update(at for at, _, _, same_payment in self.assets.conversions if not same_payment)
        wanted = "before_other_events" if boundary(self.stmt.period) == "before_events" else "after_other_events"
        for at in cuts & stamps:
            require(self.stmt.balance(at).get("flow_order") == wanted, "pool_simultaneous_flow_order_unverified")

    def _balance(self, at, securities):
        if at in self.balances:
            result = self.balances[at]
            require([result["option_value"], result["assigned_value"]] == securities,
                    "pool_cutoff_position_conflict")
            return result
        row = self.stmt.balance(at)
        cash, other = cash_parts(row)
        self.assets.check_unsettled(at, other)
        for lot in self.sources.options:
            if (scope_of(lot) == self.stmt.scope and "option:" + lot["lot_id"] in self.entries
                    and _outstanding(lot, self.stmt.period, at)):
                self.assets.bound_mark(OptionInstrumentKey(lot["symbol"], lot["option_type"], lot["strike"],
                    lot["expiration_ymd"], lot["currency"], lot["multiplier"]), at)
        assigned = {symbol for lot_id, (symbol, _) in self.assets.held(at).items() if "assigned:" + lot_id in self.entries}
        active = self.assets.value(at, row, assigned)
        equity = cash + other + active + sum(securities)
        require("allocated_equity" not in row or number(row["allocated_equity"]) == equity,
                "pool_allocated_equity_conflict")
        self.balances[at] = result = {"at_ms": at, "allocated_cash": cash, "net_unsettled": other,
            "active_value": active, "option_value": securities[0], "assigned_value": securities[1],
            "allocated_equity": equity}
        return result

    def slice(self, window):
        left, right = window.effective_start_at_ms, window.effective_end_exclusive_at_ms
        values, opening, closing = self.sources.sample(self.stmt.scope, self.entries, window)
        start, end = self._balance(left, opening), self._balance(right, closing)
        profit = sum(values.values(), ZERO)
        internal = sum((value for at, _, value, _ in self.assets.conversions if window.contains(at)), ZERO)
        outside = securities = ZERO
        for row in self.assets.movements:
            if window.contains(row["at_ms"]):
                outside += row["net_flow"]
                if row["movement"] in ("monitor_on", "monitor_off"):
                    securities += row["net_flow"]
        excluded = end["active_value"] - start["active_value"] + internal - securities
        principal = start["allocated_equity"]
        if boundary(window) == "before_events":
            principal += self.assets.flows.get(left, ZERO)
        require(principal > 0, "pool_nonpositive_principal")
        require(end["allocated_equity"] - start["allocated_equity"] - outside - excluded == profit,
                "pool_equity_bridge_mismatch")
        return {"principal": principal, "strategy_pnl": profit, "net_flow": outside,
                "excluded_active_pnl": excluded}, values


def _validate_totals(totals, members):
    for scope, member in members.items():
        require(totals[scope] == member.expected, "pool_strategy_sources_mismatch")


def segments(members, period, days=()):
    """Combine amounts at simultaneous cuts before forming one rate per currency."""
    start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
    flows = {at for m in members.values() for at, value in m.assets.flows.items() if value}
    if flows:
        for member in members.values():
            member.verify_flow_order(flows)
    totals = defaultdict(lambda: defaultdict(Decimal))
    bounds = sorted({start, end, *days, *flows})
    kind = "observation" if boundary(period) == "after_events" else "statement"
    output = []
    for left, right in zip(bounds, bounds[1:]):
        window = EvaluationWindow(kind, left, right)
        combined = defaultdict(Decimal)
        for scope, member in members.items():
            part, sources = member.slice(window)
            for key, amount in sources.items():
                totals[scope][key] += amount
            for key, amount in part.items():
                combined[key] += amount
        rate = combined["strategy_pnl"] / combined["principal"]
        output.append({"start_at_ms": left, "end_at_ms": right, **combined, "segment_return": rate})
    _validate_totals(totals, members)
    return output


def chain(parts):
    """Keep the unrounded Decimal return even for a single tiny gain."""
    result = ZERO
    for part in parts:
        r = part["segment_return"]
        result += (1 + result) * r
    return result
