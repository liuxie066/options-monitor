"""Explicitly linked roll legs: new risk capital is never roll income."""
from decimal import Decimal
from datetime import date
from collections import Counter

from domain.domain.money import quantize_money

from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.performance.evaluation import has_evidence_refs, metric


def verified_roll_link(close, opened, link):
    if close is None or opened is None or not has_evidence_refs(link):
        return False
    scope = lambda e: (e.contract_key.account, e.contract_key.broker, e.contract_key.underlying_symbol,
                       e.contract_key.option_type, e.currency)
    return (close.asset_type == opened.asset_type == "option" and close.event_type == "close"
            and opened.event_type == "open" and close.position_side == opened.position_side == "short"
            and scope(close) == scope(opened) and close.event_time_ms <= opened.event_time_ms)


def delivery_equivalent(close, opened, link):
    return opened.multiplier == close.multiplier or link.get("delivery_equivalence_verified") is True


def _roll_claims(events, links):
    # Equal duplicate evidence is idempotent; contradictory link reuse invalidates all claimants.
    unique = {}
    for row in links:
        key = (row.get("close_event_id"), row.get("open_event_id"))
        if not all(isinstance(k, str) for k in key):
            continue
        if key not in unique or unique[key] == row:
            unique[key] = row
        else:
            unique[(key, str(row.get("fact_id")))] = row
    links = list(unique.values())
    def valid_claim(row):
        close, opened = events.get(row.get("close_event_id")), events.get(row.get("open_event_id"))
        return verified_roll_link(close, opened, row)
    usage = Counter(identity for row in links if valid_claim(row)
                    for identity in (row.get("close_event_id"), row.get("open_event_id")))
    return links, usage


def quality_roll_links(events, links):
    """Use the same claims as the steps, including links before the report starts."""
    links, usage = _roll_claims(events, links)
    result = []
    for link in links:
        old, new = events.get(link["close_event_id"]), events.get(link["open_event_id"])
        if verified_roll_link(old, new, link):
            compatible = (usage[old.event_id] == usage[new.event_id] == 1 and old.contracts == new.contracts
                          and delivery_equivalent(old, new, link))
            result.append((old.event_id, new.event_id, compatible))
    return result


def evaluate_roll_steps(effective_events, links):
    events = {event.event_id: event for event in effective_events}
    links, usage = _roll_claims(events, links)
    result = []
    for link in links:
        close, opened = events.get(link.get("close_event_id")), events.get(link.get("open_event_id"))
        missing = []
        if close is None or opened is None:
            result.append({"link_id": link.get("fact_id"), "paired_net_cash": metric(missing=("roll_leg_not_effective",))})
            continue
        if not verified_roll_link(close, opened, link):
            missing.append("roll_link_unverified")
        ids = {close.event_id, opened.event_id}
        if any(usage[identity] > 1 for identity in ids):
            missing.append("roll_leg_reused")
        if not delivery_equivalent(close, opened, link):
            missing.append("roll_delivery_equivalence_unverified")
        old_fee, new_fee = fee_fact_for_event(close), fee_fact_for_event(opened)
        if any(f.basis != FeeBasis.ACTUAL or f.amount is None for f in (old_fee, new_fee)):
            missing.append("actual_roll_fee_missing")
        if close.contracts <= 0 or opened.contracts <= 0:
            missing.append("roll_quantity_invalid")
        if missing:
            result.append({"link_id": link.get("fact_id"), "paired_net_cash": metric(missing=missing)})
            continue
        paired = min(close.contracts, opened.contracts)
        old_key, new_key = close.contract_key, opened.contract_key
        row = {"link_id": link.get("fact_id"), "close_event_id": close.event_id, "open_event_id": opened.event_id,
               "currency": close.currency, "paired_contracts": paired,
               "additional_contracts": max(0, opened.contracts - paired),
               "released_contracts": max(0, close.contracts - paired),
               "extension_days": (date.fromisoformat(new_key.expiration_ymd)
                                  - date.fromisoformat(old_key.expiration_ymd)).days}
        paired_new_fee = quantize_money(new_fee.amount * Decimal(paired) / Decimal(opened.contracts))
        paired_old_fee = quantize_money(old_fee.amount * Decimal(paired) / Decimal(close.contracts))
        new_cash = opened.price * opened.multiplier * paired - paired_new_fee
        old_cash = close.price * close.multiplier * paired + paired_old_fee
        extra = (opened.price * opened.multiplier * (opened.contracts - paired)
                 - (new_fee.amount - paired_new_fee))
        released = -(close.price * close.multiplier * (close.contracts - paired)
                     + (old_fee.amount - paired_old_fee))
        row.update(paired_net_cash=metric(new_cash - old_cash), additional_open_net_cash=metric(extra),
                   released_close_net_cash=metric(released),
                   total_net_cash=metric(new_cash - old_cash + extra + released),
                   allocated_open_fee=str(paired_new_fee), additional_open_fee=str(new_fee.amount - paired_new_fee))
        if row["additional_contracts"]:
            row["additional_attribution"] = link.get("additional_attribution")
            row["additional_status"] = ("observed" if link.get("additional_attribution") in {"same_round_add", "new_round"}
                                        else "paused_missing_evidence")
        result.append(row)
    return result
