"""Translate only confirmed signed components at their own economic instants."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.performance.cash_conversion import validate_observed_cash_conversion
from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_income import verified_dividend_rights
from domain.domain.performance.models import FXRateFact, select_fx_rate, validate_evidence_facts


def _rates(snapshot, facts):
    grouped = defaultdict(list)
    native = snapshot.get("performance_fx_rate_facts", [])
    native_ids = {row["fact_id"] for row in native}
    for row in native:
        if row.get("quote_currency") == "CNY":
            grouped[row["base_currency"]].append(row)
    for row in facts.get("supplemental_fx_rates", []):
        if row.get("quote_currency") != "CNY" or not isinstance(row.get("base_currency"), str):
            continue
        if (not has_evidence_refs(row) or not isinstance(row.get("fact_id"), str)
                or row.get("fact_id") in native_ids or not isinstance(row.get("supersedes_fact_id"), (str, type(None)))
                or row.get("supersedes_fact_id") in native_ids):
            grouped[row["base_currency"]].append({})
        else:
            grouped[row["base_currency"]].append({k: v for k, v in row.items() if k != "evidence_refs"})
    result = {}
    for currency, values in grouped.items():
        try:
            rates = [FXRateFact(**item) for item in values]
            validate_evidence_facts([], rates)
            result[currency] = rates
        except (TypeError, ValueError, ArithmeticError):
            result[currency] = None
    return result


class ReportingCurrency:
    def __init__(self, snapshot, facts, events, period, sales):
        self.rates = _rates(snapshot, facts)
        self.valuation_limit_ms = snapshot.get("valuation_limit_ms", period.effective_end_exclusive_at_ms)
        self.period = period
        self.events = events
        self.sales = defaultdict(list)
        self.dividends = defaultdict(list)
        for sale in sales:
            if period.contains(sale["event_at"]):
                self.sales[sale["stock_lot_id"]].append(sale)
        for row in facts.get("corporate_actions_and_income", []):
            if row.get("kind") == "dividend_entitlement" and isinstance(row.get("stock_lot_id"), str):
                key = row["account"], row["broker"], row["currency"], row["stock_lot_id"]
                self.dividends[key].append(row)

    def _components(self, source, lot):
        kind = source["source_kind"]
        if kind == "dividend":
            identity = lot["account"], lot["broker"], lot["currency"], lot["stock_lot_id"]
            rights, _ = verified_dividend_rights(self.dividends[identity], in_window=self.period.contains,
                held_from=lot["assigned_at_ms"], held_until=lot["closed_at_ms"], uncertain_at=lot.get("unresolved_sale_at_ms"))
            for at, amount in rights.values():
                yield at, amount, None
            return
        if kind not in ("stock", "option"):
            yield source["at_ms"], number(source["value"]["value"]), None
            return
        yield self.period.effective_start_at_ms, -number(lot["opening_signed_value"]["value"]), None
        yield self.period.effective_end_exclusive_at_ms, number(lot["closing_signed_value"]["value"]), None
        if kind == "stock":
            ids = [lot["source_assignment_event_id"]]
            for sale in self.sales[lot["stock_lot_id"]]:
                yield sale["event_at"], number(sale["stock_sale_cash_in_net"]), None
        else:
            ids = [lot["open_event_id"], *(a["event_id"] for a in lot["terminal_allocations"])]
        for identity in dict.fromkeys(ids):
            event = self.events[identity]
            # The ledger cash adapter retains the option timestamp. For stock
            # principal and delivery fees the inventory establishes receipt.
            at = lot["assigned_at_ms"] if kind == "stock" else event.event_time_ms
            if not self.period.contains(at):
                continue
            for cash in cash_facts_for_trade_event(event):
                if cash.fact_kind.startswith(kind + "_"):
                    yield at, number(cash.amount), cash

    def translate(self, source, lot):
        value = source["value"]
        currency = source["currency"]
        if currency == "CNY":
            return dict(value)
        target = value.get("verified_subtotal", value)
        if target["value"] is None:
            return dict(value)
        native, total = Decimal(0), Decimal(0)
        missing, refs, times = [], set(), set()
        try:
            for at, amount, cash in self._components(source, lot):
                if not amount:
                    continue
                native += amount
                if cash and cash.cash_conversion and cash.cash_conversion.get("status") == "observed":
                    converted, issue = validate_observed_cash_conversion(cash.cash_conversion, cash_fact_id=cash.fact_id,
                        native_amount=amount, native_currency=currency, effective_at_ms=at)
                    if issue or converted is None:
                        missing.append("cash_conversion_invalid")
                    else:
                        total += converted
                        # The validated conversion ID is stable and opaque.
                        # cash.fact_id embeds the original trade event ID.
                        refs.add(cash.cash_conversion["conversion_id"].strip())
                    continue
                rates = self.rates.get(currency, [])
                if rates is None:
                    missing.append("historical_fx_conflict")
                    continue
                selection = select_fx_rate(rates, base_currency=currency, at_ms=at, max_staleness_ms=0)
                if selection.fact is None or selection.fact.effective_at_ms > self.valuation_limit_ms:
                    missing.append("historical_fx_at_economic_time_missing")
                    times.add(at)
                else:
                    total += amount * selection.fact.rate
                    refs.add(selection.fact.fact_id)
            if native != number(target["value"]):
                missing.append("fx_native_component_mismatch")
        except (TypeError, KeyError, ValueError, ArithmeticError):
            missing.append("fx_native_component_unverified")
        translated = metric(total, missing=missing, missing_at_ms=sorted(times), fact_ids=sorted(refs))
        if "verified_subtotal" in value:
            return metric(missing=value["missing_reasons"] + missing, verified_subtotal=translated)
        return translated
