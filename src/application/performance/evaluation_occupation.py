"""Use physical resource identity and the union of occupied intervals, never sum returns."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from domain.domain.ledger.projection import project_resumable_trade_events, project_trade_events
from domain.domain.performance.evaluation import DAY_MS, metric, number, occupied_capital
from domain.domain.performance.models import StockInstrumentKey
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.ledger.event_codec import import_stored_trade_events
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_capital import contract_delivery_size
from src.application.performance.evaluation_capital_history import occupation
from src.application.performance.evaluation_scope import affects
from src.application.performance.evaluation_sources import evaluation_marks, strict_price


class _Gap(ValueError):
    pass


def _require(condition, reason="strategy_occupation_resource_mismatch"):
    if not condition:
        raise _Gap(reason)


def _open_count(lot, at):
    if lot["opened_at_ms"] > at:
        return 0
    _require(not any(t.get("execution_gap") and t["closed_at_ms"] <= at for t in lot["terminal_allocations"]),
             "execution_allocation_unverified")
    return lot["contracts_opened"] - sum(t["contracts"] for t in lot["terminal_allocations"] if t["closed_at_ms"] <= at)


class StrategyOccupation:
    """Verify each scope once. Each segment serves the total, strategy and symbol views."""
    def __init__(self, snapshot, facts, period, options, assigned, *, accounts, broker, issues):
        self.start, self.end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
        self.facts = facts
        self.marks = evaluation_marks(snapshot, facts)
        self.issues = issues
        self.options, self.stocks, self.sales, self.segments = (defaultdict(list) for _ in range(4))
        self.cache, self.scopes = {}, defaultdict(set)
        self.unresolved_releases = defaultdict(set)
        self.active_stocks = defaultdict(list)
        for lot in options:
            if lot["attribution"] == "excluded":
                continue
            if lot["period_active"]:
                self.options[scope_of(lot)].append(lot)
            elif lot.get("terminal_execution_reasons"):
                # No period entry exists to discover this account. The
                # disputed release affects occupation, not period trade counts.
                account, venue, currency = scope_of(lot)
                for strategy, symbol in ((None, None), (lot["strategy"], None), (None, lot["symbol"])):
                    self.unresolved_releases[currency, strategy, symbol].add((account, venue))
        for stock in assigned["lots"]:
            if stock["period_active"]:
                self.stocks[scope_of(stock)].append(stock)
        for sale in assigned["sales"]:
            self.sales[sale["stock_lot_id"]].append(sale)
        if any(row.get("asset_type") == "stock" for row in snapshot["trade_events"]):
            events, _ = import_stored_trade_events(snapshot["trade_events"])
            for transition in project_resumable_trade_events(events).transitions:
                event = transition.event
                if event.asset_type == "stock" and transition.applied:
                    self.active_stocks[event.contract_key.account, event.contract_key.broker, event.currency].append(event)
        for row in facts.get("cross_broker_asset_snapshots", []):
            if (row.get("kind") != "capital_segment" or row.get("account") not in accounts
                    or (broker and row.get("broker") != broker)):
                continue
            if type(row.get("start_at_ms")) is int and type(row.get("end_exclusive_at_ms")) is int and (
                    row["end_exclusive_at_ms"] <= self.start or row["start_at_ms"] >= self.end):
                continue
            scope = scope_of(row)
            if row not in self.segments[scope]:
                self.segments[scope].append(row)
            # An explicit whole-strategy declaration can attest to a flat
            # interval. The account's asset list alone cannot do that.
            if row.get("strategy_occupation_complete_verified") is True:
                self.scopes[scope[2]].add(scope[:2])

    @property
    def currencies(self):
        return self.scopes.keys()

    def scopes_for(self, currency):
        return self.scopes.get(currency, set())

    def release_scopes(self, currency, *, strategy=None, symbol=None):
        return self.unresolved_releases.get((currency, strategy, symbol), set())

    def _delivery(self, scope, identity):
        scoped = {"settlement_confirmations": [row for row in self.facts.get("settlement_confirmations", [])
                  if all(row.get(k, v) == v for k, v in zip(("account", "broker", "currency"), scope))]}
        try:
            return contract_delivery_size(scoped, identity)
        except (ValueError, TypeError, KeyError) as exc:
            raise _Gap("actual_delivery_terms_missing") from exc

    def _requirements(self, scope, left):
        puts, calls, batches = {}, {}, {}
        for lot in self.options[scope]:
            quantity = _open_count(lot, left)
            if not quantity:
                continue
            owner, identity = lot["strategy"], lot["open_event_id"]
            _require(lot["attribution"] == "verified", "strategy_occupation_ownership_pending")
            _require(owner in {"cc", "csp"}, "composite_capital_resource_unverified")
            size = self._delivery(scope, identity)
            if owner == "csp":
                puts[identity] = (lot["symbol"], quantity, size * quantity * number(lot["strike"]))
            else:
                calls[identity] = (lot["symbol"], size * quantity)
        for stock in self.stocks[scope]:
            if stock["assigned_at_ms"] > left:
                continue
            if stock["attribution"] != "excluded" and stock.get("unresolved_sale_at_ms", self.end) <= left:
                raise _Gap("stock_sale_allocation_unverified")
            key = stock["stock_lot_id"]
            shares = number(stock["shares_opened"]) - sum(number(r["shares"]) for r in self.sales[key] if r["event_at"] <= left)
            if shares > 0 and stock["attribution"] != "excluded":
                _require(stock["attribution"] == "verified" and stock["strategy"] == "csp", "stock_occupation_ownership_pending")
                batches[key] = (stock["symbol"], shares, stock["open_event_id"])
        return puts, calls, batches

    def _derived(self, scope, left, right, puts, calls, batches):
        # Exact positive obligations can prove occupied time. Silence cannot prove flat time.
        _require(puts or calls or batches, "strategy_occupation_history_missing")
        _require(not calls, "cc_occupation_allocation_missing")
        result = {("put", key): (symbol, {"csp": value}, value) for key, (symbol, _, value) in puts.items()}
        for key, (symbol, shares, _) in batches.items():
            instrument = StockInstrumentKey(symbol, scope[2]).instrument_key
            marks = [m for m in self.marks if m.get("instrument_key") == instrument]
            price = strict_price(marks, instrument_key=instrument, at_ms=left, account=scope[0], broker=scope[1],
                                 balance_boundary="after_events", through_ms=right)
            _require(price["value"] is not None, "stock_interval_valuation_missing")
            value = number(price["value"]) * shares
            _require(value > 0, "stock_interval_valuation_missing")
            result["stock", key] = symbol, {"csp": value}, value
        return result

    def _mapped(self, scope, left, row, puts, calls, batches):
        _require(row.get("interval_complete_verified") is True and row.get("strategy_occupation_complete_verified") is True,
                 "strategy_occupation_completeness_unproven")
        physical, _ = occupation(row)
        covered, used_puts, used_stocks, resources = defaultdict(Decimal), set(), set(), {}
        for asset in row["assets"]:
            claims = asset.get("strategy_exposures", [])
            if not claims:
                continue
            symbol = canonical_contract_symbol(asset.get("symbol"))
            value = physical[asset["asset_id"]]
            _require(symbol and value > 0)
            stock_id = asset.get("stock_lot_id")
            if not stock_id:
                _require(len(claims) == 1 and claims[0]["strategy"] == "csp")
                claim = claims[0]
                identity = claim.get("open_event_id")
                _require(identity in puts and identity not in used_puts)
                _require(puts[identity] == (symbol, number(claim.get("contracts")), value)
                         and number(claim["value"]) == value)
                resources["put", identity] = symbol, {"csp": value}, value
                used_puts.add(identity)
                continue
            _require(isinstance(stock_id, str) and ("stock", stock_id) not in resources)
            shares = number(asset["shares"])
            price = number(asset["unit_price"])
            _require(shares > 0 and price > 0 and value == shares * price and asset.get("valuation_verified") is True,
                     "stock_interval_valuation_missing")
            if stock_id not in batches:
                holdings = project_trade_events([e for e in self.active_stocks[scope] if e.event_time_ms <= left])
                _require(not holdings.has_errors and any(l.lot_id == stock_id and l.position_side == "long"
                    and l.contract_key.underlying_symbol == symbol and l.shares_open == shares for l in holdings.lots),
                    "cc_backing_shares_unverified")
            portions = {}
            for claim in claims:
                owner = claim["strategy"]
                portion = number(claim["value"])
                if owner == "csp":
                    _require(batches.get(stock_id) == (symbol, shares, claim.get("open_event_id"))
                             and number(claim["shares"]) == shares and portion == value)
                    used_stocks.add(stock_id)
                elif owner == "cc":
                    allocations = claim.get("allocations", [claim])
                    _require(isinstance(allocations, list) and allocations, "cc_occupation_allocation_missing")
                    ranges, locked = [], Decimal(0)
                    for part in allocations:
                        call = part["open_event_id"]
                        quantity = number(part["shares"])
                        _require(call in calls and calls[call][0] == symbol and 0 < quantity <= shares)
                        _require(len(allocations) == 1 or "share_start" in part, "cc_coverage_intersection_unverified")
                        if "share_start" in part:
                            start = number(part["share_start"])
                            end = start + quantity
                            _require(0 <= start < end <= shares and not any(start < b and end > a for a, b in ranges),
                                     "stock_shares_covered_twice")
                            ranges.append((start, end))
                        covered[call] += quantity
                        locked += quantity
                    _require(locked <= shares and portion == locked * price)
                else:
                    raise _Gap("strategy_occupation_ownership_pending")
                portions[owner] = portion
            # A full assigned-stock holding contains every proven covered subset.
            resources["stock", stock_id] = symbol, portions, value if "csp" in portions else portions["cc"]
        _require(set(puts) == used_puts and set(batches) == used_stocks and dict(covered) == {k: v[1] for k, v in calls.items()},
                 "strategy_occupation_ledger_mismatch")
        return resources

    def _timeline(self, scope):
        _require(not affects(scope, self.issues), "strategy_occupation_source_conflict")
        bounds = {self.start, self.end}
        for lot in self.options[scope]:
            bounds.add(lot["opened_at_ms"])
            bounds.update(t["closed_at_ms"] for t in lot["terminal_allocations"])
        for stock in self.stocks[scope]:
            bounds.add(stock["assigned_at_ms"])
            if stock.get("unresolved_sale_at_ms"):
                bounds.add(stock["unresolved_sale_at_ms"])
            bounds.update(r["event_at"] for r in self.sales[stock["stock_lot_id"]])
        bounds.update(e.event_time_ms for e in self.active_stocks[scope])
        for row in self.segments[scope]:
            start, end = row["start_at_ms"], row["end_exclusive_at_ms"]
            _require(type(start) is int and type(end) is int and start < end, "capital_interval_invalid")
            bounds.update((start, end))
        if self.stocks[scope]:
            for mark in self.marks:
                raw = mark.get("raw") or mark
                for at in (mark.get("effective_at_ms"), raw.get("valid_until_ms") if isinstance(raw, dict) else None):
                    if type(at) is int:
                        bounds.add(at)
        bounds = sorted(x for x in bounds if self.start <= x <= self.end)
        timeline = []
        for left, right in zip(bounds, bounds[1:]):
            rows = [r for r in self.segments[scope] if r["start_at_ms"] <= left < r["end_exclusive_at_ms"]]
            _require(len(rows) <= 1, "capital_interval_gap_or_overlap")
            required = self._requirements(scope, left)
            resources = (self._mapped(scope, left, rows[0], *required) if rows else
                         self._derived(scope, left, right, *required))
            timeline.append((left, right, resources))
        return timeline

    def returns(self, currency, scopes, pnl, *, strategy=None, symbol=None):
        days = str(Decimal(self.end - self.start) / DAY_MS)
        try:
            _require(scopes and currency and strategy != "unattributed", "strategy_occupation_scope_missing")
            _require(scopes.isdisjoint(self.release_scopes(currency, strategy=strategy, symbol=symbol)),
                     "execution_allocation_unverified")
            timelines, bounds = {}, {self.start, self.end}
            for account, broker in sorted(scopes):
                scope = account, broker, currency
                if scope not in self.cache:
                    self.cache[scope] = self._timeline(scope)
                timelines[scope] = iter(self.cache[scope])
                bounds.update(right for _, right, _ in self.cache[scope])
            bounds = sorted(bounds)
            active, segments = {}, []
            for left, right in zip(bounds, bounds[1:]):
                assets = {}
                for scope, timeline in timelines.items():
                    if scope not in active or active[scope][1] == left:
                        active[scope] = next(timeline)
                    for identity, (name, parts, amount) in active[scope][2].items():
                        if not symbol or symbol == name:
                            assets[scope, identity] = parts.get(strategy, 0) if strategy else amount
                segments.append({"start_at_ms": left, "end_exclusive_at_ms": right, "assets": assets})
            return {"elapsed_days": days, **occupied_capital(segments, start=self.start, end=self.end, pnl=pnl)}
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
            reason = str(exc) if isinstance(exc, _Gap) else "strategy_occupation_evidence_invalid"
            unavailable = occupied_capital([], start=self.start, end=self.end, pnl=None)
            return {"elapsed_days": days, **{k: metric(missing=(reason,)) if isinstance(v, dict) else v
                                             for k, v in unavailable.items()}}
