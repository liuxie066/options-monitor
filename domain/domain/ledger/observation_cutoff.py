"""Pre-projection observation-date cutoff helpers for v5 opening_cohort.

Kept strictly outside domain/domain/ledger/projection.py and
src/application/ledger/publisher.py so the canonical projector implementation
manifest and digest remain completely unchanged.
"""
from __future__ import annotations

from dataclasses import replace

from domain.domain.ledger.events import (
    CLOSE_EVENT_TYPES,
    LedgerDiagnostic,
    TradeEvent,
)
from domain.domain.ledger.lots import PositionLot, decode_position_lot_patch
from domain.domain.ledger.projection import (
    _ECONOMIC_OPEN_PATCH_FIELDS,
    _append_target_event_graph_diagnostics,
    _has_error_diagnostic,
    _validated_events,
    lot_id_for_open_event,
)


def _resolved_void_and_audited_open_times(
    events: list[TradeEvent],
) -> tuple[
    list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    set[str],
    dict[str, int],
]:
    """Resolve surviving voids and per-open-event audited opening timestamps.

    Keyed by open ``event_id`` rather than ``lot_id`` so a future duplicate
    ``lot_id`` open event never overwrites a historical open event's effective
    opening timestamp. Economic ``adjust`` events fold only onto the canonical
    first surviving open event for their target ``lot_id`` when ``contract_key``
    matches (matching canonical projection semantics); any colliding duplicate
    open event retains its own original ``event_time_ms`` and surfaces
    ``duplicate_lot_id`` when both opens fall before the observation cutoff.
    """
    validated_events = _validated_events(events)
    _append_target_event_graph_diagnostics(validated_events)
    voided_event_ids = {
        event.target_event_id
        for event, event_diagnostics in validated_events
        if event.event_type == "void"
        and event.target_event_id
        and not _has_error_diagnostic(event_diagnostics)
    }

    owner_lot_by_lot_id: dict[str, tuple[str, PositionLot]] = {}
    effective_opened_at_by_event_id: dict[str, int] = {}
    for event, event_diagnostics in validated_events:
        if (
            event.event_type != "open"
            or event.asset_type == "stock"
            or event.event_id in voided_event_ids
            or _has_error_diagnostic(event_diagnostics)
        ):
            continue
        lot_id = lot_id_for_open_event(event)
        lot = PositionLot.from_open_event(event, lot_id=lot_id)
        effective_opened_at_by_event_id[event.event_id] = int(lot.opened_at_ms)
        if lot_id not in owner_lot_by_lot_id:
            owner_lot_by_lot_id[lot_id] = (event.event_id, lot)

    failed_lots: set[str] = set()
    for event, event_diagnostics in validated_events:
        if (
            event.event_type != "adjust"
            or event.event_id in voided_event_ids
            or _has_error_diagnostic(event_diagnostics)
        ):
            continue
        lot_id = str(event.target_lot_id or "")
        owner = owner_lot_by_lot_id.get(lot_id)
        if owner is None or lot_id in failed_lots:
            continue
        owner_event_id, lot = owner
        if lot.contract_key != event.contract_key:
            continue
        try:
            patch = decode_position_lot_patch(event.raw_payload.get("patch"))
        except (TypeError, ValueError):
            continue
        economic_patch = {
            key: patch.value(key)
            for key in _ECONOMIC_OPEN_PATCH_FIELDS
            if patch.has(key)
        }
        if not economic_patch:
            continue
        try:
            updated_lot = lot.apply_adjust(
                replace(
                    event,
                    raw_payload={**event.raw_payload, "patch": economic_patch},
                )
            )
            owner_lot_by_lot_id[lot_id] = (owner_event_id, updated_lot)
            effective_opened_at_by_event_id[owner_event_id] = int(updated_lot.opened_at_ms)
        except (TypeError, ValueError):
            # Keep the last valid pre-error opened_at_ms so pre-cutoff invalid
            # adjusts remain admitted and surface economic_adjust_invalid.
            failed_lots.add(lot_id)

    return validated_events, voided_event_ids, effective_opened_at_by_event_id


def resolve_effective_economic_event_times(
    events: list[TradeEvent],
    *,
    end_exclusive_ms: int | None = None,
    accounts: set[str] | frozenset[str] | None = None,
    broker: str | None = None,
) -> tuple[tuple[str, str, int, str, str], ...]:
    """Return surviving option economic event times using audited opening timestamps."""
    validated_events, voided_event_ids, effective_opened_at = (
        _resolved_void_and_audited_open_times(events)
    )
    results: list[tuple[str, str, int, str, str]] = []
    for event, event_diagnostics in validated_events:
        if (
            event.asset_type == "stock"
            or event.event_id in voided_event_ids
            or _has_error_diagnostic(event_diagnostics)
        ):
            continue
        if event.event_type == "open":
            effective_ms = effective_opened_at.get(event.event_id, int(event.event_time_ms))
        elif event.event_type in CLOSE_EVENT_TYPES:
            effective_ms = int(event.event_time_ms)
        else:
            continue
        if effective_ms <= 0:
            continue
        if end_exclusive_ms is not None and effective_ms >= int(end_exclusive_ms):
            continue
        account = event.contract_key.account
        event_broker = event.contract_key.broker
        if accounts is not None and account not in accounts:
            continue
        if broker is not None and event_broker != broker:
            continue
        results.append((account, event_broker, effective_ms, event.event_id, event.event_type))
    results.sort(key=lambda item: (item[2], item[3]))
    return tuple(results)


def filter_trade_events_for_observation_cutoff(
    events: list[TradeEvent],
    *,
    observation_end_exclusive_ms: int,
) -> list[TradeEvent]:
    """Construct as-of-observation_date replay input without altering full projection semantics.

    Resolves surviving voids and per-open-event bidirectional opened_at audit
    adjustments first, admitting pre-cutoff openings (by each open event's own
    effective_opened_at_ms) and pre-cutoff terminal events (by event_time_ms)
    along with audit controls targeting them, while excluding all post-cutoff
    economic events and controls targeting them.
    """
    cutoff = int(observation_end_exclusive_ms)
    validated_events, voided_event_ids, effective_opened_at = (
        _resolved_void_and_audited_open_times(events)
    )
    admitted_event_ids: set[str] = set()
    admitted_lot_ids: set[str] = set()

    # Pass 1: admit pre-cutoff economic events using each open event's own effective timestamp.
    for event, event_diagnostics in validated_events:
        if event.event_type == "open":
            if (
                event.asset_type != "stock"
                and event.event_id not in voided_event_ids
                and not _has_error_diagnostic(event_diagnostics)
            ):
                if effective_opened_at.get(event.event_id, int(event.event_time_ms)) < cutoff:
                    admitted_event_ids.add(event.event_id)
                    admitted_lot_ids.add(lot_id_for_open_event(event))
            elif int(event.event_time_ms) < cutoff:
                admitted_event_ids.add(event.event_id)
                if event.asset_type != "stock":
                    admitted_lot_ids.add(lot_id_for_open_event(event))
        elif event.event_type in CLOSE_EVENT_TYPES:
            if int(event.event_time_ms) < cutoff:
                admitted_event_ids.add(event.event_id)
        elif event.event_type == "verification":
            if int(event.event_time_ms) < cutoff:
                admitted_event_ids.add(event.event_id)

    # Pass 2: admit adjust controls targeting admitted lots (including late audit adjusts
    # and voided adjusts on admitted lots), plus malformed pre-cutoff adjusts without a known lot.
    known_lot_ids = {
        lot_id_for_open_event(event)
        for event, _ in validated_events
        if event.event_type == "open" and event.asset_type != "stock"
    }
    for event, _ in validated_events:
        if event.event_type != "adjust":
            continue
        target_lot_id = str(event.target_lot_id or "")
        if target_lot_id in admitted_lot_ids:
            admitted_event_ids.add(event.event_id)
        elif target_lot_id not in known_lot_ids and int(event.event_time_ms) < cutoff:
            admitted_event_ids.add(event.event_id)

    # Pass 3: admit void/repair controls targeting admitted events (even when recorded late),
    # plus pre-cutoff controls whose target is absent from the snapshot.
    all_event_ids = {event.event_id for event, _ in validated_events if event.event_id}
    changed = True
    while changed:
        changed = False
        for event, _ in validated_events:
            if event.event_type not in {"void", "repair"} or event.event_id in admitted_event_ids:
                continue
            target_id = event.target_event_id or ""
            if target_id in admitted_event_ids:
                admitted_event_ids.add(event.event_id)
                changed = True
            elif (not target_id or target_id not in all_event_ids) and int(event.event_time_ms) < cutoff:
                admitted_event_ids.add(event.event_id)
                changed = True

    return [
        event
        for event, _ in validated_events
        if event.event_id in admitted_event_ids
    ]


__all__ = [
    "filter_trade_events_for_observation_cutoff",
    "resolve_effective_economic_event_times",
]
