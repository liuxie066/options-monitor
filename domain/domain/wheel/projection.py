"""Row-reading micro-helpers and the Wheel lifecycle/branch read models."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal, getcontext
from functools import lru_cache
from itertools import groupby
from typing import Any, Iterator, Sequence

from domain.domain.decision_state_fingerprint import canonical_json_bytes, canonical_sha256
from domain.domain.ledger import TradeEvent, project_trade_events
from domain.domain.ledger.economics import OptionEconomicAllocation
from domain.domain.ledger.events import lot_id_for_open_event, validate_trade_event
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.ledger.cash_facts import (
    assignment_principal_anchor,
    broker_settlement_multiplier_evidence,
)
from domain.domain.ledger.position_fields import (
    apply_strategy_metadata_patch,
    strategy_metadata_fields_from_payload,
)
from domain.domain.symbol_identity import symbol_market
from domain.domain.strategy_membership import strategy_metadata_has_owner, validate_attribution_decision, POSITION_LOT_STRATEGY_PATCH_FIELDS
from domain.domain.wheel_call_allocation import parse_wheel_call_allocations
from domain.domain.trade_contract_identity import contract_share_quantity

from ._common import (
    WHEEL_EVENT_SCHEMA_V1,
    WHEEL_EVENT_SCHEMA_V2,
    WHEEL_PROJECTION_SCHEMA,
    _finite_float,
    _wheel_market,
)
from .events import (
    _positive_int,
    _required_text,
    normalize_persisted_wheel_event,
)


def _lot_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    fields = row.get("fields")
    return dict(fields) if isinstance(fields, Mapping) else dict(row)


def _call_contracts_for_branch(fields: Mapping[str, Any], *, branch_id: str, stock_lot_id: str) -> int | None:
    allocations = fields.get("wheel_call_allocations")
    if allocations is not None:
        return next((contracts for stock, branch, contracts in parse_wheel_call_allocations(allocations)
                     if stock == stock_lot_id and branch == branch_id), None)
    if (str(fields.get("source_stock_lot_id") or "").strip() == stock_lot_id
            and str(fields.get("source_wheel_branch_id") or stock_lot_id).strip() == branch_id):
        return _contracts_open(fields)
    return None


def _call_event_settlement_pending(event: Mapping[str, Any]) -> bool:
    event_type = _event_type(event)
    if event_type in {"assignment", "exercise"}:
        return True
    if event_type != "close":
        return False
    payload = event.get("raw_payload")
    payload = payload if isinstance(payload, Mapping) else {}
    tokens = {
        str(payload.get("close_type") or "").strip().lower(),
        str(payload.get("close_reason") or "").strip().lower(),
    }
    return bool(tokens & {"assignment", "exercise", "cause_pending"})


def _call_settlement_allocation_pending(
    lot_id: str,
    fields: Mapping[str, Any],
    pending_settlement_lot_ids: set[str],
) -> bool:
    return fields.get("wheel_call_allocations") is not None and lot_id in pending_settlement_lot_ids


def _call_allocation_held(lot_id: str, fields: Mapping[str, Any],
                          pending_settlement_lot_ids: set[str]) -> bool:
    return _contracts_open(fields) > 0 or _call_settlement_allocation_pending(
        lot_id, fields, pending_settlement_lot_ids)


def _pending_settlement_lots(trade_events: Sequence[Mapping[str, Any]]) -> set[str]:
    return {
        str(event.get("target_lot_id") or "").strip()
        for event in trade_events
        if _call_event_settlement_pending(event)
    }


def _event_type(row: Mapping[str, Any]) -> str:
    event_type = row.get("event_type")
    if event_type:
        return str(event_type).strip().lower()
    payload = row.get("raw_payload")
    payload = payload if isinstance(payload, Mapping) else {}
    return str(payload.get("close_type") or "").strip().lower()


def lot_contract_key(fields: Mapping[str, Any]) -> Mapping[str, Any]:
    """A lot payload's nested ``contract_key``, or ``{}`` when it is not one.

    The converged payload (``PositionLot.to_dict()``) carries the option
    contract under ``contract_key``; the six flat siblings it replaced
    (``account``/``broker``/``symbol``/``option_type``/``strike``/
    ``expiration_ymd``) are retired.
    """
    key = fields.get("contract_key")
    return key if isinstance(key, Mapping) else {}


_LotRow = tuple[str, dict[str, Any]]


def _index_branch_lots(lots: Sequence[_LotRow]) -> tuple[
    dict[tuple[str, str], dict[int, _LotRow]],
    dict[tuple[str, str, str], dict[int, _LotRow]],
    dict[str, list[tuple[str, Any]]],
]:
    direct: dict[tuple[str, str], dict[int, _LotRow]] = defaultdict(dict)
    calls: dict[tuple[str, str, str], dict[int, _LotRow]] = defaultdict(dict)
    invalid: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    for index, lot in enumerate(lots):
        _, fields = lot
        account = str(lot_contract_key(fields).get("account") or "").strip().lower()
        branch = str(fields.get("source_wheel_branch_id") or "").strip()
        if branch:
            direct[account, branch][index] = lot
        allocations = fields.get("wheel_call_allocations")
        if allocations is None:
            stock = str(fields.get("source_stock_lot_id") or "").strip()
            if stock:
                fallback_branch = str(fields.get("source_wheel_branch_id") or stock).strip()
                calls[account, fallback_branch, stock][index] = lot
            continue
        try:
            parsed = parse_wheel_call_allocations(allocations)
        except ValueError:
            # Legacy checks all rows for the account. V2 Call checks only
            # allocations that did not already match a direct branch link.
            invalid[account].append((branch, allocations))
            continue
        for stock, allocated_branch, _ in parsed:
            calls[account, allocated_branch, stock][index] = lot
    return direct, calls, invalid


#: The strategy-metadata family (design §7.5). It left ``fields_json`` in the
#: convergence batch -- the fact's home is the event layer -- so a reader that
#: needs it for a lot replays that lot's events instead of the stored payload.
STRATEGY_METADATA_KEYS = (
    "strategy",
    "leg_role",
    "strategy_group_id",
    "source_stock_lot_id",
    "source_wheel_branch_id",
    "wheel_call_allocations",
    "strategy_snapshot",
    "yield_enhancement_mode",
)


def _pre_batch_snapshot_family(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The family as a pre-batch import event stored it, or ``{}``.

    An import event used to seed the whole legacy lot row under ``fields``
    (``bootstrap._bootstrap_trade_event``), and the retired publisher assembly
    copied the family straight out of that snapshot into ``fields_json``. New
    imports no longer seed the snapshot, but the events already written keep it,
    so reading it here is what stops an imported lot's family from becoming
    unrecoverable the moment ``fields_json`` stops carrying it. Only the
    declared patch keys are read back out -- never the snapshot itself.

    ``include_legacy=False`` on purpose. A nested snapshot is the *retired* row
    copied verbatim, so its durable keys are the family proper, while its
    ``yield_enhancement_mode`` is the spelling a later ``adjust`` patch
    explicitly supersedes -- returning it would let an old import's retired mode
    outrank that adjust. A family expressible *only* through the retired mode
    therefore stays unread from a pre-batch snapshot; the canonical top-level
    read still honours that spelling where a current writer put it.
    """

    snapshot = payload.get("fields")
    if not isinstance(snapshot, Mapping):
        return {}
    return strategy_metadata_fields_from_payload(dict(snapshot))


def _events_in_replay_order(
    active: Sequence[dict[str, Any]], seen_by_id: dict[str, dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], bool]]:
    def event_time(row: Mapping[str, Any]) -> int:
        return int(row.get("event_time_ms") or 0)

    source_identity_conflicts = False
    ordered = sorted(active, key=lambda row: (event_time(row), str(row.get("event_id") or "")))
    for _, group in groupby(ordered, key=event_time):
        simultaneous = list(group)
        # A decision can reference any proof at its own timestamp.
        for row in simultaneous:
            event_id = str(row.get("event_id") or "")
            if event_id in seen_by_id and seen_by_id[event_id] != row:
                source_identity_conflicts = True
            seen_by_id[event_id] = row
        for row in simultaneous:
            yield row, source_identity_conflicts


def _index_open_event_lot_ids(
    active: Sequence[dict[str, Any]],
) -> tuple[dict[str, str], dict[int, str], Counter[str]]:
    openings: dict[str, str] = {}
    lot_ids_by_row: dict[int, str] = {}
    for row in active:
        if row.get("event_type") == "open":
            event_id = row["event_id"]
            lot_id = lot_id_for_open_event(row)
            openings[event_id] = lot_id
            lot_ids_by_row[id(row)] = lot_id
    return openings, lot_ids_by_row, Counter(openings.values())


def _replay_open_strategy_metadata(
    raw: Mapping[str, Any],
    payload: Mapping[str, Any],
    lot_ids_by_row: Mapping[int, str],
    opening_by_lot: dict[str, Mapping[str, Any]],
    by_lot_id: dict[str, dict[str, Any]],
) -> None:
    lot_id = lot_ids_by_row.get(id(raw)) or lot_id_for_open_event(raw)
    if lot_id in opening_by_lot and opening_by_lot[lot_id] != raw:
        raise ValueError("duplicate_lot_id")
    opening_by_lot[lot_id] = raw
    metadata = strategy_metadata_fields_from_payload(dict(payload), include_legacy=True)
    if not metadata:
        metadata = _pre_batch_snapshot_family(payload)
    if metadata:
        by_lot_id.setdefault(lot_id, {}).update(metadata)


def _collect_attribution_decision_references(
    decision: Mapping[str, Any],
    opening_lot_id_counts: Mapping[str, int],
) -> set[Any] | None:
    members = decision["members"]
    if not isinstance(members, list) or not all(isinstance(member, Mapping) for member in members):
        return None
    if any(opening_lot_id_counts.get(member.get("lot_id")) != 1 for member in members):
        return None
    return {
        member.get(field)
        for member in members
        for field in ("open_event_id", "proof_event_id")
    }


def _validated_attribution_decision_proofs(
    raw: Mapping[str, Any],
    decision: Mapping[str, Any],
    *,
    seen_by_id: Mapping[str, dict[str, Any]],
    openings: Mapping[str, str],
    opening_lot_id_counts: Mapping[str, int],
) -> tuple[Mapping[str, Any], ...] | None:
    referenced_ids = _collect_attribution_decision_references(decision, opening_lot_id_counts)
    if referenced_ids is None:
        return None
    return validate_attribution_decision(
        decision,
        events=[seen_by_id[event_id] for event_id in referenced_ids if event_id in seen_by_id],
        opening_lot_ids={event_id: openings[event_id] for event_id in referenced_ids if event_id in openings},
        as_of_ms=int(raw["event_time_ms"]),
    )


def _attribution_prior_matches(
    members: Sequence[Mapping[str, Any]],
    by_lot_id: Mapping[str, Mapping[str, Any]],
) -> bool:
    for member in members:
        for key, value in member["before"].items():
            if by_lot_id.get(member["lot_id"], {}).get(key) != value:
                return False
    return True


def _apply_attribution_decision_proofs(
    raw: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    source_identity_conflicts: bool,
    by_lot_id: dict[str, dict[str, Any]],
    seen_by_id: Mapping[str, dict[str, Any]],
    openings: Mapping[str, str],
    opening_lot_id_counts: Mapping[str, int],
    handled_proofs: set[str],
) -> None:
    if raw["event_id"] in handled_proofs or source_identity_conflicts:
        return
    try:
        decision = payload["attribution_decision"]
        proofs = _validated_attribution_decision_proofs(
            raw,
            decision,
            seen_by_id=seen_by_id,
            openings=openings,
            opening_lot_id_counts=opening_lot_id_counts,
        )
        if proofs is None or not _attribution_prior_matches(decision["members"], by_lot_id):
            return
        for proof in proofs:
            target = proof["target_lot_id"]
            by_lot_id[target] = apply_strategy_metadata_patch(
                by_lot_id.get(target, {}),
                proof["raw_payload"]["patch"],
                include_legacy=True,
            )
        handled_proofs.update(proof["event_id"] for proof in proofs)
    except (TypeError, ValueError, KeyError, AttributeError):
        return


def _apply_ordinary_strategy_metadata_patch(
    by_lot_id: dict[str, dict[str, Any]],
    lot_id: str,
    patch: Mapping[str, Any],
) -> None:
    merged = apply_strategy_metadata_patch(
        by_lot_id.get(lot_id, {}),
        dict(patch),
        include_legacy=True,
    )
    by_lot_id[lot_id] = {
        key: merged[key] for key in STRATEGY_METADATA_KEYS if key in merged
    }


def _replay_adjust_strategy_metadata(
    raw: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    source_identity_conflicts: bool,
    by_lot_id: dict[str, dict[str, Any]],
    seen_by_id: Mapping[str, dict[str, Any]],
    openings: Mapping[str, str],
    opening_lot_id_counts: Mapping[str, int],
    handled_proofs: set[str],
) -> None:
    lot_id = str(raw.get("target_lot_id") or payload.get("target_lot_id") or "").strip()
    patch = payload.get("patch")
    if not lot_id or not isinstance(patch, Mapping):
        return
    if not any(key in patch for key in STRATEGY_METADATA_KEYS):
        return
    if "attribution_decision" in payload:
        _apply_attribution_decision_proofs(
            raw,
            payload,
            source_identity_conflicts=source_identity_conflicts,
            by_lot_id=by_lot_id,
            seen_by_id=seen_by_id,
            openings=openings,
            opening_lot_id_counts=opening_lot_id_counts,
            handled_proofs=handled_proofs,
        )
        return
    _apply_ordinary_strategy_metadata_patch(by_lot_id, lot_id, patch)


def lot_strategy_metadata_from_trade_events(
    trade_events: Sequence[Mapping[str, Any]],
    *,
    accepted_proof_event_ids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-lot strategy metadata rebuilt from the event layer (design §7.5).

    Replays the open event's payload and every adjust patch in event order, the
    same two sources the retired publisher assembly read before the family moved
    out of the lot shape. Keyed by lot id; a lot with no strategy metadata is
    absent from the mapping. Optionally return the proof IDs actually accepted
    by this replay, so consumers cannot mistake a matching final state for proof.
    """
    by_lot_id: dict[str, dict[str, Any]] = {}
    opening_by_lot: dict[str, Mapping[str, Any]] = {}
    active = _active_trade_events(trade_events)
    openings, lot_ids_by_row, opening_lot_id_counts = _index_open_event_lot_ids(active)
    seen_by_id: dict[str, dict[str, Any]] = {}
    handled_proofs: set[str] = set()
    for raw, source_identity_conflicts in _events_in_replay_order(active, seen_by_id):
        event_type = str(raw.get("event_type") or "").strip().lower()
        payload = raw.get("raw_payload")
        payload = payload if isinstance(payload, Mapping) else {}
        if event_type == "open":
            _replay_open_strategy_metadata(raw, payload, lot_ids_by_row, opening_by_lot, by_lot_id)
        elif event_type == "adjust":
            _replay_adjust_strategy_metadata(
                raw,
                payload,
                source_identity_conflicts=source_identity_conflicts,
                by_lot_id=by_lot_id,
                seen_by_id=seen_by_id,
                openings=openings,
                opening_lot_id_counts=opening_lot_id_counts,
                handled_proofs=handled_proofs,
            )
    if accepted_proof_event_ids is not None:
        accepted_proof_event_ids.update(handled_proofs)
    return by_lot_id


def merge_lot_strategy_metadata(
    fields: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """Fold event-derived strategy metadata into a lot's fields.

    Only keys the payload does not carry at all are filled, so an explicit
    clear (``None``) a caller wrote stays a clear instead of being resurrected
    from the events it was derived out of.
    """
    out = dict(fields)
    for key, value in metadata.items():
        if key not in out:
            out[key] = value
    return out


def attach_lot_strategy_metadata(
    row: Mapping[str, Any],
    strategy_by_lot_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """A lot row's fields with its event-derived strategy metadata folded in."""
    fields = _lot_fields(row)
    lot_id = str(row.get("record_id") or row.get("lot_id") or "").strip()
    metadata = strategy_by_lot_id.get(lot_id)
    if not lot_id or not metadata:
        return fields
    return merge_lot_strategy_metadata(fields, metadata)


def lot_strategy_metadata_for_lot(
    lot_id: Any,
    trade_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """One lot's event-derived strategy metadata (design §7.5)."""
    key = str(lot_id or "").strip()
    if not key:
        return {}
    return dict(lot_strategy_metadata_from_trade_events(trade_events).get(key, {}))


def _trade_account(row: Mapping[str, Any]) -> str:
    key = row.get("contract_key")
    key = key if isinstance(key, Mapping) else {}
    return str(row.get("account") or key.get("account") or "").strip().lower()


def _trade_symbol(row: Mapping[str, Any]) -> str:
    key = row.get("contract_key")
    key = key if isinstance(key, Mapping) else {}
    return str(
        row.get("symbol") or key.get("underlying_symbol") or key.get("symbol") or ""
    ).strip().upper()


def _trade_option_type(row: Mapping[str, Any]) -> str:
    key = row.get("contract_key")
    key = key if isinstance(key, Mapping) else {}
    return str(row.get("option_type") or key.get("option_type") or "").strip().lower()


def _trade_position_side(row: Mapping[str, Any]) -> str:
    key = row.get("contract_key")
    key = key if isinstance(key, Mapping) else {}
    explicit = str(row.get("position_side") or key.get("position_side") or "").strip().lower()
    if explicit:
        return explicit
    side = str(row.get("side") or "").strip().lower()
    effect = str(row.get("position_effect") or "").strip().lower()
    if effect == "open":
        return "short" if side == "sell" else "long" if side == "buy" else ""
    if effect == "close":
        return "short" if side == "buy" else "long" if side == "sell" else ""
    return ""


def _active_trade_events(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    voided = set()
    active = []
    for row in rows:
        if _event_type(row) != "void":
            active.append(row)
            continue
        try:
            event = TradeEvent.from_dict(dict(row))
            if not any(item.severity == "error" for item in validate_trade_event(event)):
                voided.add(str(event.target_event_id or ""))
        except (TypeError, ValueError, KeyError):
            continue
    if not voided:
        return [dict(row) for row in active]
    return [
        dict(row)
        for row in active
        if str(row.get("event_id") or "").strip() not in voided
    ]


def _contracts_open(fields: Mapping[str, Any]) -> int:
    try:
        if str(fields.get("status") or "").strip().lower() == "close":
            return 0
        return max(
            0,
            int(fields.get("contracts_open", fields.get("contracts_opened", 0)) or 0),
        )
    except (TypeError, ValueError):
        return 0


def _stable_stock_fact(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    fields = (
        "stock_lot_id",
        "source_assignment_event_id",
        "account",
        "broker",
        "symbol",
        "currency",
        "assigned_at_ms",
        "shares_opened",
        "shares_remaining",
        "shares_sold",
        "assignment_price",
        "assignment_fees",
        "stock_cost_basis_total",
        "stock_principal_basis_total",
        "stock_sale_cash_in_net",
        "stock_sale_cash_in_gross",
        "stock_sale_fees",
        "assigned_stock_realized_pnl",
        "sale_event_ids",
    )
    return {field: row.get(field) for field in fields}


def _intent_contracts(payload: Mapping[str, Any]) -> int | None:
    for field in ("contracts", "granted_contracts", "quantity"):
        value = payload.get(field)
        if value in (None, ""):
            continue
        try:
            return _positive_int(value, "intent contracts")
        except (TypeError, ValueError):
            return None
    return None


def _group_intent_events(
    events: Sequence[Mapping[str, Any]],
    prefix: str,
) -> tuple[dict[str, list[Mapping[str, Any]]], list[str]]:
    by_intent: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    reasons: list[str] = []
    for event in events:
        event_type = str(event.get("event_type") or "")
        if not event_type.startswith(prefix):
            continue
        intent_id = str(event.get("intent_id") or "").strip()
        if not intent_id:
            reasons.append("intent_id_missing")
            continue
        by_intent[intent_id].append(event)
    return by_intent, reasons


def _partition_intent_events(
    intent_events: Sequence[Mapping[str, Any]],
    prefix: str,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    created: list[Mapping[str, Any]] = []
    cancelled: list[Mapping[str, Any]] = []
    consumed: list[Mapping[str, Any]] = []
    buckets = {
        f"{prefix}created": created,
        f"{prefix}cancelled": cancelled,
        f"{prefix}consumed": consumed,
    }
    for item in intent_events:
        bucket = buckets.get(item["event_type"])
        if bucket is not None:
            bucket.append(item)
    return created, cancelled, consumed


def _validate_intent_creation(
    created: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], int, int, int] | None, str | None]:
    if len(created) != 1:
        return None, "intent_creation_conflict"
    creation = created[0]
    created_contracts = _intent_contracts(creation["payload"])
    try:
        expires_at_ms = int(creation["payload"].get("expires_at_ms") or 0)
    except (TypeError, ValueError):
        expires_at_ms = 0
    if created_contracts is None or expires_at_ms <= int(creation["occurred_at_ms"]):
        return None, "intent_contract_invalid"
    return (creation, created_contracts, int(creation["occurred_at_ms"]), expires_at_ms), None


def _validate_intent_cancellation(
    cancelled: Sequence[Mapping[str, Any]],
    created_at_ms: int,
) -> tuple[int | None, str | None]:
    if len(cancelled) > 1:
        return None, "intent_cancellation_conflict"
    cancel_at = int(cancelled[0]["occurred_at_ms"]) if cancelled else None
    if cancel_at is not None and cancel_at < created_at_ms:
        return None, "intent_causality_conflict"
    return cancel_at, None


def _valid_intent_consumption(
    quantity: int | None,
    source_id: str,
    occurred_at_ms: int,
    *,
    created_at_ms: int,
    expires_at_ms: int,
    cancel_at: int | None,
    known_trade_event_ids: set[str],
) -> bool:
    if quantity is None or not source_id or source_id not in known_trade_event_ids:
        return False
    if occurred_at_ms < created_at_ms or occurred_at_ms > expires_at_ms:
        return False
    return cancel_at is None or occurred_at_ms < cancel_at


def _intent_consumption_total(
    consumed: Sequence[Mapping[str, Any]],
    *,
    created_at_ms: int,
    expires_at_ms: int,
    cancel_at: int | None,
    created_contracts: int,
    known_trade_event_ids: set[str],
) -> int | None:
    consumed_contracts = 0
    for item in consumed:
        quantity = _intent_contracts(item["payload"])
        source_id = str(item.get("source_trade_event_id") or "").strip()
        occurred_at_ms = int(item["occurred_at_ms"])
        if not _valid_intent_consumption(
            quantity,
            source_id,
            occurred_at_ms,
            created_at_ms=created_at_ms,
            expires_at_ms=expires_at_ms,
            cancel_at=cancel_at,
            known_trade_event_ids=known_trade_event_ids,
        ):
            return None
        consumed_contracts += quantity
    return None if consumed_contracts > created_contracts else consumed_contracts


def _intent_terminal_status(
    *,
    cancel_at: int | None,
    remaining: int,
    as_of_ms: int,
    expires_at_ms: int,
) -> str:
    if cancel_at is not None:
        return "cancelled"
    if remaining == 0:
        return "consumed"
    if as_of_ms > expires_at_ms:
        return "expired"
    return "active"


def _evaluate_single_intent(
    intent_id: str,
    intent_events: Sequence[Mapping[str, Any]],
    *,
    prefix: str,
    as_of_ms: int,
    known_trade_event_ids: set[str],
) -> tuple[dict[str, Any], str | None]:
    created, cancelled, consumed = _partition_intent_events(intent_events, prefix)
    creation_info, conflict_reason = _validate_intent_creation(created)
    if conflict_reason is not None or creation_info is None:
        return {"intent_id": intent_id, "status": "conflict"}, conflict_reason
    creation, created_contracts, created_at_ms, expires_at_ms = creation_info
    cancel_at, conflict_reason = _validate_intent_cancellation(cancelled, created_at_ms)
    if conflict_reason is not None:
        return {"intent_id": intent_id, "status": "conflict"}, conflict_reason
    consumed_contracts = _intent_consumption_total(
        consumed,
        created_at_ms=created_at_ms,
        expires_at_ms=expires_at_ms,
        cancel_at=cancel_at,
        created_contracts=created_contracts,
        known_trade_event_ids=known_trade_event_ids,
    )
    if consumed_contracts is None:
        return {"intent_id": intent_id, "status": "conflict"}, "intent_consumption_conflict"
    remaining = created_contracts - consumed_contracts
    status = _intent_terminal_status(
        cancel_at=cancel_at,
        remaining=remaining,
        as_of_ms=as_of_ms,
        expires_at_ms=expires_at_ms,
    )
    return {
        "intent_id": intent_id,
        "status": status,
        "created_event_id": creation["event_id"],
        "created_at_ms": created_at_ms,
        "expires_at_ms": expires_at_ms,
        "contracts": created_contracts,
        "consumed_contracts": consumed_contracts,
        "remaining_contracts": remaining,
        "payload": dict(creation["payload"]),
    }, None


def _intent_state(
    events: Sequence[Mapping[str, Any]],
    *,
    as_of_ms: int,
    known_trade_event_ids: set[str],
    direction: str = "call",
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    direction_value = _required_text(direction, "direction").lower()
    if direction_value not in {"call", "put"}:
        raise ValueError("Wheel intent direction must be call or put")
    prefix = f"wheel_{direction_value}_intent_"
    by_intent, reasons = _group_intent_events(events, prefix)
    active: list[str] = []
    summaries: list[dict[str, Any]] = []
    for intent_id in sorted(by_intent):
        summary, conflict_reason = _evaluate_single_intent(
            intent_id,
            by_intent[intent_id],
            prefix=prefix,
            as_of_ms=as_of_ms,
            known_trade_event_ids=known_trade_event_ids,
        )
        if conflict_reason is not None:
            reasons.append(conflict_reason)
        elif summary["status"] == "active":
            active.append(intent_id)
        summaries.append(summary)
    return active, reasons, summaries


def _conflict_resolution_event_index(
    events: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]] | None:
    """Coalesce identical active events; reject conflicting copies of an ID."""
    by_id = {}
    for event in events:
        if event["event_id"] in by_id and by_id[event["event_id"]] != event:
            return None
        by_id[event["event_id"]] = event
    return by_id


def _conflict_resolution_proof_opening(
    proof: Mapping[str, Any], raw: Mapping[str, Any],
    resolution: Mapping[str, Any], conflict: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]], openings: Mapping[str, str],
) -> Mapping[str, Any] | None:
    """Check one proof's eligibility, then resolve its unique same-account opening."""
    if (proof.get("event_type") != "adjust"
            or proof.get("source") not in {"trade_attribution", "wheel_linkage", "post_trade_combo_reconciliation"}
            or raw.get("attribution_origin") != "manual" or not raw.get("actor") or not raw.get("attribution_request_id")
            or not conflict["occurred_at_ms"] <= int(proof.get("event_time_ms") or 0) <= resolution["occurred_at_ms"]
            or _trade_account(proof) != conflict["account"]
            or not set(conflict["payload"].get("candidate_ids") or []) <= set(raw.get("attribution_candidate_ids") or [])):
        return None
    matching = [by_id[key] for key, lot in openings.items() if lot == proof.get("target_lot_id")]
    if len(matching) != 1 or _trade_account(matching[0]) != conflict["account"]:
        return None
    return matching[0]


def _conflict_resolution_manifest_matches(
    manifest: Mapping[str, Any], resolution: Mapping[str, Any], conflict: Mapping[str, Any],
) -> bool:
    """Bind a manifest to this conflict and the recorded resolution identity."""
    if (conflict["event_id"] not in manifest["conflict_event_ids"]
            or manifest["request_id"] != resolution["payload"]["request_id"]
            or manifest["actor"] != resolution["payload"]["actor"]
            or manifest["input_hash"] != resolution["payload"]["input_hash"]
            or manifest["branch_generations"].get(conflict["wheel_branch_id"])
            != resolution["payload"]["branch_generation_hash"]):
        return False
    return True


def _conflict_resolution_decision_replays(
    decision: Mapping[str, Any], ids: Sequence[str], covered: Sequence[str],
    events: Sequence[Mapping[str, Any]],
) -> bool:
    """Require the selected proof IDs, whole-decision acceptance and current after values."""
    expected = {member["proof_event_id"] for member in decision["members"] if member["execution_key"] in covered}
    if set(ids) != expected:
        return False
    accepted: set[str] = set()
    current = lot_strategy_metadata_from_trade_events(events, accepted_proof_event_ids=accepted)
    if not {member["proof_event_id"] for member in decision["members"]} <= accepted:
        return False
    for member in decision["members"]:
        if any(current.get(member["lot_id"], {}).get(key) != value for key, value in member["after"].items()):
            return False
    return True


def _conflict_resolution_manifest_consistent(
    manifest: Any,
    current_decision: Mapping[str, Any] | None,
    resolution: Mapping[str, Any],
    conflict: Mapping[str, Any],
) -> bool:
    if not manifest:
        return False
    if current_decision is not None and current_decision != manifest:
        return False
    return _conflict_resolution_manifest_matches(manifest, resolution, conflict)


def _validate_single_resolution_proof(
    proof_id: Any,
    resolution: Mapping[str, Any],
    conflict: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    openings: Mapping[str, str],
    current_decision: Mapping[str, Any] | None,
) -> tuple[str, Mapping[str, Any]] | None:
    proof = by_id.get(proof_id, {})
    raw = proof.get("raw_payload") or {}
    opening = _conflict_resolution_proof_opening(proof, raw, resolution, conflict, by_id, openings)
    if opening is None:
        return None
    execution_key = execution_identity_from_input(
        (opening.get("raw_payload") or {}).get("execution_input") or {}
    )
    manifest = raw.get("attribution_decision")
    if not _conflict_resolution_manifest_consistent(manifest, current_decision, resolution, conflict):
        return None
    return execution_key, manifest


def _collect_conflict_resolution_proofs(
    resolution: Mapping[str, Any],
    conflict: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[Sequence[Any], list[str], Mapping[str, Any] | None] | None:
    openings = {
        key: lot_id_for_open_event(row)
        for key, row in by_id.items()
        if row.get("event_type") == "open"
    }
    ids = resolution["payload"].get("resolution_evidence_event_ids") or [
        resolution["payload"]["resolution_evidence_event_id"]
    ]
    covered: list[str] = []
    decision: Mapping[str, Any] | None = None
    for proof_id in ids:
        validated = _validate_single_resolution_proof(
            proof_id, resolution, conflict, by_id, openings, decision,
        )
        if validated is None:
            return None
        execution_key, decision = validated
        covered.append(execution_key)
    if len(set(covered)) != len(covered) or set(covered) != set(conflict["payload"]["execution_keys"]):
        return None
    return ids, covered, decision


def _conflict_resolution_has_proof(resolution: Mapping[str, Any], conflict: Mapping[str, Any],
                                   trade_events: Sequence[Mapping[str, Any]]) -> bool:
    events = _active_trade_events(trade_events)
    try:
        by_id = _conflict_resolution_event_index(events)
        if by_id is None:
            return False
        collected = _collect_conflict_resolution_proofs(resolution, conflict, by_id)
        if collected is None:
            return False
        ids, covered, decision = collected
        return not decision or _conflict_resolution_decision_replays(decision, ids, covered, events)
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


_WheelEventNormalizationMemo = dict[int, tuple[Mapping[str, Any], dict[str, Any] | None]]


def _normalize_wheel_event_cached(
    raw: Mapping[str, Any],
    memo: _WheelEventNormalizationMemo | None,
) -> dict[str, Any] | None:
    cached = memo.get(id(raw)) if memo is not None else None
    if cached is None:
        try:
            event = normalize_persisted_wheel_event(raw)
        except (TypeError, ValueError):
            event = None
        if memo is not None:
            # Keep the source alive for the lifetime of this read scope.
            memo[id(raw)] = (raw, event)
    else:
        event = cached[1]
    return event


def _index_effective_wheel_events(
    wheel_events: Sequence[Mapping[str, Any]],
    *,
    as_of_ms: int | None,
    normalization_memo: _WheelEventNormalizationMemo | None,
    invalid_by_group: dict[tuple[str, str], set[str]],
) -> dict[str, dict[str, Any]]:
    """Index first-seen IDs, retaining the earliest recording of each payload."""
    events_by_id: dict[str, dict[str, Any]] = {}
    for raw in wheel_events:
        group = (
            str(raw.get("account") or "").strip().lower(),
            str(
                raw.get("wheel_branch_id")
                or raw.get("stock_lot_id")
                or ""
            ).strip(),
        )
        event = _normalize_wheel_event_cached(raw, normalization_memo)
        if event is None:
            if all(group):
                invalid_by_group[group].add("invalid_wheel_event")
            continue
        if as_of_ms is not None and int(event["occurred_at_ms"]) > int(as_of_ms):
            continue
        previous = events_by_id.get(event["event_id"])
        if previous is not None and previous["payload_hash"] != event["payload_hash"]:
            invalid_by_group[(event["account"], event["wheel_branch_id"])].add(
                "wheel_event_id_conflict"
            )
            invalid_by_group[(previous["account"], previous["wheel_branch_id"])].add(
                "wheel_event_id_conflict"
            )
            continue
        if previous is None or event["recorded_at_ms"] < previous["recorded_at_ms"]:
            events_by_id[event["event_id"]] = event
    return events_by_id


def _wheel_event_voids(
    events_by_id: Mapping[str, dict[str, Any]],
    invalid_by_group: dict[tuple[str, str], set[str]],
) -> tuple[set[str], set[str]]:
    """Collect valid void relations and diagnose invalid targets in their own group."""
    voided_ids: set[str] = set()
    valid_void_ids: set[str] = set()
    for event in events_by_id.values():
        if event["event_type"] != "wheel_event_voided":
            continue
        group = (event["account"], event["wheel_branch_id"])
        target_id = str(event["payload"].get("target_wheel_event_id") or "").strip()
        target = events_by_id.get(target_id)
        if (
            target is None
            or target["event_type"] in {"wheel_event_voided", "wheel_attribution_conflict", "wheel_attribution_conflict_resolved"}
            or (target["account"], target["wheel_branch_id"]) != group
        ):
            invalid_by_group[group].add("wheel_void_target_invalid")
            continue
        voided_ids.add(target_id)
        valid_void_ids.add(event["event_id"])
    return voided_ids, valid_void_ids


def _diagnose_wheel_attribution_conflicts(
    events_by_id: Mapping[str, dict[str, Any]],
    *,
    as_of_ms: int | None,
    known_trade_event_ids: set[str] | None,
    trade_events: Sequence[Mapping[str, Any]],
    conflict_statuses: dict[str, dict[str, Any]] | None,
    invalid_by_group: dict[tuple[str, str], set[str]],
) -> None:
    """Recheck current proofs, then update conflict statuses and blocking errors."""
    trade_events = [row for row in trade_events if as_of_ms is None or int(row.get("event_time_ms") or 0) <= as_of_ms]
    conflicts = {event["event_id"]: event for event in events_by_id.values()
                 if event["event_type"] == "wheel_attribution_conflict"}
    resolved = set()
    invalid_resolutions: dict[str, set[str]] = defaultdict(set)
    for event in events_by_id.values():
        if event["event_type"] != "wheel_attribution_conflict_resolved":
            continue
        target = conflicts.get(event["payload"]["conflict_event_id"])
        group = (event["account"], event["wheel_branch_id"])
        if (target is None or group != (target["account"], target["wheel_branch_id"])
                or event["occurred_at_ms"] < target["occurred_at_ms"]
                or event["payload"]["resolution_evidence_event_id"] not in (known_trade_event_ids or set())
                or not _conflict_resolution_has_proof(event, target, trade_events)):
            if target is not None and group == (target["account"], target["wheel_branch_id"]):
                invalid_resolutions[target["event_id"]].add(event["event_id"])
            else:
                invalid_by_group[group].add("invalid_attribution_conflict_resolution")
        else:
            resolved.add(target["event_id"])
    for event_id, event in conflicts.items():
        if conflict_statuses is not None:
            conflict_statuses[event_id] = {"resolved": event_id in resolved,
                "invalid_resolution_event_ids": sorted(invalid_resolutions[event_id]),
                "execution_keys": list(event["payload"]["execution_keys"])}
        if event_id not in resolved:
            invalid_by_group[(event["account"], event["wheel_branch_id"])].add("strategy_attribution_conflict")
            if invalid_resolutions[event_id]:
                invalid_by_group[(event["account"], event["wheel_branch_id"])].add("invalid_attribution_conflict_resolution")


def effective_wheel_events(
    wheel_events: Sequence[Mapping[str, Any]],
    *,
    as_of_ms: int | None = None,
    known_trade_event_ids: set[str] | None = None,
    trade_events: Sequence[Mapping[str, Any]] = (),
    conflict_statuses: dict[str, dict[str, Any]] | None = None,
    _normalization_memo: _WheelEventNormalizationMemo | None = None,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], set[str]]]:
    invalid_by_group: dict[tuple[str, str], set[str]] = defaultdict(set)
    events_by_id = _index_effective_wheel_events(
        wheel_events,
        as_of_ms=as_of_ms,
        normalization_memo=_normalization_memo,
        invalid_by_group=invalid_by_group,
    )
    voided_ids, valid_void_ids = _wheel_event_voids(events_by_id, invalid_by_group)
    _diagnose_wheel_attribution_conflicts(
        events_by_id,
        as_of_ms=as_of_ms,
        known_trade_event_ids=known_trade_event_ids,
        trade_events=trade_events,
        conflict_statuses=conflict_statuses,
        invalid_by_group=invalid_by_group,
    )
    return (
        [
            event
            for event in events_by_id.values()
            if event["event_id"] not in voided_ids
            and (
                event["event_type"] != "wheel_event_voided"
                or event["event_id"] in valid_void_ids
            )
        ],
        invalid_by_group,
    )


def project_wheel_intents(
    wheel_events: Sequence[Mapping[str, Any]],
    *,
    account: str,
    wheel_branch_id: str,
    direction: str,
    as_of_ms: int,
    known_trade_event_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    account_value = _required_text(account, "account").lower()
    branch_id = _required_text(wheel_branch_id, "wheel_branch_id")
    direction_value = _required_text(direction, "direction").lower()
    if direction_value not in {"call", "put"}:
        raise ValueError("Wheel intent direction must be call or put")
    instant = _positive_int(as_of_ms, "as_of_ms")
    events, _invalid = effective_wheel_events(
        [
            event
            for event in wheel_events
            if str(event.get("account") or "").strip().lower() == account_value
            and str(
                event.get("wheel_branch_id")
                or event.get("stock_lot_id")
                or ""
            ).strip()
            == branch_id
        ],
        as_of_ms=instant,
    )
    _active, _reasons, summaries = _intent_state(
        events,
        as_of_ms=instant,
        known_trade_event_ids=set(known_trade_event_ids or ()),
        direction=direction_value,
    )
    return summaries


def project_wheel_call_intents(
    wheel_events: Sequence[Mapping[str, Any]],
    *,
    account: str,
    lot_id: str,
    as_of_ms: int,
    known_trade_event_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    account_value = _required_text(account, "account").lower()
    stock_lot_value = _required_text(lot_id, "stock_lot_id")
    instant = _positive_int(as_of_ms, "as_of_ms")
    return project_wheel_intents(
        wheel_events,
        account=account_value,
        wheel_branch_id=stock_lot_value,
        direction="call",
        as_of_ms=instant,
        known_trade_event_ids=known_trade_event_ids,
    )


@lru_cache(maxsize=1024)
def _call_linkage_candidate_id(call_open_event_id: str, stock_lot_id: str) -> str:
    digest = canonical_sha256({
        "call_open_event_id": call_open_event_id,
        "stock_lot_id": stock_lot_id,
    })[:24]
    return f"wheel-call-linkage:{digest}"


@lru_cache(maxsize=1024)
def _put_linkage_candidate_id(open_event_id: str, branch_id: str) -> str:
    digest = canonical_sha256({
        "direction": "put",
        "option_open_event_id": open_event_id,
        "wheel_branch_id": branch_id,
    })[:24]
    return f"wheel-put-linkage:{digest}"


def ordinary_attribution_decision(events: Sequence[Mapping[str, Any]], lot_id: str, *,
    metadata: Mapping[str, Mapping[str, Any]], accepted: set[str], allow_rule: bool = False,
) -> dict[str, Any] | None:
    for event in reversed(events):
        raw = event.get("raw_payload") or {}
        if (event.get("event_type") == "adjust" and event.get("target_lot_id") == lot_id
                and any(key in (raw.get("patch") or {}) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS)):
            if "attribution_decision" in raw and event["event_id"] not in accepted:
                continue
            if (event.get("source") == "trade_attribution"
                and (raw.get("attribution_origin") == "manual" or allow_rule
                     and raw.get("attribution_origin") == "rule" and event["event_id"] in accepted
                     and (raw.get("attribution_decision") or {}).get("manual") is False)
                and raw.get("attribution_action") == "ordinary"
                and raw.get("actor") and raw.get("attribution_request_id")):
                if raw.get("attribution_decision"):
                    current = metadata.get(lot_id, {})
                    if any(current.get(key) != raw["patch"].get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS):
                        return None
                return dict(event)
            return None
    return None


def confirmed_ordinary_lot_ids(trade_events: Sequence[Mapping[str, Any]]) -> set[str]:
    """Exclude durable ordinary decisions (manual or verified rule), not inferred CC leg labels."""
    active = sorted(_active_trade_events(trade_events),
                    key=lambda row: (int(row.get("event_time_ms") or 0), str(row.get("event_id") or "")))
    candidates = {str(row.get("target_lot_id") or "") for row in active
                  if row.get("event_type") == "adjust"
                  and (row.get("raw_payload") or {}).get("attribution_action") == "ordinary"
                  and (row.get("raw_payload") or {}).get("attribution_origin") in {"manual", "rule"}}
    if not candidates:
        return set()
    accepted: set[str] = set()
    metadata = lot_strategy_metadata_from_trade_events(active, accepted_proof_event_ids=accepted)
    adjustments_by_lot: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in active:
        lot_id = row.get("target_lot_id")
        if row.get("event_type") == "adjust" and isinstance(lot_id, str) and lot_id in candidates:
            adjustments_by_lot[lot_id].append(row)
    return {lot_id for lot_id in candidates if lot_id and ordinary_attribution_decision(
        adjustments_by_lot[lot_id], lot_id, metadata=metadata, accepted=accepted, allow_rule=True)}


def project_wheel_call_linkage_candidates(
    wheel_batches: Sequence[Mapping[str, Any]],
    unlinked_short_call_lots: Sequence[Mapping[str, Any]],
    rejected_linkages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    effective_linkages, _invalid = effective_wheel_events(rejected_linkages)
    return _project_wheel_call_linkage_candidates(
        wheel_batches, unlinked_short_call_lots, effective_linkages,
    )


def _is_unlinked_short_option(
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    option_type: str,
) -> bool:
    return (
        str(contract_key.get("option_type") or "").strip().lower() == option_type
        and str(fields.get("position_side") or "").strip().lower() == "short"
        and _contracts_open(fields) > 0
        and not strategy_metadata_has_owner(fields)
    )


def _stable_option_snapshot(
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        **{
            key: fields.get(key)
            for key in ("lot_id", "open_event_id", "position_side", "contracts_open", "multiplier")
        },
        "contract_key": {
            key: contract_key.get(key)
            for key in ("account", "underlying_symbol", "option_type", "strike", "expiration_ymd")
        },
    }


def _rejected_call_linkages(
    effective_linkages: Sequence[Mapping[str, Any]],
) -> set[tuple[str, str]]:
    rejected: set[tuple[str, str]] = set()
    for event in effective_linkages:
        if str(event.get("event_type") or "").strip() != "wheel_call_linkage_rejected":
            continue
        payload = event.get("payload") or {}
        rejected.add((
            str(payload.get("call_open_event_id") or "").strip(),
            str(event.get("stock_lot_id") or "").strip(),
        ))
    return rejected


def _index_trusted_call_batches(
    wheel_batches: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]]:
    batches_by_scope: dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    for batch in wheel_batches:
        if batch.get("lifecycle_status") != "active" or batch.get("integrity_status") != "trusted":
            continue
        scope = (
            str(batch.get("account") or "").strip().lower(),
            str(batch.get("symbol") or "").strip().upper(),
        )
        batches_by_scope[scope].append((str(batch.get("stock_lot_id") or "").strip(), batch))
    return batches_by_scope


def _available_call_batch_shares(
    batch: Mapping[str, Any],
    available_by_batch: dict[int, int],
) -> int:
    batch_key = id(batch)
    shares_remaining = available_by_batch.get(batch_key)
    if shares_remaining is None:
        shares_remaining = int(batch.get("shares_remaining")) - int(
            batch.get("active_option_committed_shares") or 0
        )
        available_by_batch[batch_key] = shares_remaining
    return shares_remaining


def _resolve_call_batch_capacity(
    fields: Mapping[str, Any],
    batch: Mapping[str, Any],
    call_size: tuple[int, int, int] | None,
    available_by_batch: dict[int, int],
) -> tuple[tuple[int, int, int] | None, int | None]:
    try:
        if call_size is None:
            contracts = _contracts_open(fields)
            multiplier = int(float(fields.get("multiplier") or 0))
            call_size = (contracts, multiplier, contracts * multiplier)
        shares_remaining = _available_call_batch_shares(batch, available_by_batch)
    except (TypeError, ValueError):
        return call_size, None
    return call_size, shares_remaining


def _validated_call_snapshot(
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    call_lot_id: str,
    call_open_event_id: str,
    *,
    matched_stock_lots: set[str] | None,
    validated_call_inputs: set[tuple[Any, ...]] | None,
) -> dict[str, Any]:
    stable_call = _stable_option_snapshot(fields, contract_key)
    if matched_stock_lots is not None:
        _validate_call_linkage_input(
            stable_call, call_lot_id, call_open_event_id, validated_call_inputs,
        )
    return stable_call


def _record_call_batch_occupancy(
    lot_id: str,
    generation_hash: Any,
    *,
    matched_stock_lots: set[str] | None,
    include_candidates: bool,
) -> bool:
    if matched_stock_lots is None or type(generation_hash) is not str:
        return False
    generation_hash.encode("utf-8")
    lot_id.encode("utf-8")
    # A multi-contract Call may occupy this batch without fitting here in full.
    matched_stock_lots.add(lot_id)
    return not include_candidates


def _build_call_linkage_candidate(
    *,
    account: str,
    symbol: str,
    call_lot_id: str,
    call_open_event_id: str,
    lot_id: str,
    contracts: int,
    multiplier: int,
    required_shares: int,
    stable_call: Mapping[str, Any],
    generation_hash: Any,
) -> dict[str, Any]:
    return {
        "linkage_candidate_id": _call_linkage_candidate_id(call_open_event_id, lot_id),
        "input_snapshot_hash": canonical_sha256(
            {
                "call_record_id": call_lot_id,
                "call": stable_call,
                "stock_lot_id": lot_id,
                "batch_generation_hash": generation_hash,
            }
        ),
        "account": account,
        "symbol": symbol,
        "call_record_id": call_lot_id,
        "call_open_event_id": call_open_event_id,
        "stock_lot_id": lot_id,
        "contracts": contracts,
        "multiplier": multiplier,
        "required_shares": required_shares,
        "batch_generation_hash": generation_hash,
    }


def _match_call_lot_to_batches(
    *,
    account: str,
    symbol: str,
    call_lot_id: str,
    call_open_event_id: str,
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    scoped_batches: Sequence[tuple[str, Mapping[str, Any]]],
    rejected: set[tuple[str, str]],
    available_by_batch: dict[int, int],
    matched_stock_lots: set[str] | None,
    include_candidates: bool,
    validated_call_inputs: set[tuple[Any, ...]] | None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    stable_call: dict[str, Any] | None = None
    call_size: tuple[int, int, int] | None = None
    for lot_id, batch in scoped_batches:
        if (call_open_event_id, lot_id) in rejected:
            continue
        call_size, shares_remaining = _resolve_call_batch_capacity(
            fields, batch, call_size, available_by_batch,
        )
        if shares_remaining is None:
            continue
        contracts, multiplier, required_shares = call_size  # type: ignore[misc]
        if required_shares <= 0 or shares_remaining < multiplier:
            continue
        if stable_call is None:
            stable_call = _validated_call_snapshot(
                fields,
                contract_key,
                call_lot_id,
                call_open_event_id,
                matched_stock_lots=matched_stock_lots,
                validated_call_inputs=validated_call_inputs,
            )
        generation_hash = batch.get("batch_generation_hash")
        if _record_call_batch_occupancy(
            lot_id,
            generation_hash,
            matched_stock_lots=matched_stock_lots,
            include_candidates=include_candidates,
        ):
            continue
        if shares_remaining < required_shares:
            continue
        candidates.append(
            _build_call_linkage_candidate(
                account=account,
                symbol=symbol,
                call_lot_id=call_lot_id,
                call_open_event_id=call_open_event_id,
                lot_id=lot_id,
                contracts=contracts,
                multiplier=multiplier,
                required_shares=required_shares,
                stable_call=stable_call,
                generation_hash=generation_hash,
            )
        )
    return candidates


def _project_wheel_call_linkage_candidates(
    wheel_batches: Sequence[Mapping[str, Any]],
    unlinked_short_call_lots: Sequence[Mapping[str, Any]],
    effective_linkages: Sequence[Mapping[str, Any]],
    *,
    _matched_stock_lots: set[str] | None = None,
    _include_candidates: bool = False,
    _validated_call_inputs: set[tuple[Any, ...]] | None = None,
) -> list[dict[str, Any]]:
    rejected = _rejected_call_linkages(effective_linkages)
    candidates: list[dict[str, Any]] = []
    batches_by_scope: dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]] | None = None
    available_by_batch: dict[int, int] = {}
    for row in unlinked_short_call_lots:
        fields = _lot_fields(row)
        contract_key = lot_contract_key(fields)
        if not _is_unlinked_short_option(fields, contract_key, "call"):
            continue
        call_lot_id = _required_text(row.get("record_id"), "call_record_id")
        call_open_event_id = _required_text(
            fields.get("open_event_id"),
            "call_open_event_id",
        )
        account = str(contract_key.get("account") or "").strip().lower()
        symbol = str(contract_key.get("underlying_symbol") or "").strip().upper()
        if batches_by_scope is None:
            batches_by_scope = _index_trusted_call_batches(wheel_batches)
        candidates.extend(
            _match_call_lot_to_batches(
                account=account,
                symbol=symbol,
                call_lot_id=call_lot_id,
                call_open_event_id=call_open_event_id,
                fields=fields,
                contract_key=contract_key,
                scoped_batches=batches_by_scope.get((account, symbol), ()),
                rejected=rejected,
                available_by_batch=available_by_batch,
                matched_stock_lots=_matched_stock_lots,
                include_candidates=_include_candidates,
                validated_call_inputs=_validated_call_inputs,
            )
        )
    return sorted(
        candidates,
        key=lambda item: (
            str(item["account"]),
            str(item["symbol"]),
            str(item["call_record_id"]),
            str(item["stock_lot_id"]),
        ),
    )


def _validate_call_linkage_input(
    stable_call: dict[str, Any], lot_id: str, open_event_id: str,
    validated: set[tuple[Any, ...]] | None,
) -> None:
    key = None
    if validated is not None:
        contracts = stable_call["contracts_open"]
        multiplier = stable_call["multiplier"]
        texts = (
            lot_id, open_event_id, stable_call["lot_id"], stable_call["open_event_id"],
            stable_call["position_side"], *stable_call["contract_key"].values(),
        )
        if type(contracts) is int and type(multiplier) is int and all(
            type(value) is str or value is None for value in texts
        ):
            context = repr(getcontext())
            key = (context, contracts, multiplier, *texts)
            if key in validated:
                return
    canonical_json_bytes(stable_call)
    lot_id.encode("utf-8")
    open_event_id.encode("utf-8")
    # Preserve Decimal flags as well as traps when a validation rounds.
    if key is not None and validated is not None and repr(getcontext()) == key[0]:
        validated.add(key)


def _index_call_branches(
    wheel_branches: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    call_branches = [
        row
        for row in wheel_branches
        if str(row.get("direction") or "call").strip().lower() == "call"
    ]
    call_branch_by_stock_lot = {
        str(row.get("stock_lot_id") or ""): row for row in call_branches
    }
    return call_branches, call_branch_by_stock_lot


def _project_call_branch_linkage_candidates(
    call_branches: Sequence[Mapping[str, Any]],
    call_branch_by_stock_lot: Mapping[str, Mapping[str, Any]],
    unlinked_short_option_lots: Sequence[Mapping[str, Any]],
    effective_linkages: Sequence[Mapping[str, Any]],
    *,
    matched_stock_lots: set[str] | None,
    include_candidates: bool,
    validated_call_inputs: set[tuple[Any, ...]] | None,
) -> list[dict[str, Any]]:
    raw_candidates = _project_wheel_call_linkage_candidates(
        call_branches,
        unlinked_short_option_lots,
        effective_linkages,
        _matched_stock_lots=matched_stock_lots,
        _include_candidates=include_candidates,
        _validated_call_inputs=validated_call_inputs,
    )
    return [
        {
            **item,
            "direction": "call",
            "wheel_branch_id": str(
                call_branch_by_stock_lot[item["stock_lot_id"]].get("wheel_branch_id")
                or item["stock_lot_id"]
            ),
            "option_record_id": item["call_record_id"],
            "option_open_event_id": item["call_open_event_id"],
            "batch_generation_hash": item.get("batch_generation_hash"),
        }
        for item in raw_candidates
    ]


def _rejected_put_linkages(
    effective_linkages: Sequence[Mapping[str, Any]],
) -> set[tuple[str, str]]:
    rejected: set[tuple[str, str]] = set()
    for event in effective_linkages:
        if str(event.get("event_type") or "").strip() != "wheel_put_linkage_rejected":
            continue
        payload = event.get("payload") or {}
        open_event_id = str(
            payload.get("option_open_event_id")
            or payload.get("put_open_event_id")
            or ""
        ).strip()
        rejected.add((open_event_id, str(event.get("wheel_branch_id") or "").strip()))
    return rejected


def _index_trusted_put_branches(
    wheel_branches: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    put_branches_by_resource: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for branch in wheel_branches:
        if (
            str(branch.get("direction") or "").strip().lower() != "put"
            or branch.get("lifecycle_status") != "active"
            or branch.get("integrity_status") != "trusted"
        ):
            continue
        resource = (
            str(branch.get("account") or "").strip().lower(),
            str(branch.get("symbol") or "").strip().upper(),
        )
        put_branches_by_resource[resource].append(branch)
    return put_branches_by_resource


def _parse_put_linkage_capacity(
    fields: Mapping[str, Any],
    branch: Mapping[str, Any],
) -> tuple[int, int, int, int] | None:
    try:
        contracts = _contracts_open(fields)
        multiplier = int(float(fields.get("multiplier") or 0))
        remaining = (
            int(branch.get("remaining_contracts") or 0)
            - int(branch.get("active_option_committed_contracts") or 0)
        )
        branch_multiplier = int(branch.get("multiplier") or 0)
    except (TypeError, ValueError):
        return None
    return contracts, multiplier, remaining, branch_multiplier


def _build_put_linkage_candidate(
    *,
    account: str,
    symbol: str,
    lot_id: str,
    open_event_id: str,
    branch_id: str,
    contracts: int,
    multiplier: int,
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    branch: Mapping[str, Any],
) -> dict[str, Any]:
    generation_hash = str(branch.get("batch_generation_hash") or "")
    return {
        "linkage_candidate_id": _put_linkage_candidate_id(open_event_id, branch_id),
        "input_snapshot_hash": canonical_sha256(
            {
                "option_record_id": lot_id,
                "option": _stable_option_snapshot(fields, contract_key),
                "wheel_branch_id": branch_id,
                "batch_generation_hash": generation_hash,
            }
        ),
        "account": account,
        "symbol": symbol,
        "direction": "put",
        "option_record_id": lot_id,
        "option_open_event_id": open_event_id,
        "wheel_branch_id": branch_id,
        "contracts": contracts,
        "multiplier": multiplier,
        "cash_reservation_amount": float(contract_key.get("strike") or 0)
        * contract_share_quantity(contracts, multiplier),
        "cash_reservation_currency": str(
            fields.get("currency") or branch.get("currency") or ""
        ).strip().upper(),
        "batch_generation_hash": generation_hash,
    }


def _match_put_lot_to_branches(
    *,
    account: str,
    symbol: str,
    lot_id: str,
    open_event_id: str,
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    scoped_branches: Sequence[Mapping[str, Any]],
    rejected: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for branch in scoped_branches:
        branch_id = str(branch.get("wheel_branch_id") or "").strip()
        if (open_event_id, branch_id) in rejected:
            continue
        parsed = _parse_put_linkage_capacity(fields, branch)
        if parsed is None:
            continue
        contracts, multiplier, remaining, branch_multiplier = parsed
        if not (0 < contracts <= remaining and multiplier > 0 and multiplier == branch_multiplier):
            continue
        candidates.append(
            _build_put_linkage_candidate(
                account=account,
                symbol=symbol,
                lot_id=lot_id,
                open_event_id=open_event_id,
                branch_id=branch_id,
                contracts=contracts,
                multiplier=multiplier,
                fields=fields,
                contract_key=contract_key,
                branch=branch,
            )
        )
    return candidates


def _project_wheel_put_linkage_candidates(
    wheel_branches: Sequence[Mapping[str, Any]],
    unlinked_short_option_lots: Sequence[Mapping[str, Any]],
    effective_linkages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rejected = _rejected_put_linkages(effective_linkages)
    put_branches_by_resource = _index_trusted_put_branches(wheel_branches)
    put_candidates: list[dict[str, Any]] = []
    for row in unlinked_short_option_lots:
        fields = _lot_fields(row)
        contract_key = lot_contract_key(fields)
        if not _is_unlinked_short_option(fields, contract_key, "put"):
            continue
        lot_id = _required_text(row.get("record_id"), "option_record_id")
        open_event_id = _required_text(
            fields.get("open_event_id"),
            "option_open_event_id",
        )
        account = str(contract_key.get("account") or "").strip().lower()
        symbol = str(contract_key.get("underlying_symbol") or "").strip().upper()
        put_candidates.extend(
            _match_put_lot_to_branches(
                account=account,
                symbol=symbol,
                lot_id=lot_id,
                open_event_id=open_event_id,
                fields=fields,
                contract_key=contract_key,
                scoped_branches=put_branches_by_resource.get((account, symbol), ()),
                rejected=rejected,
            )
        )
    return put_candidates


def _record_unresolved_linkage_branches(
    unresolved_branch_ids: set[str],
    *,
    matched_stock_lots: set[str] | None,
    call_branch_by_stock_lot: Mapping[str, Mapping[str, Any]],
    candidates: Sequence[Mapping[str, Any]],
) -> None:
    if matched_stock_lots:
        unresolved_branch_ids.update(
            str(call_branch_by_stock_lot[lot_id].get("wheel_branch_id") or lot_id).strip()
            for lot_id in matched_stock_lots
        )
    unresolved_branch_ids.update(
        str(item["wheel_branch_id"]).strip() for item in candidates
    )
    unresolved_branch_ids.discard("")


def _linkage_candidate_sort_key(item: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(item.get("account") or ""),
        str(item.get("symbol") or ""),
        str(item.get("direction") or ""),
        str(item.get("option_record_id") or ""),
        str(item.get("wheel_branch_id") or ""),
    )


def project_wheel_linkage_candidates(
    wheel_branches: Sequence[Mapping[str, Any]],
    unlinked_short_option_lots: Sequence[Mapping[str, Any]],
    rejected_linkages: Sequence[Mapping[str, Any]],
    *,
    _unresolved_branch_ids: set[str] | None = None,
    _include_candidates: bool = False,
    _validated_call_inputs: set[tuple[Any, ...]] | None = None,
    _normalization_memo: _WheelEventNormalizationMemo | None = None,
) -> list[dict[str, Any]]:
    """Return deterministic Call and Put linkage choices without guessing."""

    call_branches, call_branch_by_stock_lot = _index_call_branches(wheel_branches)
    matched_stock_lots: set[str] | None = set() if _unresolved_branch_ids is not None else None
    effective_linkages, _invalid = effective_wheel_events(
        rejected_linkages,
        _normalization_memo=_normalization_memo,
    )
    call_candidates = _project_call_branch_linkage_candidates(
        call_branches,
        call_branch_by_stock_lot,
        unlinked_short_option_lots,
        effective_linkages,
        matched_stock_lots=matched_stock_lots,
        include_candidates=_include_candidates,
        validated_call_inputs=_validated_call_inputs,
    )
    put_candidates = _project_wheel_put_linkage_candidates(
        wheel_branches,
        unlinked_short_option_lots,
        effective_linkages,
    )
    combined = [*call_candidates, *put_candidates]
    if _unresolved_branch_ids is not None:
        _record_unresolved_linkage_branches(
            _unresolved_branch_ids,
            matched_stock_lots=matched_stock_lots,
            call_branch_by_stock_lot=call_branch_by_stock_lot,
            candidates=combined,
        )
        if not _include_candidates:
            return []
    return sorted(combined, key=_linkage_candidate_sort_key)


_LEGACY_CONFLICT_REASON_CODES = frozenset(
    {
        "invalid_wheel_event",
        "wheel_start_stock_lot_mismatch",
        "manual_end_has_active_call_or_intent",
        "called_away_stock_not_zero",
        "called_away_event_missing",
    }
)
_ASSIGNED_STOCK_CONFLICT_REVIEW_STATUSES = frozenset(
    {
        "source_conflict",
        "incomplete_inventory_basis",
        "manual_review_required",
        "missing_stock_settlement",
    }
)
_LEGACY_GENERATION_EVENT_KEYS = (
    "event_id",
    "account",
    "stock_lot_id",
    "event_type",
    "occurred_at_ms",
    "intent_id",
    "source_trade_event_id",
    "payload",
    "payload_hash",
)


def _group_legacy_wheel_events(
    effective_events: Sequence[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    legacy_groups = {
        (event["account"], event["stock_lot_id"])
        for event in effective_events
        if event["event_schema_version"] == WHEEL_EVENT_SCHEMA_V1
    }
    for event in effective_events:
        is_legacy_conflict = (
            event["event_type"]
            in {"wheel_attribution_conflict", "wheel_attribution_conflict_resolved"}
            and (event["account"], event["wheel_branch_id"]) in legacy_groups
        )
        if event["event_schema_version"] != WHEEL_EVENT_SCHEMA_V1 and not is_legacy_conflict:
            continue
        grouped[(event["account"], event["wheel_branch_id"])].append(event)
    return grouped


def _is_strategy_metadata_only_adjustment(row: Mapping[str, Any]) -> bool:
    if row.get("event_type") != "adjust":
        return False
    patch = (row.get("raw_payload") or {}).get("patch")
    if not isinstance(patch, Mapping):
        return False
    patch_keys = set(patch)
    return bool(patch_keys.intersection(STRATEGY_METADATA_KEYS)) and patch_keys <= {
        *STRATEGY_METADATA_KEYS,
        "last_action_at",
    }


def _build_legacy_generation_trade_events(
    trade_events: Sequence[Mapping[str, Any]],
    active_trade_events: Sequence[dict[str, Any]],
    strategy_trade_events: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    strategy_adjustment_ids = {
        row["event_id"]
        for row in trade_events
        if _is_strategy_metadata_only_adjustment(row)
    }
    combined = [
        row
        for row in active_trade_events
        if row["event_id"] not in strategy_adjustment_ids
    ] + [
        row
        for row in strategy_trade_events
        if row["event_id"] in strategy_adjustment_ids
    ]
    return sorted(
        combined,
        key=lambda row: (int(row.get("event_time_ms") or 0), str(row.get("event_id") or "")),
    )


def _prepare_legacy_trade_facts(
    trade_events: Sequence[Mapping[str, Any]],
    instant: int,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    # Strategy evidence is historical; economic corrections still use the full log.
    strategy_trade_events = _active_trade_events(
        [row for row in trade_events if int(row.get("event_time_ms") or 0) <= instant]
    )
    active_trade_events = _active_trade_events(trade_events)
    generation_trade_events = _build_legacy_generation_trade_events(
        trade_events,
        active_trade_events,
        strategy_trade_events,
    )
    trade_by_id: dict[str, dict[str, Any]] = {}
    for row in active_trade_events:
        event_id = str(row.get("event_id") or "").strip()
        if event_id:
            trade_by_id[event_id] = row
    return strategy_trade_events, active_trade_events, generation_trade_events, trade_by_id


def _legacy_batch_raw_symbol(
    stock_row: Mapping[str, Any] | None,
    start_trade: Mapping[str, Any] | None,
) -> str:
    stock_symbol = stock_row.get("symbol") if stock_row is not None else None
    return str(stock_symbol or _trade_symbol(start_trade or {}))


def _index_legacy_stock_facts(
    assigned_stock_projection: Mapping[str, Any],
) -> tuple[dict[str, list[Mapping[str, Any]]], list[Mapping[str, Any]]]:
    all_stock_rows = assigned_stock_projection.get("_all_assigned_stock_lots")
    if not isinstance(all_stock_rows, Sequence):
        all_stock_rows = assigned_stock_projection.get("assigned_stock_lots") or []
    stock_rows_by_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in all_stock_rows:
        if not isinstance(row, Mapping):
            continue
        stock_lot_id = str(row.get("stock_lot_id") or "").strip()
        if stock_lot_id:
            stock_rows_by_id[stock_lot_id].append(row)
    review_rows = [
        row
        for row in assigned_stock_projection.get("assigned_stock_review_rows") or []
        if isinstance(row, Mapping)
    ]
    return stock_rows_by_id, review_rows


def _is_valid_legacy_start_trade(
    account: str,
    start_trade_id: str,
    start_trade: Mapping[str, Any] | None,
) -> bool:
    if not start_trade_id or start_trade is None:
        return False
    return (
        _event_type(start_trade) == "assignment"
        and _trade_account(start_trade) == account
        and _trade_option_type(start_trade) == "put"
        and _trade_position_side(start_trade) == "short"
    )


def _parse_legacy_stock_shares(
    stock_row: Mapping[str, Any] | None,
) -> tuple[int | None, set[str]]:
    if stock_row is None:
        return None, set()
    try:
        shares_remaining = int(stock_row.get("shares_remaining"))
    except (TypeError, ValueError):
        return None, {"assigned_stock_shares_unavailable"}
    if shares_remaining < 0:
        return shares_remaining, {"assigned_stock_shares_conflict"}
    return shares_remaining, set()


def _parse_legacy_start_multiplier(
    start_trade: Mapping[str, Any] | None,
) -> tuple[int | None, set[str]]:
    multiplier = None
    if start_trade is not None:
        try:
            multiplier = int(float(start_trade.get("multiplier") or 0))
        except (TypeError, ValueError):
            multiplier = None
    if multiplier is None or multiplier <= 0:
        return multiplier, {"contract_multiplier_unavailable"}
    return multiplier, set()


def _validate_legacy_batch_start(
    account: str,
    lot_id: str,
    batch_events: Sequence[dict[str, Any]],
    stock_rows_by_id: Mapping[str, Sequence[Mapping[str, Any]]],
    trade_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
    Mapping[str, Any] | None,
    str,
    Mapping[str, Any] | None,
    int | None,
    int | None,
    set[str],
] | None:
    starts = [item for item in batch_events if item["event_type"] == "wheel_started"]
    if not starts:
        return None
    reasons: set[str] = set()
    if len(starts) != 1:
        reasons.add("wheel_start_conflict")
    start = starts[0]
    terminals = [
        item
        for item in batch_events
        if item["event_type"] in {"wheel_called_away", "wheel_manual_ended"}
    ]
    if len(terminals) > 1:
        reasons.add("wheel_terminal_conflict")

    stock_matches = stock_rows_by_id.get(lot_id, ())
    stock_row = stock_matches[0] if len(stock_matches) == 1 else None
    if len(stock_matches) > 1:
        reasons.add("assigned_stock_lot_conflict")
    start_trade_id = str(start.get("source_trade_event_id") or "").strip()
    start_trade = trade_by_id.get(start_trade_id)
    if not _is_valid_legacy_start_trade(account, start_trade_id, start_trade):
        reasons.add("wheel_start_source_invalid")
    if (
        stock_row is not None
        and str(stock_row.get("source_assignment_event_id") or "") != start_trade_id
    ):
        reasons.add("wheel_start_stock_lot_mismatch")

    shares_remaining, share_reasons = _parse_legacy_stock_shares(stock_row)
    multiplier, multiplier_reasons = _parse_legacy_start_multiplier(start_trade)
    reasons.update(share_reasons)
    reasons.update(multiplier_reasons)
    return (
        start,
        terminals,
        stock_row,
        start_trade_id,
        start_trade,
        shares_remaining,
        multiplier,
        reasons,
    )


def _is_valid_legacy_wheel_call_lot(
    call_key: Mapping[str, Any],
    fields: Mapping[str, Any],
) -> bool:
    return (
        str(fields.get("strategy") or "").strip().lower() == "wheel"
        and str(fields.get("leg_role") or "").strip().lower() == "wheel_call"
        and not str(fields.get("strategy_group_id") or "").strip()
        and str(call_key.get("option_type") or "").strip().lower() == "call"
        and str(fields.get("position_side") or "").strip().lower() == "short"
    )


def _compute_legacy_call_commitment(
    lot_id: str,
    linked_lots: Sequence[tuple[str, dict[str, Any]]],
    pending_settlement_lot_ids: set[str],
    assignment_ids_by_lot: Mapping[str, set[str]],
    shares_remaining: int | None,
) -> tuple[list[str], set[str], int, set[str]]:
    reasons: set[str] = set()
    active_call_lot_ids = sorted(
        call_lot_id
        for call_lot_id, fields in linked_lots
        if _call_allocation_held(call_lot_id, fields, pending_settlement_lot_ids)
    )
    assignment_ids = {
        assignment_id
        for call_lot_id, _fields in linked_lots
        for assignment_id in assignment_ids_by_lot.get(call_lot_id, ())
    }
    if any(
        _call_settlement_allocation_pending(call_lot_id, fields, pending_settlement_lot_ids)
        for call_lot_id, fields in linked_lots
    ):
        reasons.add("wheel_call_settlement_allocation_pending")

    locked_shares = 0
    for call_lot_id, fields in linked_lots:
        if not _call_allocation_held(call_lot_id, fields, pending_settlement_lot_ids):
            continue
        try:
            contracts = _call_contracts_for_branch(fields, branch_id=lot_id, stock_lot_id=lot_id)
            locked_shares += contract_share_quantity(contracts, fields.get("multiplier"))
        except (TypeError, ValueError):
            reasons.add("wheel_call_multiplier_invalid")
    if shares_remaining is not None and locked_shares > shares_remaining:
        reasons.add("wheel_call_overcovers_batch")
    return active_call_lot_ids, assignment_ids, locked_shares, reasons


def _collect_legacy_linked_calls(
    lot_id: str,
    lots: Iterable[_LotRow],
    pending_settlement_lot_ids: set[str],
    assignment_ids_by_lot: Mapping[str, set[str]],
    shares_remaining: int | None,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str], set[str], int, set[str]]:
    linked_lots: list[tuple[str, dict[str, Any]]] = []
    reasons: set[str] = set()
    for call_lot_id, fields in lots:
        call_key = lot_contract_key(fields)
        if _call_contracts_for_branch(fields, branch_id=lot_id, stock_lot_id=lot_id) is None:
            continue
        if not _is_valid_legacy_wheel_call_lot(call_key, fields):
            reasons.add("wheel_call_linkage_conflict")
            continue
        linked_lots.append((call_lot_id, fields))

    active_call_lot_ids, assignment_ids, locked_shares, commit_reasons = (
        _compute_legacy_call_commitment(
            lot_id,
            linked_lots,
            pending_settlement_lot_ids,
            assignment_ids_by_lot,
            shares_remaining,
        )
    )
    reasons.update(commit_reasons)
    return linked_lots, active_call_lot_ids, assignment_ids, locked_shares, reasons


def _legacy_unowned_short_calls(
    lots: Sequence[_LotRow], ordinary_lot_ids: set[str],
) -> list[_LotRow]:
    candidates: list[_LotRow] = []
    for call_lot_id, fields in lots:
        contract = lot_contract_key(fields)
        if (str(contract.get("option_type") or "").strip().lower() == "call"
                and str(fields.get("position_side") or "").strip().lower() == "short"
                and _contracts_open(fields) > 0
                and not strategy_metadata_has_owner(fields)
                and call_lot_id not in ordinary_lot_ids):
            candidates.append((call_lot_id, fields))
    return candidates


def _collect_legacy_unresolved_calls(
    lots: Sequence[tuple[str, dict[str, Any]]],
    batch_events: Sequence[Mapping[str, Any]],
    shares_remaining: int | None,
    locked_shares: int,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    rejected_call_event_ids = {
        str((item.get("payload") or {}).get("call_open_event_id") or "").strip()
        for item in batch_events
        if item["event_type"] == "wheel_call_linkage_rejected"
    }
    unresolved_lots: list[tuple[str, dict[str, Any]]] = []
    for call_lot_id, fields in lots:
        if str(fields.get("open_event_id") or "").strip() in rejected_call_event_ids:
            continue
        try:
            call_multiplier = int(float(fields.get("multiplier") or 0))
            required = _contracts_open(fields) * call_multiplier
        except (TypeError, ValueError):
            continue
        if (
            shares_remaining is not None
            and required > 0
            and 0 < call_multiplier <= shares_remaining - locked_shares
        ):
            unresolved_lots.append((call_lot_id, fields))
    unresolved_call_lot_ids = sorted(call_lot_id for call_lot_id, _fields in unresolved_lots)
    return unresolved_lots, unresolved_call_lot_ids


def _compute_legacy_intent_reserved_shares(
    intent_summaries: Sequence[Mapping[str, Any]],
) -> tuple[int | None, set[str]]:
    reasons: set[str] = set()
    try:
        reserved_shares: int | None = sum(
            contract_share_quantity(
                item.get("remaining_contracts"),
                (item.get("payload") or {}).get("multiplier"),
            )
            for item in intent_summaries
            if item.get("status") == "active"
        )
    except (TypeError, ValueError):
        reserved_shares = None
        reasons.add("wheel_intent_units_invalid")
    if any(item.get("status") == "conflict" for item in intent_summaries):
        reserved_shares = None
    return reserved_shares, reasons


def _has_assigned_stock_review_conflict(
    lot_id: str,
    review_rows: Sequence[Mapping[str, Any]],
) -> bool:
    for review in review_rows:
        if (
            str(review.get("stock_lot_id") or "").strip() == lot_id
            and str(review.get("status") or "") in _ASSIGNED_STOCK_CONFLICT_REVIEW_STATUSES
        ):
            return True
    return False


def _validate_legacy_terminal_events(
    terminals: Sequence[dict[str, Any]],
    assignment_ids: set[str],
    active_call_lot_ids: Sequence[str],
    active_intent_ids: Sequence[str],
    shares_remaining: int | None,
) -> set[str]:
    reasons: set[str] = set()
    called_events = [item for item in terminals if item["event_type"] == "wheel_called_away"]
    manual_events = [item for item in terminals if item["event_type"] == "wheel_manual_ended"]
    if called_events:
        source_id = str(called_events[0].get("source_trade_event_id") or "").strip()
        if source_id not in assignment_ids:
            reasons.add("wheel_called_away_source_invalid")
        if shares_remaining != 0:
            reasons.add("called_away_stock_not_zero")
    elif shares_remaining == 0 and assignment_ids:
        reasons.add("called_away_event_missing")
    if manual_events and (active_call_lot_ids or active_intent_ids):
        reasons.add("manual_end_has_active_call_or_intent")
    return reasons


def _validate_legacy_batch_terminals_and_intents(
    lot_id: str,
    batch_events: Sequence[dict[str, Any]],
    terminals: Sequence[dict[str, Any]],
    assignment_ids: set[str],
    active_call_lot_ids: Sequence[str],
    shares_remaining: int | None,
    review_rows: Sequence[Mapping[str, Any]],
    instant: int,
    known_trade_event_ids: set[str],
) -> tuple[list[str], int | None, set[str]]:
    active_intent_ids, intent_reasons, intent_summaries = _intent_state(
        batch_events,
        as_of_ms=instant,
        known_trade_event_ids=known_trade_event_ids,
    )
    reasons = set(intent_reasons)
    reasons.update(
        _validate_legacy_terminal_events(
            terminals,
            assignment_ids,
            active_call_lot_ids,
            active_intent_ids,
            shares_remaining,
        )
    )
    if _has_assigned_stock_review_conflict(lot_id, review_rows):
        reasons.add("assigned_stock_projection_conflict")

    reserved_shares, reserve_reasons = _compute_legacy_intent_reserved_shares(intent_summaries)
    reasons.update(reserve_reasons)
    return active_intent_ids, reserved_shares, reasons


def _is_legacy_conflict_reason(reason: str) -> bool:
    return (
        reason.endswith("conflict")
        or reason.endswith("_invalid")
        or reason in _LEGACY_CONFLICT_REASON_CODES
    )


def _derive_legacy_lifecycle_status(
    terminals: Sequence[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    terminal = terminals[0] if len(terminals) == 1 else None
    if terminal is None:
        return "active", None
    if terminal["event_type"] == "wheel_called_away":
        return "called_away", terminal
    if terminal["event_type"] == "wheel_manual_ended":
        return "manual_ended", terminal
    return "active", terminal


def _derive_legacy_batch_status_and_phase(
    reasons: set[str],
    terminals: Sequence[dict[str, Any]],
    stock_row: Mapping[str, Any] | None,
    shares_remaining: int | None,
    multiplier: int | None,
    unresolved_call_lot_ids: Sequence[str],
    active_call_lot_ids: Sequence[str],
    active_intent_ids: Sequence[str],
) -> tuple[str, str, str | None, dict[str, Any] | None]:
    integrity_status = (
        "conflict" if any(_is_legacy_conflict_reason(reason) for reason in reasons) else "trusted"
    )
    lifecycle_status, terminal = _derive_legacy_lifecycle_status(terminals)
    if integrity_status == "conflict" or lifecycle_status != "active":
        return integrity_status, lifecycle_status, None, terminal
    if unresolved_call_lot_ids:
        return integrity_status, lifecycle_status, "linkage_unresolved", terminal
    if active_call_lot_ids:
        return integrity_status, lifecycle_status, "call_open", terminal
    if active_intent_ids:
        return integrity_status, lifecycle_status, "call_pending", terminal
    if shares_remaining is not None and multiplier is not None and shares_remaining < multiplier:
        return integrity_status, lifecycle_status, "residual_stock", terminal
    if stock_row is None or shares_remaining is None or multiplier is None:
        return integrity_status, lifecycle_status, "data_unavailable", terminal
    return integrity_status, lifecycle_status, "ready", terminal


def _compute_legacy_batch_generation_hash(
    *,
    account: str,
    lot_id: str,
    batch_events: Sequence[dict[str, Any]],
    start_trade_id: str,
    stock_row: Mapping[str, Any] | None,
    linked_lots: Sequence[tuple[str, dict[str, Any]]],
    unresolved_lots: Sequence[tuple[str, dict[str, Any]]],
    assignment_ids: set[str],
    generation_trade_index: Mapping[tuple[str, str], Mapping[int, dict[str, Any]]],
) -> str:
    all_batch_lots = [*linked_lots, *unresolved_lots]
    related_lot_ids = {call_lot_id for call_lot_id, _fields in all_batch_lots}
    related_trade_ids = {
        start_trade_id,
        *assignment_ids,
        *{str(fields.get("open_event_id") or "").strip() for _lot_id, fields in linked_lots},
        *{str(item.get("source_trade_event_id") or "").strip() for item in batch_events},
    }
    related_trades: dict[int, dict[str, Any]] = {}
    for event_id in related_trade_ids:
        related_trades.update(generation_trade_index.get(("event_id", event_id), {}))
    for target_lot_id in related_lot_ids:
        related_trades.update(generation_trade_index.get(("target_lot_id", target_lot_id), {}))
    generation_payload = {
        "schema_version": WHEEL_PROJECTION_SCHEMA,
        "account": account,
        "stock_lot_id": lot_id,
        "wheel_events": [
            {key: event.get(key) for key in _LEGACY_GENERATION_EVENT_KEYS}
            for event in batch_events
        ],
        "position_lots": [
            {"record_id": call_lot_id, "fields": fields}
            for call_lot_id, fields in all_batch_lots
        ],
        "trade_events": [related_trades[index] for index in sorted(related_trades)],
        "assigned_stock": _stable_stock_fact(stock_row),
    }
    return canonical_sha256(generation_payload)


def _build_legacy_batch_result(
    *,
    account: str,
    lot_id: str,
    instant: int,
    batch_events: Sequence[dict[str, Any]],
    start: Mapping[str, Any],
    start_trade_id: str,
    start_trade: Mapping[str, Any] | None,
    stock_row: Mapping[str, Any] | None,
    shares_remaining: int | None,
    linked_lots: Sequence[tuple[str, dict[str, Any]]],
    unresolved_lots: Sequence[tuple[str, dict[str, Any]]],
    active_call_lot_ids: list[str],
    unresolved_call_lot_ids: list[str],
    assignment_ids: set[str],
    locked_shares: int,
    active_intent_ids: list[str],
    reserved_shares: int | None,
    reasons: set[str],
    integrity_status: str,
    lifecycle_status: str,
    phase: str | None,
    terminal: Mapping[str, Any] | None,
    generation_trade_index: Mapping[tuple[str, str], Mapping[int, dict[str, Any]]],
    include_projection_hash: bool,
) -> dict[str, Any]:
    batch_generation_hash = _compute_legacy_batch_generation_hash(
        account=account,
        lot_id=lot_id,
        batch_events=batch_events,
        start_trade_id=start_trade_id,
        stock_row=stock_row,
        linked_lots=linked_lots,
        unresolved_lots=unresolved_lots,
        assignment_ids=assignment_ids,
        generation_trade_index=generation_trade_index,
    )
    symbol = _legacy_batch_raw_symbol(stock_row, start_trade).strip().upper()
    committed_shares = None if "wheel_call_multiplier_invalid" in reasons else locked_shares
    result: dict[str, Any] = {
        "account": account,
        "market": str(symbol_market(symbol) or "").strip().lower() or None,
        "symbol": symbol,
        "stock_lot_id": lot_id,
        "lifecycle_status": lifecycle_status,
        "phase": phase,
        "integrity_status": integrity_status,
        "reason_codes": sorted(reasons),
        "shares_remaining": shares_remaining,
        "batch_generation_hash": batch_generation_hash,
        "start_event_id": start["event_id"],
        "terminal_event_id": terminal["event_id"] if terminal is not None else None,
        "active_call_lot_ids": active_call_lot_ids,
        "active_option_committed_shares": committed_shares,
        "unresolved_call_lot_ids": unresolved_call_lot_ids,
        "active_intent_ids": active_intent_ids,
        "active_intent_reserved_shares": reserved_shares,
        "candidate": None,
    }
    if include_projection_hash:
        result["projection_hash"] = canonical_sha256(
            {
                "schema_version": WHEEL_PROJECTION_SCHEMA,
                "batch_generation_hash": batch_generation_hash,
                "as_of_ms": instant,
                "derived": result,
            }
        )
    return result


def project_wheel_lifecycles(
    wheel_events: Sequence[Mapping[str, Any]],
    trade_events: Sequence[Mapping[str, Any]],
    position_lots: Sequence[Mapping[str, Any]],
    assigned_stock_projection: Mapping[str, Any],
    as_of_ms: int,
    *,
    _strategy_by_lot_id: Mapping[str, Mapping[str, Any]] | None = None,
    _include_projection_hash: bool = True,
    _normalization_memo: _WheelEventNormalizationMemo | None = None,
) -> list[dict[str, Any]]:
    """Rebuild Wheel batches from immutable facts; never guesses a missing link."""

    instant = _positive_int(as_of_ms, "as_of_ms")
    (
        strategy_trade_events,
        active_trade_events,
        generation_trade_events,
        trade_by_id,
    ) = _prepare_legacy_trade_facts(trade_events, instant)
    effective_events, invalid_by_group = effective_wheel_events(
        wheel_events,
        as_of_ms=instant,
        trade_events=trade_events,
        known_trade_event_ids={str(event.get("event_id") or "") for event in strategy_trade_events},
        _normalization_memo=_normalization_memo,
    )
    grouped = _group_legacy_wheel_events(effective_events)
    known_trade_event_ids = set(trade_by_id)
    stock_rows_by_id, review_rows = _index_legacy_stock_facts(assigned_stock_projection)

    strategy_by_lot_id = (
        _strategy_by_lot_id
        if _strategy_by_lot_id is not None
        else lot_strategy_metadata_from_trade_events(strategy_trade_events)
    )
    ordinary_lot_ids = confirmed_ordinary_lot_ids(strategy_trade_events)
    lots = [
        (
            str(row.get("record_id") or "").strip(),
            attach_lot_strategy_metadata(row, strategy_by_lot_id),
        )
        for row in position_lots
    ]
    if not grouped:
        return []
    _, calls_by_branch, invalid_allocations = _index_branch_lots(lots)
    lots_by_resource: dict[tuple[str, str], list[_LotRow]] = defaultdict(list)
    for call_lot_id, fields in lots:
        contract = lot_contract_key(fields)
        resource = (str(contract.get("account") or "").strip().lower(),
                    str(contract.get("underlying_symbol") or "").strip().upper())
        lots_by_resource[resource].append((call_lot_id, fields))
    unowned_calls_by_resource: dict[tuple[str, str], list[_LotRow]] = {}
    pending_settlement_lot_ids = _pending_settlement_lots(active_trade_events)
    assignment_ids_by_lot: dict[str, set[str]] = defaultdict(set)
    for row in active_trade_events:
        if _event_type(row) == "assignment":
            assignment_ids_by_lot[str(row.get("target_lot_id") or "").strip()].add(
                str(row.get("event_id") or "").strip())
    generation_trade_index: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
    for index, row in enumerate(generation_trade_events):
        for key in ("event_id", "target_lot_id"):
            generation_trade_index[key, str(row.get(key) or "").strip()][index] = row

    results: list[dict[str, Any]] = []
    for group in sorted(grouped):
        account, lot_id = group
        batch_events = sorted(
            grouped[group],
            key=lambda item: (int(item["occurred_at_ms"]), str(item["event_id"])),
        )
        validated = _validate_legacy_batch_start(
            account,
            lot_id,
            batch_events,
            stock_rows_by_id,
            trade_by_id,
        )
        if validated is None:
            continue
        (
            start,
            terminals,
            stock_row,
            start_trade_id,
            start_trade,
            shares_remaining,
            multiplier,
            start_reasons,
        ) = validated
        reasons = set(invalid_by_group.get(group, set())) | start_reasons

        if account in invalid_allocations:
            parse_wheel_call_allocations(invalid_allocations[account][0][1])
        linked_lots, active_call_lot_ids, assignment_ids, locked_shares, call_reasons = (
            _collect_legacy_linked_calls(
                lot_id,
                calls_by_branch.get((account, lot_id, lot_id), {}).values(),
                pending_settlement_lot_ids,
                assignment_ids_by_lot,
                shares_remaining,
            )
        )
        reasons.update(call_reasons)

        resource = (account, _legacy_batch_raw_symbol(stock_row, start_trade))
        if resource not in unowned_calls_by_resource:
            unowned_calls_by_resource[resource] = _legacy_unowned_short_calls(
                lots_by_resource.get(resource, ()), ordinary_lot_ids)
        unresolved_lots, unresolved_call_lot_ids = _collect_legacy_unresolved_calls(
            unowned_calls_by_resource[resource],
            batch_events,
            shares_remaining,
            locked_shares,
        )

        active_intent_ids, reserved_shares, terminal_reasons = (
            _validate_legacy_batch_terminals_and_intents(
                lot_id,
                batch_events,
                terminals,
                assignment_ids,
                active_call_lot_ids,
                shares_remaining,
                review_rows,
                instant,
                known_trade_event_ids,
            )
        )
        reasons.update(terminal_reasons)

        integrity_status, lifecycle_status, phase, terminal = (
            _derive_legacy_batch_status_and_phase(
                reasons,
                terminals,
                stock_row,
                shares_remaining,
                multiplier,
                unresolved_call_lot_ids,
                active_call_lot_ids,
                active_intent_ids,
            )
        )
        results.append(
            _build_legacy_batch_result(
                account=account,
                lot_id=lot_id,
                instant=instant,
                batch_events=batch_events,
                start=start,
                start_trade_id=start_trade_id,
                start_trade=start_trade,
                stock_row=stock_row,
                shares_remaining=shares_remaining,
                linked_lots=linked_lots,
                unresolved_lots=unresolved_lots,
                active_call_lot_ids=active_call_lot_ids,
                unresolved_call_lot_ids=unresolved_call_lot_ids,
                assignment_ids=assignment_ids,
                locked_shares=locked_shares,
                active_intent_ids=active_intent_ids,
                reserved_shares=reserved_shares,
                reasons=reasons,
                integrity_status=integrity_status,
                lifecycle_status=lifecycle_status,
                phase=phase,
                terminal=terminal,
                generation_trade_index=generation_trade_index,
                include_projection_hash=_include_projection_hash,
            )
        )
    return results


def project_wheel_branches(
    wheel_events: Sequence[Mapping[str, Any]],
    trade_events: Sequence[Mapping[str, Any]],
    position_lots: Sequence[Mapping[str, Any]],
    assigned_stock_projection: Mapping[str, Any],
    as_of_ms: int,
    *,
    monitoring_gate: str = "disabled",
    _strategy_by_lot_id: Mapping[str, Mapping[str, Any]] | None = None,
    _load_allocations: Callable[[], Sequence[OptionEconomicAllocation] | None] | None = None,
    _include_projection_hash: bool = True,
    _normalization_memo: _WheelEventNormalizationMemo | None = None,
) -> list[dict[str, Any]]:
    """Project v2 branches while adapting legacy Call batches unchanged."""

    instant = _positive_int(as_of_ms, "as_of_ms")
    # Strategy evidence is historical; economic corrections still use the full log.
    strategy_trade_events = _active_trade_events(
        [row for row in trade_events if int(row.get("event_time_ms") or 0) <= instant])
    gate = str(monitoring_gate or "disabled").strip().lower()
    if gate not in {"enabled", "disabled", "config_mismatch"}:
        raise ValueError("invalid Wheel monitoring gate")
    # Historical callers with prepared metadata already projected these lots.
    # An explicit v2-only source cannot form any legacy group. The v2 path
    # still validates the events, including cross-event evidence and voids.
    legacy_batches = []
    if _strategy_by_lot_id is None or any(
        str(event.get("event_schema_version") or "").strip() != WHEEL_EVENT_SCHEMA_V2
        for event in wheel_events
    ):
        legacy_batches = project_wheel_lifecycles(
            wheel_events,
            trade_events,
            position_lots,
            assigned_stock_projection,
            instant,
            _strategy_by_lot_id=_strategy_by_lot_id,
            _include_projection_hash=_include_projection_hash,
            _normalization_memo=_normalization_memo,
        )
    branches: list[dict[str, Any]] = []
    for batch in legacy_batches:
        phase = {
            "call_open": "option_open",
            "call_pending": "intent_pending",
            "residual_stock": "residual_capacity",
        }.get(batch.get("phase"), batch.get("phase"))
        lifecycle_status = (
            "converted"
            if batch.get("lifecycle_status") == "called_away"
            else batch.get("lifecycle_status")
        )
        branches.append(
            {
                **batch,
                "wheel_branch_id": batch["stock_lot_id"],
                "parent_branch_id": None,
                "direction": "call",
                "lifecycle_status": lifecycle_status,
                "phase": phase,
                "monitoring_gate": gate,
                "batch_generation_hash": batch["batch_generation_hash"],
                "legacy_call_adapter": True,
            }
        )

    # The legacy projector already validated these events and returned batches
    # in account/branch order. Only v2 sources need the second projection.
    if not any(
        str(event.get("event_schema_version") or "").strip() == WHEEL_EVENT_SCHEMA_V2
        for event in wheel_events
    ):
        return branches

    effective_events, invalid_by_group = effective_wheel_events(
        wheel_events,
        as_of_ms=instant,
        trade_events=trade_events,
        known_trade_event_ids={str(event.get("event_id") or "") for event in strategy_trade_events},
        _normalization_memo=_normalization_memo,
    )
    v2_events = [
        event
        for event in effective_events
        if event["event_schema_version"] == WHEEL_EVENT_SCHEMA_V2
    ]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for event in v2_events:
        grouped[(event["account"], event["wheel_branch_id"])].append(event)
    created_events = [
        event for event in v2_events if event["event_type"] == "wheel_branch_created"
    ]
    children_by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in created_events:
        parent = str(event["payload"].get("parent_branch_id") or "").strip()
        if parent:
            children_by_parent[parent].append(event)

    active_trade_events = _active_trade_events(trade_events)
    trade_by_id = {
        str(item.get("event_id") or "").strip(): item
        for item in active_trade_events
        if str(item.get("event_id") or "").strip()
    }
    trade_ids = set(trade_by_id)
    allocations_by_lot: dict[str, list[Any]] | None = None
    allocation_projection_available = True
    stock_rows = assigned_stock_projection.get("_all_assigned_stock_lots")
    if not isinstance(stock_rows, Sequence):
        stock_rows = assigned_stock_projection.get("assigned_stock_lots") or []
    stock_by_id = {
        str(item.get("stock_lot_id") or "").strip(): item
        for item in stock_rows
        if isinstance(item, Mapping) and str(item.get("stock_lot_id") or "").strip()
    }
    strategy_by_lot_id = (_strategy_by_lot_id if _strategy_by_lot_id is not None
                          else lot_strategy_metadata_from_trade_events(strategy_trade_events))
    lots = [
        (
            str(item.get("record_id") or "").strip(),
            attach_lot_strategy_metadata(item, strategy_by_lot_id),
        )
        for item in position_lots
        if isinstance(item, Mapping)
    ]
    direct_lots_by_branch, calls_by_branch, invalid_allocations = _index_branch_lots(lots)
    pending_settlement_lot_ids = _pending_settlement_lots(active_trade_events)
    known_legacy_ids = {
        str(item.get("wheel_branch_id") or "") for item in branches
    }
    for group in sorted(grouped):
        account, branch_id = group
        if branch_id in known_legacy_ids:
            continue
        events = sorted(
            grouped[group],
            key=lambda item: (int(item["occurred_at_ms"]), str(item["event_id"])),
        )
        creations = [
            item for item in events if item["event_type"] == "wheel_branch_created"
        ]
        if not creations:
            continue
        reasons = set(invalid_by_group.get(group, set()))
        if len(creations) != 1:
            reasons.add("wheel_branch_creation_conflict")
        created = creations[0]
        payload = created["payload"]
        direction = str(payload.get("direction") or "").strip().lower()
        if direction not in {"call", "put"}:
            reasons.add("wheel_branch_direction_invalid")
        symbol = str(payload.get("symbol") or "").strip().upper()
        try:
            market = _wheel_market(symbol)
        except ValueError:
            market = ""
            reasons.add("wheel_branch_market_invalid")
        if str(payload.get("market") or "").strip().lower() not in {"", market}:
            reasons.add("wheel_branch_market_mismatch")
        if any(
            str((item.get("payload") or {}).get("market") or "").strip().lower()
            not in {"", market}
            for item in events
        ):
            reasons.add("wheel_event_market_mismatch")
        source_assignment_event_id = str(
            payload.get("source_assignment_event_id")
            or created.get("source_trade_event_id")
            or ""
        ).strip()
        if not source_assignment_event_id or source_assignment_event_id not in trade_ids:
            reasons.add("wheel_branch_source_invalid")
        source_assignment = None
        try:
            source_assignment = TradeEvent.from_dict(
                dict(trade_by_id[source_assignment_event_id])
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        try:
            initial_contracts = _positive_int(payload.get("contracts"), "contracts")
        except ValueError:
            initial_contracts = 0
            reasons.add("wheel_branch_quantity_invalid")
        try:
            multiplier = (
                _positive_int(payload.get("multiplier"), "multiplier")
                if payload.get("multiplier") is not None
                else 0
            )
        except ValueError:
            multiplier = 0
            reasons.add("wheel_branch_quantity_invalid")
        multiplier_source = str(payload.get("multiplier_source") or "").strip()
        multiplier_evidence_hash = str(
            payload.get("multiplier_evidence_hash") or ""
        ).strip()
        assignment_multiplier_evidence = (
            broker_settlement_multiplier_evidence(source_assignment)
            if source_assignment is not None
            else None
        )
        if (
            assignment_multiplier_evidence is not None
            and assignment_multiplier_evidence["multiplier"] == multiplier
        ):
            multiplier_source = "broker_settlement_pair"
            multiplier_evidence_hash = canonical_sha256(
                assignment_multiplier_evidence
            )
        if not multiplier_source or not multiplier_evidence_hash:
            reasons.add("multiplier_unproven")
        elif multiplier_source == "unproven":
            reasons.add("multiplier_unproven")
        elif multiplier_source == "conflict":
            reasons.add("multiplier_conflict")
        principal_anchor = payload.get("principal_anchor")
        currency = payload.get("currency")
        principal_anchor_fact_ids = tuple(
            payload.get("principal_anchor_fact_ids") or ()
        )
        if principal_anchor in (None, "") and source_assignment is not None:
            (
                current_anchor,
                current_currency,
                _current_anchor_reason,
                current_fact_ids,
            ) = assignment_principal_anchor(source_assignment, direction)
            if current_anchor is not None:
                principal_anchor = current_anchor
                currency = current_currency
                principal_anchor_fact_ids = current_fact_ids
        if principal_anchor in (None, ""):
            reasons.add(
                str(payload.get("principal_anchor_reason") or "principal_anchor_unavailable")
            )
        if not str(currency or "").strip():
            reasons.add("assignment_currency_unavailable")
        child_events = children_by_parent.get(branch_id, [])
        converted_contracts = 0
        for child in child_events:
            try:
                converted_contracts += _positive_int(
                    child["payload"].get("contracts"),
                    "contracts",
                )
            except ValueError:
                reasons.add("wheel_child_quantity_invalid")
            child_source = str(
                child["payload"].get("source_assignment_event_id")
                or child.get("source_trade_event_id")
                or ""
            ).strip()
            if not child_source or child_source not in trade_ids:
                reasons.add("wheel_child_source_conflict")
        remaining_contracts = initial_contracts - converted_contracts
        if remaining_contracts < 0:
            reasons.add("wheel_branch_conversion_conflict")

        decisions = [
            item for item in events if item["event_type"] == "wheel_branch_decided"
        ]
        manual_ends = [
            item for item in events if item["event_type"] == "wheel_manual_ended"
        ]
        decision_values = {
            str(item["payload"].get("decision") or "").strip().lower()
            for item in decisions
        }
        if len(decisions) > 1 or len(decision_values) > 1 or (
            decisions and manual_ends
        ) or len(manual_ends) > 1:
            reasons.add("wheel_branch_decision_conflict")
        initial_status = str(
            payload.get("initial_lifecycle_status") or "active"
        ).strip().lower()
        lifecycle_status = initial_status
        terminal_event_id = None
        if manual_ends:
            lifecycle_status = "manual_ended"
            terminal_event_id = manual_ends[0]["event_id"]
        elif decisions:
            decision = next(iter(decision_values), "")
            terminal_event_id = decisions[0]["event_id"] if decision == "end" else None
            if initial_status != "pending_decision":
                reasons.add("wheel_branch_decision_conflict")
            elif decision == "start":
                lifecycle_status = "active"
            elif decision == "end":
                lifecycle_status = "manual_ended"
        if lifecycle_status == "active" and initial_contracts > 0 and remaining_contracts == 0:
            lifecycle_status = "converted"

        lot_id = str(created.get("stock_lot_id") or "").strip() or None
        linked = direct_lots_by_branch.get((account, branch_id), {})
        if direction == "call" and lot_id:
            for source_branch, allocations in invalid_allocations.get(account, ()):
                if source_branch != branch_id:
                    parse_wheel_call_allocations(allocations)
            linked = linked | calls_by_branch.get((account, branch_id, lot_id), {})
        # Combine both link types without adding a row twice or changing hash order.
        linked_lots = [linked[index] for index in sorted(linked)]
        realized_put_net_pnl: float | None = None
        if direction == "put":
            if allocations_by_lot is None:
                allocations_by_lot = defaultdict(list)
                allocations = _load_allocations() if _load_allocations is not None else None
                if allocations is None:
                    try:
                        allocations = project_trade_events(
                            [TradeEvent.from_dict(dict(item)) for item in trade_events]
                        ).allocations
                    except (TypeError, ValueError, OverflowError):
                        allocation_projection_available = False
                        allocations = ()
                for allocation in allocations:
                    allocations_by_lot[allocation.target_lot_id].append(allocation)
            realized_net = Decimal(0)
            realized_net_available = allocation_projection_available
            for option_lot_id, fields in linked_lots:
                try:
                    closed_contracts = int(fields.get("contracts_closed") or 0)
                except (TypeError, ValueError):
                    realized_net_available = False
                    break
                allocations = allocations_by_lot.get(option_lot_id, [])
                if closed_contracts < 0 or sum(item.contracts for item in allocations) != closed_contracts:
                    realized_net_available = False
                    break
                if any(item.realized_pnl_net is None for item in allocations):
                    realized_net_available = False
                    break
                realized_net += sum(
                    (item.realized_pnl_net for item in allocations),
                    Decimal(0),
                )
            if realized_net_available:
                realized_put_net_pnl = float(realized_net)
            else:
                reasons.add("realized_put_net_pnl_unavailable")
        active_lot_ids = sorted(
            option_lot_id for option_lot_id, fields in linked_lots
            if (_call_allocation_held(option_lot_id, fields, pending_settlement_lot_ids)
                if direction == "call" else _contracts_open(fields) > 0)
        )
        if direction == "call" and any(
            _call_settlement_allocation_pending(option_lot_id, fields, pending_settlement_lot_ids)
            for option_lot_id, fields in linked_lots
        ):
            reasons.add("wheel_call_settlement_allocation_pending")
        expected_role = f"wheel_{direction}"
        for _lot_id, fields in linked_lots:
            if (
                str(fields.get("strategy") or "").strip().lower() != "wheel"
                or str(fields.get("leg_role") or "").strip().lower() != expected_role
                or str(fields.get("strategy_group_id") or "").strip()
            ):
                reasons.add("wheel_option_linkage_conflict")
        active_intent_ids, intent_reasons, intent_summaries = _intent_state(
            events,
            as_of_ms=instant,
            known_trade_event_ids=trade_ids,
            direction=direction if direction in {"call", "put"} else "call",
        )
        reasons.update(intent_reasons)
        active_intent_reservations: list[dict[str, Any]] = []
        if direction == "put":
            for summary in intent_summaries:
                if summary.get("status") != "active":
                    continue
                intent_payload = summary.get("payload")
                intent_payload = (
                    intent_payload if isinstance(intent_payload, Mapping) else {}
                )
                strike = _finite_float(intent_payload.get("strike"))
                intent_multiplier = _finite_float(intent_payload.get("multiplier"))
                currency = str(
                    intent_payload.get("cash_reservation_currency") or ""
                ).strip().upper()
                capacity_hash = str(
                    intent_payload.get("capacity_identity_hash") or ""
                ).strip()
                remaining = int(summary.get("remaining_contracts") or 0)
                if (
                    strike is None
                    or strike <= 0
                    or intent_multiplier is None
                    or intent_multiplier <= 0
                    or not intent_multiplier.is_integer()
                    or remaining <= 0
                    or not currency
                    or not capacity_hash
                ):
                    reasons.add("intent_cash_reservation_invalid")
                    continue
                active_intent_reservations.append(
                    {
                        "account": account,
                        "wheel_branch_id": branch_id,
                        "intent_id": summary["intent_id"],
                        "batch_generation_hash": intent_payload.get(
                            "batch_generation_hash"
                        ),
                        "capacity_identity_hash": capacity_hash,
                        "currency": currency,
                        "cash_reservation_amount": round(
                            strike * contract_share_quantity(remaining, intent_multiplier),
                            6,
                        ),
                        "remaining_contracts": remaining,
                    }
                )
        try:
            committed_shares = sum(contract_share_quantity(
                _call_contracts_for_branch(fields, branch_id=branch_id, stock_lot_id=lot_id)
                if direction == "call" and fields.get("wheel_call_allocations") is not None
                else _contracts_open(fields), fields.get("multiplier"))
                for option_lot_id, fields in linked_lots
                if (_call_allocation_held(option_lot_id, fields, pending_settlement_lot_ids)
                    if direction == "call" else _contracts_open(fields) > 0))
        except (TypeError, ValueError):
            committed_shares = None
            reasons.add("wheel_option_units_invalid")
        try:
            reserved_shares = sum(contract_share_quantity(item.get("remaining_contracts"), (item.get("payload") or {}).get("multiplier"))
                for item in intent_summaries if item.get("status") == "active")
        except (TypeError, ValueError):
            reserved_shares = None
            reasons.add("wheel_intent_units_invalid")
        if any(item.get("status") == "conflict" for item in intent_summaries):
            reserved_shares = None
        lot_id = str(created.get("stock_lot_id") or "").strip() or None
        stock_row = stock_by_id.get(lot_id or "")
        if direction == "call" and stock_row is None:
            reasons.add("assigned_stock_lot_unavailable")

        conflict = any(
            reason.endswith("conflict")
            or reason.endswith("_invalid")
            or reason == "invalid_wheel_event"
            for reason in reasons
        )
        integrity_status = "conflict" if conflict else "trusted"
        if lifecycle_status in {"converted", "manual_ended"}:
            phase = lifecycle_status
        elif lifecycle_status == "pending_decision":
            phase = "pending_decision"
        elif conflict:
            phase = "conflict"
        elif active_lot_ids:
            phase = "option_open"
        elif active_intent_ids:
            phase = "intent_pending"
        elif remaining_contracts <= 0 or (
            direction == "call"
            and stock_row is not None
            and int(stock_row.get("shares_remaining") or 0) < multiplier
        ):
            phase = "residual_capacity"
        elif reasons:
            phase = "data_unavailable"
        else:
            phase = "ready"

        generation_payload = {
            "schema_version": WHEEL_PROJECTION_SCHEMA,
            "account": account,
            "wheel_branch_id": branch_id,
            "events": events,
            "children": sorted(
                (
                    {
                        "event_id": item["event_id"],
                        "payload_hash": item["payload_hash"],
                    }
                    for item in child_events
                ),
                key=lambda item: item["event_id"],
            ),
            "position_lots": [
                {"record_id": option_lot_id, "fields": fields}
                for option_lot_id, fields in linked_lots
            ],
            "assigned_stock": _stable_stock_fact(stock_row),
            "realized_put_net_pnl_in_current_stage": realized_put_net_pnl,
            "source_assignment_facts": {
                "multiplier_source": multiplier_source,
                "multiplier_evidence_hash": multiplier_evidence_hash,
                "principal_anchor": principal_anchor,
                "principal_anchor_fact_ids": principal_anchor_fact_ids,
                "currency": currency,
            },
        }
        batch_generation_hash = canonical_sha256(generation_payload)
        branch = {
            "account": account,
            "market": market or None,
            "symbol": symbol,
            "wheel_branch_id": branch_id,
            "parent_branch_id": str(payload.get("parent_branch_id") or "").strip() or None,
            "direction": direction,
            "stock_lot_id": lot_id,
            "source_assignment_event_id": source_assignment_event_id,
            "lifecycle_status": lifecycle_status,
            "phase": phase,
            "monitoring_gate": gate,
            "integrity_status": integrity_status,
            "reason_codes": sorted(reasons),
            "initial_contracts": initial_contracts,
            "converted_contracts": converted_contracts,
            "remaining_contracts": max(0, remaining_contracts),
            "multiplier": multiplier or None,
            "shares_opened": (
                int(stock_row.get("shares_opened") or 0) if stock_row is not None else None
            ),
            "shares_remaining": (
                int(stock_row.get("shares_remaining") or 0)
                if stock_row is not None
                else None
            ),
            "principal_anchor": principal_anchor,
            "realized_put_net_pnl_in_current_stage": realized_put_net_pnl,
            "currency": currency,
            "activation_window": payload.get("activation_window"),
            "start_event_id": created["event_id"],
            "terminal_event_id": terminal_event_id,
            "active_option_lot_ids": active_lot_ids,
            "active_intent_reserved_shares": reserved_shares,
            "active_option_committed_contracts": sum(
                _call_contracts_for_branch(fields, branch_id=branch_id, stock_lot_id=lot_id)
                if direction == "call" and fields.get("wheel_call_allocations") is not None
                else _contracts_open(fields)
                for option_lot_id, fields in linked_lots
                if (_call_allocation_held(option_lot_id, fields, pending_settlement_lot_ids)
                    if direction == "call" else _contracts_open(fields) > 0)),
            "active_option_committed_shares": committed_shares,
            "active_intent_ids": active_intent_ids,
            "active_intent_reserved_contracts": sum(
                int(item.get("remaining_contracts") or 0)
                for item in intent_summaries
                if item.get("status") == "active"
            ),
            "active_intent_reservations": active_intent_reservations,
            "batch_generation_hash": batch_generation_hash,
            "legacy_call_adapter": False,
            "candidate": None,
        }
        if _include_projection_hash:
            branch["projection_hash"] = canonical_sha256(
                {
                    "schema_version": WHEEL_PROJECTION_SCHEMA,
                    "batch_generation_hash": batch_generation_hash,
                    "as_of_ms": instant,
                    "derived": branch,
                }
            )
        branches.append(branch)
    return sorted(
        branches,
        key=lambda item: (
            str(item.get("account") or ""),
            str(item.get("wheel_branch_id") or ""),
        ),
    )


def project_wheel_coverage(branch: Mapping[str, Any], *, for_scan: bool = False) -> dict[str, Any]:
    """Quantity coverage and batch eligibility; unresolved ownership blocks scanning."""
    def quantity(value: Any) -> int | None:
        try:
            number = Decimal(str(value))
            return int(number) if number.is_finite() and number >= 0 and number == int(number) else None
        except (ValueError, TypeError, ArithmeticError):
            return None
    direction = branch.get("direction") or "call"
    multiplier = quantity(branch.get("multiplier"))
    target = quantity(branch.get("shares_remaining"))
    if direction == "put":
        remaining = quantity(branch.get("remaining_contracts"))
        target = remaining * multiplier if remaining is not None and multiplier else None
    committed = quantity(branch.get("active_option_committed_shares"))
    if committed is None and not branch.get("active_option_lot_ids") and not branch.get("active_call_lot_ids"):
        committed = 0
    reserved = quantity(branch.get("active_intent_reserved_shares"))
    if "active_intent_reserved_shares" not in branch:
        contracts = quantity(branch.get("active_intent_reserved_contracts", 0))
        reserved = contracts * multiplier if contracts is not None and multiplier else 0 if contracts == 0 else None
    reasons = []
    if target is None or committed is None or reserved is None or not multiplier:
        reasons.append("coverage_quantity_unavailable")
    if branch.get("phase") == "linkage_unresolved":
        reasons.append("linkage_unresolved")
    if branch.get("integrity_status") != "trusted":
        reasons.extend(branch.get("reason_codes") or ["wheel_integrity_conflict"])
    available = max(0, target - committed - reserved) if all(v is not None for v in (target, committed, reserved)) else None
    overallocated = bool(multiplier) and all(v is not None for v in (target, committed, reserved)) and committed + reserved > target
    status = ("overallocated" if overallocated else "unavailable" if reasons else
              "not_applicable" if target == 0 else "none" if committed == 0 else "full" if committed == target else "partial")
    if status == "overallocated":
        reasons.append("coverage_overallocated")
    return {"status": status, "target_shares": target, "committed_shares": committed,
            "reserved_shares": reserved, "available_shares": available, "reason_codes": sorted(set(reasons))}
