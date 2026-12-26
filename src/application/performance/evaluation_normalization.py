"""Evaluation-only terminal alias normalization. Persisted events remain untouched."""
from collections import defaultdict
from copy import deepcopy

from domain.domain.ledger.projection import _validated_events, _append_target_event_graph_diagnostics
from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.performance.evaluation import has_evidence_refs
from src.application.ledger.api import stored_trade_event_to_ledger_event


def normalize_terminal_aliases(snapshot, evidence, *, end_ms, include_end=False):
    before_end = lambda at: at <= end_ms if include_end else at < end_ms
    result = {**snapshot, "trade_events": deepcopy(snapshot["trade_events"])}
    decoded = {}
    for row in snapshot["trade_events"]:
        event, diagnostics = stored_trade_event_to_ledger_event(row)
        if event is not None and not any(d.severity == "error" for d in diagnostics):
            decoded[event.event_id] = event
    validated = _validated_events(list(decoded.values()))
    _append_target_event_graph_diagnostics(validated)
    voided = {e.target_event_id for e, errors in validated if e.event_type == "void" and not errors}
    controlled = {e.target_event_id for e, errors in validated if e.event_type == "repair" and not errors}
    aliases, assignments, pairs, conflicts = defaultdict(int), defaultdict(int), {}, set()
    rejected = 0
    for proof in evidence.get("settlement_confirmations", []):
        if proof.get("kind") != "terminal_alias" or not has_evidence_refs(proof):
            continue
        zero_id, assigned_id = proof.get("zero_close_event_id"), proof.get("assignment_event_id")
        if not isinstance(zero_id, str) or not isinstance(assigned_id, str):
            rejected += 1
            continue
        zero, assigned = decoded.get(zero_id), decoded.get(assigned_id)
        if zero is None or assigned is None or zero.event_id in voided | controlled or assigned.event_id in voided | controlled:
            continue
        quantity = proof.get("overlap_contracts", min(zero.contracts, assigned.contracts))
        if (type(quantity) is not int or not 0 < quantity <= min(zero.contracts, assigned.contracts)
                or zero.asset_type != "option" or zero.event_type != "close" or zero.price != 0
                or assigned.event_type not in {"assignment", "exercise"} or zero.contract_key != assigned.contract_key
                or zero.target_lot_id != assigned.target_lot_id or not zero.target_lot_id
                or zero.position_side != assigned.position_side):
            continue
        pair = zero.event_id, assigned.event_id
        if pair in pairs and pairs[pair] != quantity:
            conflicts.add(pair)
        pairs[pair] = quantity
    claims = [(z, a, q) for (z, a), q in pairs.items() if (z, a) not in conflicts]
    for zero_id, assigned_id, quantity in claims:
        aliases[zero_id] += quantity
        assignments[assigned_id] += quantity
    valid = [(z, a, q) for z, a, q in claims if aliases[z] <= decoded[z].contracts and assignments[a] <= decoded[a].contracts]
    removed, fee_missing, overlaps = defaultdict(int), set(), []
    for zero_id, assigned_id, quantity in valid:
        removed[zero_id] += quantity
        zero_fee, assigned_fee = fee_fact_for_event(decoded[zero_id]), fee_fact_for_event(decoded[assigned_id])
        if not (zero_fee.basis == assigned_fee.basis == FeeBasis.ACTUAL and zero_fee.amount == assigned_fee.amount == 0):
            fee_missing.add(assigned_id)
        overlaps.append({"zero_close_event_id": zero_id, "assignment_event_id": assigned_id, "contracts": quantity})
    rows, unresolved = [], []
    for row in result["trade_events"]:
        identity = row.get("event_id")
        event = decoded.get(identity)
        if identity in removed:
            row["contracts"] = event.contracts - removed[identity]
            if row["contracts"] == 0:
                continue
        raw = dict(row.get("raw_payload") or {})
        if identity in fee_missing:
            raw["fee_provenance"] = {"basis": "missing", "source": "terminal_alias_reconciliation",
                                      "reason": "terminal_alias_fee_unreconciled"}
        if (event is not None and identity not in voided and event.event_type == "close" and event.price == 0
                and before_end(event.event_time_ms)):
            unresolved.append({"event_id": identity, "account": event.contract_key.account, "broker": event.contract_key.broker,
                               "code": "zero_price_terminal_unverified"})
        row["raw_payload"] = raw
        rows.append(row)
    result["trade_events"] = rows
    result["evaluation_diagnostics"] = unresolved
    return result, {"terminal_aliases": overlaps, "unreconciled_fee_events": sorted(fee_missing), "unresolved_terminals": unresolved,
                    "conflicting_alias_pairs": [list(pair) for pair in sorted(conflicts)], "rejected_proofs": rejected}
