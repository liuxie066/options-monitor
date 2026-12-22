"""A supplementary allocation statement is atomic and specific to one REAL account."""
from collections import defaultdict

from domain.domain.option_position_identity import normalize_account, normalize_broker, normalize_currency
from domain.domain.performance.evaluation import has_evidence_refs, number
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_decisions import event_physical_ref, source_physical_ref


class PoolGap(ValueError):
    """Economic evidence cannot support one part of the allocation calculation."""


def require(ok, reason):
    if not ok:
        raise PoolGap(reason)


def identifier(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def items(rows, reason):
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), reason)
    return rows


def amount(row, key, reason):
    try:
        return number(row.get(key))
    except ValueError as exc:
        raise PoolGap(reason) from exc


def boundary(period):
    return getattr(period, "balance_boundary", "before_events")


def baseline_deliverable_shares(book, calls, allocations):
    """Only an evidenced lock basis lets a sale balance enter CC coverage."""
    require(has_evidence_refs(book) and not book.get("withdrawn") and not book.get("revoked")
            and book.get("environment", "REAL") == "REAL", "pool_source_unverified")
    deliverable = number(book.get("can_sell_qty"))
    require(type(book.get("can_sell_excludes_locked")) is bool and deliverable >= 0,
            "pool_deliverable_basis_unverified")
    if book["can_sell_excludes_locked"] and calls:
        restored = sum(number(r["shares"]) for r in allocations)
        require(book.get("locked_deliverable_verified") is True and number(book["locked_deliverable"]) == restored,
                "pool_dedicated_lock_unverified")
        deliverable += restored
    return deliverable


def _matches(row, period):
    return (row.get("start_at_ms") == period.effective_start_at_ms
            and row.get("end_at_ms") == period.effective_end_exclusive_at_ms
            and row.get("balance_boundary") == boundary(period))


class Statements:
    """Select whole revisions before reading any child. Identical retransmissions collapse."""

    def __init__(self, histories, refs, period, accounts, broker):
        self.period, self.refs = period, refs
        self.members = defaultdict(set)
        self.versions = defaultdict(list)
        self.ids = defaultdict(set)
        for row in histories:
            identity = row.get("statement_id")
            if identifier(identity):
                self.versions[identity].append(row)
            account, venue, currency = scope = scope_of(row)
            if account in accounts and (not broker or venue == broker) and _matches(row, period):
                self.members[currency].add(scope[:2])
                self.ids[scope].add(identity if identifier(identity) else None)

    def read(self, scope):
        ids = self.ids.get(scope)
        require(ids, "pool_history_missing")
        require(len(ids) == 1 and None not in ids, "pool_history_conflict")
        return self._current(scope, next(iter(ids)))

    def contradicts_exclusion(self, scope):
        """Only current, positively evidenced funds can defeat a separate exclusion."""
        for identity in self.ids[scope]:
            if identity is None:
                continue
            try:
                statement = self._current(scope, identity)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue
            if statement.has_funding():
                return True
        return False

    def _current(self, scope, identity):
        versions = self.versions[identity]
        require(all(type(r.get("revision")) is int and r["revision"] > 0 for r in versions), "pool_revision_unverified")
        revision = max(r["revision"] for r in versions)
        current = [r for r in versions if r["revision"] == revision]
        row = current[0]
        require(all(r == row for r in current), "pool_history_conflict")
        require(row.get("status") == "verified" and not row.get("withdrawn") and not row.get("revoked"),
                "pool_history_withdrawn_or_unverified")
        require(scope_of(row) == scope and _matches(row, self.period)
                and type(row["start_at_ms"]) is int and type(row["end_at_ms"]) is int,
                "pool_history_scope_mismatch")
        ref = self.refs.get(scope)
        require(ref and scope[1] == normalize_broker("futu") and row.get("physical_account_ref") == ref
                and row.get("environment") == "REAL", "pool_physical_account_unverified")
        require(row.get("strategy_scope") == "overall_option_strategy" and row.get("cash_scope") == "allocated"
                and has_evidence_refs(row), "pool_allocation_unverified")
        coverage = row.get("complete_for")
        for section in ("cash", "movements", "monitoring", "stock_positions", "strategy_ledger"):
            require(isinstance(coverage, list) and section in coverage, f"pool_{section}_coverage_missing")
        return Statement(row, scope, self.period, ref)


class Statement:
    def __init__(self, raw, scope, period, ref):
        self.raw, self.scope, self.period, self.ref = raw, scope, period, ref
        self.balances = defaultdict(list)
        self.events = {}
        for r in items(raw.get("balances"), "pool_balances_unverified"):
            require(type(r.get("at_ms")) is int, "pool_balance_time_unverified")
            self.balances[r["at_ms"]].append(r)
        for r in items(raw.get("events"), "pool_movements_coverage_missing"):
            self.proof(r)
            source = r.get("source_id")
            require(identifier(source) and self.events.setdefault(source, r) == r, "pool_source_conflict")
            require(type(r.get("at_ms")) is int and r["at_ms"] > 0, "pool_flow_time_unverified")
            require(r.get("kind") in ("transfer", "monitor", "active_fill"), "pool_movement_unverified")

    def has_funding(self):
        # The absence of an amount is never an exclusion. This check runs
        # only for members already excluded by independent scope evidence.
        for at in self.balances:
            if not self.period.effective_start_at_ms <= at <= self.period.effective_end_exclusive_at_ms:
                continue
            try:
                row = self.balance(at)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue
            # These are independent signs of allocation, not amounts to
            # combine. A missing cash component only prevents valuation.
            for field in ("allocated_equity", "cash_total", "available_cash", "frozen_cash", "net_unsettled"):
                try:
                    if field in row and number(row[field]):
                        return True
                except ValueError:
                    continue
            positions = row.get("active_positions")
            if not isinstance(positions, list):
                continue
            for position in positions:
                if not isinstance(position, dict):
                    continue
                try:
                    self.check_scope(position)
                    if number(position.get("pool_shares")) > 0:
                        return True
                except (ValueError, TypeError, ArithmeticError):
                    continue
        for row in self.events.values():
            try:
                if row["kind"] == "active_fill":
                    if self.period.contains(row["cash_at_ms"]) and number(row["pool_cash"]):
                        return True
                    if self.period.contains(row["at_ms"]) and number(row["in_pool_shares"]) > 0:
                        return True
                elif self.period.contains(row["at_ms"]):
                    if row["kind"] == "transfer" and number(row["net_amount"]):
                        return True
                    if row["kind"] == "monitor" and row.get("exits"):
                        return True
            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue
        return False

    def proof(self, row):
        require(has_evidence_refs(row), "pool_source_unverified")
        self.check_scope(row)

    def check_scope(self, row, *, price=False):
        account, broker, currency = self.scope
        require(not row.get("withdrawn") and not row.get("revoked"), "pool_history_withdrawn_or_unverified")
        require(normalize_account(row.get("account", account)) == account
                and normalize_broker(row.get("broker", broker)) == broker
                and normalize_currency(row.get("currency", currency)) == currency
                and row.get("environment", "REAL") == "REAL"
                and row.get("physical_account_ref", self.ref) == self.ref
                and row.get("strategy_scope", "overall_option_strategy") == "overall_option_strategy"
                and (row.get("balance_boundary", boundary(self.period)) == boundary(self.period)
                     or price and row.get("balance_boundary") == "both"),
                "pool_history_scope_mismatch")

    def check_source(self, row):
        """Check the source actually underlying a projected amount, including its native account."""
        self.check_scope(row)
        try:
            ref = source_physical_ref(row, *self.scope[:2], execution=row.get("execution_input"))
        except ValueError as exc:
            raise PoolGap("pool_physical_account_unverified") from exc
        require(ref is None or ref == self.ref, "pool_physical_account_unverified")

    def check_event(self, event):
        try:
            ref = event_physical_ref(event, event.raw_payload.get("execution_input"))
        except ValueError as exc:
            raise PoolGap("pool_physical_account_unverified") from exc
        require(ref is None or ref == self.ref, "pool_physical_account_unverified")

    def balance(self, at):
        rows = self.balances.get(at)
        require(rows, "pool_balance_at_cutoff_missing")
        row = rows[0]
        require(all(r == row for r in rows), "pool_balance_conflict")
        self.proof(row)
        require(row.get("cash_scope", "allocated") == "allocated", "pool_allocation_unverified")
        return row


def cash_parts(row):
    """A total is an alternative to, or a cross-check on, the disjoint books."""
    detail = "available_cash" in row or "frozen_cash" in row
    total = None
    if "cash_total" in row:
        require(row.get("total_includes_frozen") is True, "pool_cash_basis_unverified")
        total = amount(row, "cash_total", "pool_cash_unverified")
    if detail:
        require(row.get("available_cash_excludes_frozen") is True, "pool_cash_basis_unverified")
        free = amount(row, "available_cash", "pool_cash_unverified")
        frozen = amount(row, "frozen_cash", "pool_frozen_unverified")
        require(frozen >= 0 and (total is None or total == free + frozen), "pool_cash_components_conflict")
        total = free + frozen
    require(total is not None, "pool_cash_unverified")
    require(row.get("unsettled_disjoint") is True, "pool_unsettled_overlap_unverified")
    return total, amount(row, "net_unsettled", "pool_unsettled_unverified")
