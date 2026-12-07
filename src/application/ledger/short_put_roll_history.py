"""Read-only full-cycle evidence from the canonical effective ledger projection."""

from datetime import datetime, timezone
from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping

from domain.domain.option_position_identity import normalize_account, normalize_broker
from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events
from domain.domain.expiration_dates import expiration_market_date
from domain.domain.ledger.economics import allocate_open_fee_for_close
from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.strategy_membership import resolve_option_strategy_membership
from domain.domain.symbol_identity import symbol_market
from domain.domain.trade_execution import execution_instant_milliseconds, futu_execution_time
from src.application.ledger.queries import project_trade_event_log
from src.application.ledger.order_fee_migration import _order_identity
from src.application.ledger.order_fee_semantics import futu_order_namespace_issue


class RollHistoryIndex:
    """One frozen canonical projection and its reusable lookup indexes."""

    def __init__(self, published, events):
        self.projection = published.ledger_projection
        self.trusted = not self.projection.has_errors and not any(d.severity == "error" for d in published.diagnostics)
        self.opens = {e.event_id: e for e in self.projection.effective_open_events}
        self.lots = {lot.lot_id: lot for lot in self.projection.lots}
        self.metadata = lot_strategy_metadata_from_trade_events(events)
        self.by_scope = defaultdict(list)
        self.allocations = defaultdict(list)
        self.orders = defaultdict(list)
        for lot in self.projection.lots:
            if (
                lot.asset_type == "option"
                and lot.position_side == "short"
                and lot.contract_key.option_type == "put"
                and lot.contracts_open > 0
            ):
                self.by_scope[(lot.contract_key.account, lot.contract_key.broker)].append(lot)
        for allocation in self.projection.allocations:
            self.allocations[allocation.target_lot_id].append(allocation)
        for event in self.projection.effective_cash_events:
            oid = _order(event)
            if oid is not None:
                self.orders[oid].append(event)


def _ordinary(event, metadata, valid_combos):
    member = resolve_option_strategy_membership(
        event.contract_key, event.position_side, {**event.raw_payload, **metadata}, valid_combo_group_ids=valid_combos
    )
    if member.issues:
        raise ValueError("strategy_attribution_conflict")
    return (
        member.strategy == "csp"
        and not member.leg_role
        and not member.strategy_group_id
        and not member.source_wheel_branch_id
    )


def _lifecycle_clear(lifecycle, lot_id):
    return not (
        lifecycle.get("lifecycle_state") in ("conflict", "settlement_pending", "needs_review", "pending")
        or lifecycle.get("reason_state") in ("conflict", "needs_review", "cause_pending")
        or (lifecycle.get("reserved_contracts_by_lot") or {}).get(lot_id, 0) > 0
        or (lifecycle.get("pending_close_contracts_by_lot") or {}).get(lot_id, 0) > 0
    )


def _order(event):
    raw = event.raw_payload
    return _order_identity(
        event.contract_key.broker, event.contract_key.account, raw.get("futu_account_id"), raw.get("order_id")
    )


def _actual(event):
    fact = fee_fact_for_event(event)
    if fact.basis != FeeBasis.ACTUAL or fact.amount is None:
        raise ValueError("fee_provenance_missing")
    return fact.amount


def _audited_pair(first, second):
    ids = {first.event_id, second.event_id}
    proofs = [e.raw_payload.get("fee_provenance") or {} for e in (first, second)]
    if not proofs[0].get("request_id") or not proofs[0].get("request_hash"):
        return False
    for event, proof in zip((first, second), proofs):
        evidence = proof.get("broker_evidence") or {}
        order = evidence.get("order") or {}
        if (
            proof.get("source") != "operator_allocated_order_fee"
            or proof.get("schema_version") != "confirmed_order_fee_allocation.v1"
            or order.get("order_status") != "FILLED_ALL"
            or str(order.get("order_id")) != str(event.raw_payload.get("order_id"))
            or len(order.get("combo_legs") or []) != 2
            or len(evidence.get("deals") or []) != 2
            or {a.get("event_id") for a in proof.get("allocations", [])} != ids
            or {a.get("event_id") for a in proof.get("original_targets", [])} != ids
        ):
            return False
        deal_id = event.raw_payload.get("source_deal_id") or event.raw_payload.get("deal_id")
        deals = [d for d in evidence["deals"] if d.get("deal_id") == deal_id]
        allocations = [a for a in proof["allocations"] if a.get("event_id") == event.event_id]
        if len(deals) != 1 or len(allocations) != 1:
            return False
        deal = deals[0]
        instant = futu_execution_time(deal)
        if (
            Decimal(str(deal.get("qty"))) != event.contracts
            or Decimal(str(deal.get("price"))) != event.price
            or deal.get("code") != event.raw_payload.get("code")
            or deal.get("order_id") != event.raw_payload.get("order_id")
            or deal.get("trd_side") != event.raw_payload.get("trd_side", deal.get("trd_side"))
            or instant["errors"]
            or execution_instant_milliseconds(instant["occurred_at_utc"]) != event.event_time_ms
            or Decimal(str(allocations[0].get("amount"))) != _actual(event)
        ):
            return False
    return all(
        proofs[0].get(k) == proofs[1].get(k)
        for k in ("request_id", "request_hash", "broker_evidence", "allocations", "original_targets")
    )


def build_roll_histories(
    snapshot: Mapping[str, Any],
    *,
    account: str,
    broker: str,
    target_lot_ids: set[str] | None = None,
    lifecycle_by_lot=None,
    index: RollHistoryIndex | None = None,
) -> dict[str, dict[str, Any]]:
    account, broker = normalize_account(account), normalize_broker(broker)
    if (
        not account
        or not broker
        or snapshot.get("snapshot_status") != "trusted"
        or normalize_account(snapshot.get("normalized_account")) != account
    ):
        return {}
    source = getattr(snapshot, "roll_history_source", None)
    if index is None and source is not None:
        index = source.roll_history_index()
    if index is None:
        events = list(snapshot.get("trade_events") or [])
        # Plain frozen mappings lack the live observation-local reduction.
        # Reuse the inventoried, pure read-only event-log projection owner.
        index = RollHistoryIndex(project_trade_event_log(events), events)
    if not index.trusted:
        return {}
    opens, lots = index.opens, index.lots
    allowed = {r.get("lot_id") for r in snapshot.get("account_position_lots") or []}
    if target_lot_ids is not None:
        allowed &= target_lot_ids
    valid_combos = {
        r.get("group_id")
        for r in snapshot.get("account_combo_group_memberships") or []
        if r.get("status") in {"exact", "released"}
    }
    out = {}
    for selected in index.by_scope.get((account, broker), []):
        if selected.lot_id not in allowed:
            continue
        try:
            current = selected
            visited = set()
            cash, days = Decimal(0), Decimal(0)
            segments = 0
            current_capital = None
            current_date = None
            while True:
                if current.lot_id in visited:
                    raise ValueError("roll_chain_missing_or_ambiguous")
                visited.add(current.lot_id)
                event = opens[current.open_event_id]
                if not _ordinary(event, index.metadata.get(current.lot_id, {}), valid_combos):
                    if current != selected:
                        raise ValueError("roll_chain_strategy_conflict")
                    out[selected.lot_id] = {"status": "not_applicable"}
                    break
                fee = _actual(event)
                key = current.contract_key
                market = symbol_market(key.underlying_symbol)

                def day(ms):
                    return expiration_market_date(datetime.fromtimestamp(ms / 1000, timezone.utc), market)

                opened = day(event.event_time_ms)
                quantity = selected.contracts_open
                allocations = index.allocations.get(current.lot_id, [])
                if current == selected:
                    if current.contracts_closed:
                        if sum(a.contracts for a in allocations) != current.contracts_closed or any(
                            a.allocated_open_fee.basis != FeeBasis.ACTUAL or a.allocated_open_fee.amount is None
                            for a in allocations
                        ):
                            raise ValueError("partial_close_allocation_incomplete")
                        fee = allocate_open_fee_for_close(
                            lot=current,
                            open_event=event,
                            close_contracts=quantity,
                            open_fee_allocated_before=sum(
                                (a.allocated_open_fee.amount for a in allocations), Decimal(0)
                            ),
                        )[0].amount
                    current_date = opened
                    current_capital = key.strike * quantity * current.multiplier
                    lifecycle = (lifecycle_by_lot or {}).get(selected.lot_id) or {}
                    if not _lifecycle_clear(lifecycle, selected.lot_id):
                        raise ValueError("lifecycle_unavailable")
                cash += event.price * quantity * current.multiplier - fee
                segments += 1
                if futu_order_namespace_issue(event.raw_payload):
                    raise ValueError("roll_chain_missing_or_ambiguous")
                oid = _order(event)
                if event.raw_payload.get("order_id") and oid is None:
                    raise ValueError("roll_chain_missing_or_ambiguous")
                peers = index.orders.get(oid, [])
                if not peers or all(
                    e.event_type == "open"
                    and e.position_side == "short"
                    and e.contract_key == key
                    and not futu_order_namespace_issue(e.raw_payload)
                    and e.currency == event.currency
                    and e.multiplier == event.multiplier
                    and fee_fact_for_event(e).basis == FeeBasis.ACTUAL
                    for e in peers
                ):
                    out[selected.lot_id] = {
                        "status": "available",
                        "contracts": selected.contracts_open,
                        "multiplier": selected.multiplier,
                        "currency": selected.currency,
                        "chain_provenance": "single_open_lot" if segments == 1 else "confirmed_two_leg_roll_chain",
                        "opened_market_date": opened.isoformat(),
                        "current_opened_market_date": current_date.isoformat(),
                        "segment_count": segments,
                        "net_cash": str(cash),
                        "closed_capital_days": str(days),
                        "current_capital": str(current_capital),
                        "evidence_boundary": "recorded_open_or_audited_two_leg_predecessors",
                    }
                    break
                if len(peers) != 2 or event.event_id not in {e.event_id for e in peers}:
                    raise ValueError("roll_chain_missing_or_ambiguous")
                close = next(e for e in peers if e.event_id != event.event_id)
                if not _audited_pair(event, close) or close.event_type != "close" or close.position_side != "short":
                    raise ValueError("roll_chain_missing_or_ambiguous")
                previous = lots[close.target_lot_id]
                pk = previous.contract_key
                allocs = index.allocations.get(previous.lot_id, [])
                if (
                    selected.contracts_closed
                    or current.contracts_opened != quantity
                    or previous.contracts_open != 0
                    or previous.contracts_opened != quantity
                    or close.contracts != quantity
                    or len(allocs) != 1
                    or allocs[0].close_event_id != close.event_id
                    or pk.option_type != "put"
                    or previous.position_side != "short"
                    or (pk.broker, pk.account, pk.underlying_symbol, previous.currency, previous.multiplier)
                    != (key.broker, key.account, key.underlying_symbol, current.currency, current.multiplier)
                ):
                    raise ValueError("roll_chain_partial_cohort_ambiguous")
                previous_open = opens[previous.open_event_id]
                end, start = day(close.event_time_ms), day(previous_open.event_time_ms)
                if end != opened or start > end:
                    raise ValueError("invalid_history_dates")
                cash -= close.price * quantity * previous.multiplier + _actual(close)
                days += pk.strike * quantity * previous.multiplier * (end - start).days
                current = previous
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
            out[selected.lot_id] = {
                "status": "unavailable",
                "reason_code": str(exc) if isinstance(exc, ValueError) else "roll_chain_missing_or_ambiguous",
            }
    return out
