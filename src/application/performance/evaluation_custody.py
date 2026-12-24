"""Account-bound broker observations. Never consult a live portfolio or infer missing prices."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException

from domain.domain.money import quantize_money
from domain.domain.option_position_identity import normalize_broker
from domain.domain.performance.evaluation import has_evidence_refs, number
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.performance.evaluation_attribution import scope_of


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _binding_refs(bindings, all_bindings):
    # Selection narrows the report, never the evidence of a conflicting owner.
    owners = defaultdict(set)
    for binding in all_bindings:
        ref = binding.get("physical_account_ref")
        if _text(ref) and binding.get("environment") == "REAL":
            owners[binding["broker"], binding["currency"], ref].add(binding["account"])
    return {scope: row["physical_account_ref"] for scope, row in bindings.items()
            if not row.get("_binding_conflict") and row.get("environment") == "REAL"
            and has_evidence_refs(row) and _text(row.get("physical_account_ref"))
            and len(owners[scope[1], scope[2], row["physical_account_ref"]]) == 1}


def custody_observations(facts, bindings, period, *, use_archive=False):
    """Select whole revisions before expanding instruments, including corrections that remove a row."""
    refs = _binding_refs(bindings, facts.get("physical_account_bindings", ()))
    grouped = defaultdict(list)
    for row in facts.get("custody_observations", []):
        scope = scope_of(row)
        if scope not in refs or not _text(row.get("snapshot_id")) or row.get("kind") not in ("cash", "stock"):
            continue
        grouped[scope, row["kind"], row["snapshot_id"]].append(row)
    selected = defaultdict(list)
    for (scope, kind, _), rows in grouped.items():
        if any(type(r.get("revision")) is not int or r["revision"] < 1 for r in rows):
            continue
        revision = max(r["revision"] for r in rows)
        latest = [r for r in rows if r["revision"] == revision]
        # Resolve the whole snapshot first. A foreign correction must neither
        # resurrect an earlier revision nor mark this owner's other books disputed.
        current = [r for r in latest if r.get("physical_account_ref") == refs[scope]
                   and r.get("environment") == "REAL" and r.get("source") == "broker_book"]
        if not current:
            continue
        row = current[0]
        if any(r != row for r in latest):
            # Keep only this owner's disputed instants in the sweep. Dropping both
            # versions would turn a second, overlapping observation into proof.
            for disputed in current:
                at = disputed.get("observed_at_ms")
                if (type(at) is not int or not 0 < at <= period.effective_end_exclusive_at_ms
                        or disputed.get("balance_boundary") not in ("before_events", "after_events")):
                    continue
                positions = disputed.get("positions")
                symbols = {canonical_contract_symbol(item["symbol"]): None
                           for item in positions if isinstance(item, dict) and _text(item.get("symbol"))
                           } if isinstance(positions, list) else {}
                selected[scope, kind].append({**disputed, "resource_verified": False, "by_symbol": symbols,
                                              "_revision_conflict": True})
            continue
        at = row.get("observed_at_ms")
        if (row.get("withdrawn") or row.get("revoked")
                or row.get("complete") is not True or not has_evidence_refs(row)
                or type(at) is not int or not 0 < at <= period.effective_end_exclusive_at_ms
                or row.get("balance_boundary") not in ("before_events", "after_events")):
            continue
        if kind == "stock":
            positions = row.get("positions")
            if not isinstance(positions, list):
                continue
            by_symbol = {}
            for item in positions:
                if not isinstance(item, dict) or not _text(item.get("symbol")):
                    continue
                symbol = canonical_contract_symbol(item["symbol"])
                if (symbol in by_symbol or item.get("currency", scope[2]) != scope[2]
                        or item.get("position_side") != "long"
                        or item.get("withdrawn") or item.get("revoked")):
                    by_symbol[symbol] = None
                else:
                    by_symbol[symbol] = item
            # The caller knows how the book was loaded. A v1 evidence file
            # cannot opt into a broker-specific rule by copying its field names.
            row = {**row, "by_symbol": by_symbol, "_native_futu": use_archive
                   and scope[1] == normalize_broker("futu") and scope[2] in ("HKD", "USD")}
            if _positions_malformed(row):
                row["_positions_malformed"] = True
            if _holdings(row) is None:
                row["_positions_invalid"] = True
        selected[scope, kind].append(row)
    return selected


def _positions_malformed(row):
    """Structural check for collateral stock books; allows 0, fractional or lower-bound-only rows."""
    if len(row["by_symbol"]) != len(row["positions"]):
        return True
    for symbol, item in row["by_symbol"].items():
        if not symbol or not item:
            return True
        if "total_shares" in item and item["total_shares"] is not None:
            try:
                if number(item["total_shares"]) < 0:
                    return True
            except (ValueError, TypeError, DecimalException):
                return True
        elif not (item.get("resource_verified") is True and item.get("total_verified") is not True):
            return True
    return False


def _stock_quantity(row, item):
    """Fractional balances are observations of stock, never delivery terms."""
    shares = number(item["total_shares"])
    if shares <= 0 or (not row.get("_native_futu") and shares != shares.to_integral_value()):
        raise ValueError("invalid stock quantity")
    return shares


def _holdings(row):
    """The book can prove a position without proving its price. An empty book is explicit."""
    if row.get("_revision_conflict") or len(row["by_symbol"]) != len(row["positions"]):
        return None
    quantities = {}
    for symbol, item in row["by_symbol"].items():
        if not symbol or not item:
            return None
        try:
            quantities[symbol] = _stock_quantity(row, item)
        except (KeyError, ValueError, TypeError, DecimalException):
            return None
    return quantities


def latest_custody_window(period, custody, bindings, accounts, option_scopes):
    """Pick one common position instant. Never splice currencies or select on P&L."""
    if {scope[0] for scope in bindings} != set(accounts) or not option_scopes.issubset(bindings):
        return None
    common = None
    for scope in bindings:
        books = {}
        for row in custody.get((scope, "stock"), ()):
            at = row["observed_at_ms"]
            after = row["balance_boundary"] == "after_events"
            start = period.valuation_open_at_ms if after else period.effective_start_at_ms
            if not start < at < period.effective_end_exclusive_at_ms:
                continue
            key = at, after
            quantities = _holdings(row)
            if key in books and books[key] != quantities:
                quantities = None
            books[key] = quantities
        valid = {key for key, quantities in books.items() if quantities is not None}
        common = valid if common is None else common & valid
        if not common:
            return None
    if not common:
        return None
    # At the same timestamp, the after-events balance also covers that tick.
    at, after = max(common)
    if after:
        return EvaluationWindow("observation", period.valuation_open_at_ms, at)
    return EvaluationWindow("statement", period.effective_start_at_ms, at)


_QUOTE_UNIT = Decimal("0.001")
_VALUE_UNIT = Decimal("0.01")


@dataclass(frozen=True)
class StockBookMark:
    shares: Decimal
    nominal: Decimal
    total: Decimal

    @property
    def difference(self):
        return self.nominal * self.shares - self.total

    @property
    def needs_allocation(self):
        # Even with an exact quote, a fractional balance cannot be rounded
        # up to cover a mix of active holdings and assigned shares.
        return bool(self.difference) or self.shares != self.shares.to_integral_value()

    @property
    def unit_price(self):
        return self.total / self.shares if self.difference else self.nominal

    def reconciles(self, native):
        if not self.difference:
            return True
        # OM's rule for positive Futu stock rows, not a provider guarantee.
        # The two half-open nearest-rounding intervals must overlap, not
        # merely touch. Missing trailing zeros never expand either grid.
        return (native and self.nominal == self.nominal.quantize(_QUOTE_UNIT)
                and self.total == self.total.quantize(_VALUE_UNIT)
                and 2 * abs(self.difference) < self.shares * _QUOTE_UNIT + _VALUE_UNIT)

    def portion(self, offset, shares):
        """Round cumulative money, never a unit price. The tail keeps the residual."""
        if not self.needs_allocation:
            return shares * self.nominal
        return (quantize_money(self.total * (offset + shares) / self.shares)
                - quantize_money(self.total * offset / self.shares))

    def evidence(self, offset):
        return {"basis": "futu_stock_market_value", "nominal_price": str(self.nominal),
                "total_shares": str(self.shares), "market_value": str(self.total),
                "nominal_less_market_value": str(self.difference), "preceding_shares": str(offset),
                "quote_unit": str(_QUOTE_UNIT), "market_value_unit": str(_VALUE_UNIT)}


@dataclass(frozen=True)
class CustodyValuation:
    """Explicit custody valuation state for one (scope, symbol) endpoint."""
    mark: StockBookMark | None = None
    candidates: tuple[StockBookMark, ...] = ()
    complete: bool = True
    conflict: bool = False


def book_mark_candidates(observations, scope, symbol, required, *, at, boundary):
    """Preserve contradictory valid prices even when a separate book lacks a price."""
    complete, values = True, set()
    for row in observations.get((scope, "stock"), ()):
        if (row["observed_at_ms"] != at or row["balance_boundary"] != boundary
                or (row.get("_revision_conflict") and symbol not in row["by_symbol"])):
            continue
        if row.get("_positions_invalid"):
            complete = False
            continue
        try:
            item = row["by_symbol"].get(symbol)
            if not item:
                raise ValueError("unverified position")
            mark = StockBookMark(_stock_quantity(row, item), number(item["nominal_price"]),
                                 number(item["market_value"]))
            if (mark.shares < required or mark.nominal <= 0 or mark.total <= 0
                    or not mark.reconciles(row.get("_native_futu"))):
                raise ValueError("inconsistent custody valuation")
            values.add(mark)
        except (KeyError, ValueError, TypeError, DecimalException):
            complete = False
    return values, complete


def assigned_book_marks(observations, quantities, *, at, boundary, active):
    """Only value assigned shares. A mixed holding must cover all outstanding lots together."""
    prices = {}
    for (scope, symbol), required in quantities.items():
        if required <= 0:
            continue
        values, complete = book_mark_candidates(observations, scope, symbol, required, at=at, boundary=boundary)
        books = observations.get((scope, "stock"), ())
        revision_conflict = any(
            row.get("_revision_conflict") and row["observed_at_ms"] == at
            and row["balance_boundary"] == boundary and symbol in row["by_symbol"]
            for row in books
        )
        invalid_book = any(
            row.get("_positions_invalid") and row["observed_at_ms"] == at
            and row["balance_boundary"] == boundary
            for row in books
        )
        eligible = {
            mark for mark in values
            if not mark.needs_allocation or mark.shares >= required + active.get((scope, symbol), 0)
        }
        conflict = revision_conflict or invalid_book or len(values) > 1
        all_complete = complete and not conflict and len(eligible) == len(values)
        mark = next(iter(eligible)) if all_complete and len(eligible) == 1 else None
        candidates = tuple(sorted(eligible, key=lambda m: (m.unit_price, m.shares, m.nominal, m.total)))
        if conflict or mark is not None or candidates:
            prices[scope, symbol] = CustodyValuation(
                mark=mark, candidates=candidates, complete=all_complete, conflict=conflict,
            )
    return prices


def endpoint_prices(observations, endpoint, *, at, boundary, active):
    quantities = defaultdict(Decimal)
    for stock in endpoint.values():
        quantities[scope_of(stock), stock["symbol"]] += number(stock["shares_remaining"])
    return assigned_book_marks(observations, quantities, at=at, boundary=boundary, active=active)
