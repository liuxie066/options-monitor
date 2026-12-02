from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from domain.domain.trade_contract_identity import contract_share_quantity
from domain.domain.ledger.events import (
    CLOSE_EVENT_TYPES,
    LedgerDiagnostic,
    TradeEvent,
    lot_id_for_open_event,
    validate_trade_event,
)
from domain.domain.ledger.economics import (
    OptionEconomicAllocation,
    allocate_open_fee_for_close,
    build_option_economic_allocation,
    fee_fact_for_event,
)
from domain.domain.ledger.identity import ContractKey, position_key_for
from domain.domain.ledger.invariants import check_position_lot_invariants
from domain.domain.ledger.lots import PositionLot, lot_is_stock, lot_open_quantity
from domain.domain.ledger.position_fields import (
    POSITION_LOT_STRATEGY_PATCH_FIELDS,
    apply_strategy_metadata_patch,
    decode_position_lot_patch,
)
from domain.domain.ledger.projection_state import (
    ResumableLotState,
    ResumableProjectionState,
)
from domain.domain.strategy_membership import resolve_strategy_metadata


@dataclass(frozen=True)
class RiskPositionView:
    position_key: str
    contract_key: ContractKey
    total_contracts_open: int
    lot_ids: tuple[str, ...]
    cash_secured_amount: float
    underlying_share_locked: float
    earliest_expiration_ymd: str
    diagnostics: tuple[str, ...] = ()
    total_shares_open: float | None = None

    def to_dict(self) -> dict[str, Any]:
        result = {
            "position_key": self.position_key,
            "contract_key": self.contract_key.to_dict(),
            "total_contracts_open": self.total_contracts_open,
            "lot_ids": list(self.lot_ids),
            "cash_secured_amount": self.cash_secured_amount,
            "underlying_share_locked": self.underlying_share_locked,
            "earliest_expiration_ymd": self.earliest_expiration_ymd,
            "diagnostics": list(self.diagnostics),
        }
        if self.total_shares_open is not None:
            result["total_shares_open"] = self.total_shares_open
        return result


@dataclass(frozen=True)
class ProjectionResult:
    lots: list[PositionLot]
    views: list[RiskPositionView]
    allocations: list[OptionEconomicAllocation] = field(default_factory=list)
    diagnostics: list[LedgerDiagnostic] = field(default_factory=list)
    effective_open_events: tuple[TradeEvent, ...] = field(default_factory=tuple, repr=False)
    effective_cash_events: tuple[TradeEvent, ...] = field(default_factory=tuple, repr=False)

    @property
    def has_errors(self) -> bool:
        return any(item.severity == "error" for item in self.diagnostics)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lots": [item.to_dict() for item in self.lots],
            "views": [item.to_dict() for item in self.views],
            "allocations": [item.to_dict() for item in self.allocations],
            "diagnostics": [item.to_dict() for item in self.diagnostics],
            "has_errors": self.has_errors,
        }


@dataclass(frozen=True)
class ProjectionTransition:
    event: TradeEvent
    lot_before: PositionLot | None
    lot_after: PositionLot | None
    previous_close_event_id: str | None = None
    allocation: OptionEconomicAllocation | None = None
    applied: bool = False
    finalized: bool = False


@dataclass(frozen=True)
class ResumableProjectionResult:
    state: ResumableProjectionState | None
    active_lots: tuple[PositionLot, ...]
    retained_lots: tuple[PositionLot, ...]
    views: tuple[RiskPositionView, ...]
    allocations: tuple[OptionEconomicAllocation, ...]
    diagnostics: tuple[LedgerDiagnostic, ...]
    transitions: tuple[ProjectionTransition, ...]
    effective_open_events: tuple[TradeEvent, ...] = ()
    effective_cash_events: tuple[TradeEvent, ...] = ()
    requires_full_replay: bool = False
    full_replay_reason: str | None = None

    @property
    def eligible(self) -> bool:
        return (
            self.state is not None
            and not self.requires_full_replay
            and not self.diagnostics
        )

    def to_projection_result(self) -> ProjectionResult:
        lots = list(self.retained_lots)
        return ProjectionResult(
            lots=lots,
            views=build_risk_position_views(lots),
            allocations=list(self.allocations),
            diagnostics=list(self.diagnostics),
            effective_open_events=self.effective_open_events,
            effective_cash_events=self.effective_cash_events,
        )


@dataclass
class _ProjectionAccumulator:
    lots_by_id: dict[str, PositionLot] = field(default_factory=dict)
    open_events_by_lot_id: dict[str, TradeEvent] = field(default_factory=dict)
    allocated_open_fee_by_lot_id: dict[str, Decimal] = field(default_factory=dict)
    allocation_sequence_by_close_event: dict[str, int] = field(default_factory=dict)
    last_close_event_id_by_lot_id: dict[str, str | None] = field(default_factory=dict)


@dataclass
class _EventReplayState:
    diagnostics: list[LedgerDiagnostic] = field(default_factory=list)
    allocations: list[OptionEconomicAllocation] = field(default_factory=list)
    transitions: list[ProjectionTransition] = field(default_factory=list)
    retained_by_id: dict[str, PositionLot] = field(default_factory=dict)
    retained_order: list[str] = field(default_factory=list)
    retained_open_events: dict[str, TradeEvent] = field(default_factory=dict)


_ECONOMIC_OPEN_PATCH_FIELDS = {
    "contracts",
    "strike",
    "premium",
    "multiplier",
    "expiration",
    "expiration_ymd",
    "opened_at",
    "currency",
}
_COMBO_ROLE_SETS = {
    "csp_lc": frozenset({"funding_put", "participation_call"}),
    "cc_lp": frozenset({"short_call", "long_put"}),
}
_REPORTING_TIMEZONE = ZoneInfo("Asia/Shanghai")


def project_trade_events(events: list[TradeEvent]) -> ProjectionResult:
    return project_resumable_trade_events(
        events,
        entry_mode="full",
    ).to_projection_result()


def project_resumable_trade_events(
    events: list[TradeEvent],
    *,
    initial_state: ResumableProjectionState | None = None,
    entry_mode: str = "full",
    _opening_lots: dict[int, tuple[TradeEvent, PositionLot]] | None = None,
    _build_resumable_state: bool = True,
) -> ResumableProjectionResult:
    """Project full history or an append-only tail into active resumable state."""

    mode = _resolve_resumable_entry_mode(entry_mode, initial_state)
    opening_lots = {} if _opening_lots is None else _opening_lots
    validated_events = _validated_events(events)
    voided_event_ids, accumulator, early_fallback = _init_resumable_replay(
        validated_events,
        mode=mode,
        initial_state=initial_state,
    )
    if early_fallback is not None:
        return early_fallback

    replay = _EventReplayState()
    for event, event_diagnostics in validated_events:
        fallback = _apply_single_validated_event(
            event,
            event_diagnostics,
            mode=mode,
            initial_state=initial_state,
            voided_event_ids=voided_event_ids,
            accumulator=accumulator,
            replay=replay,
            opening_lots=opening_lots,
        )
        if fallback is not None:
            return fallback

    if mode == "full":
        retained_lots, effective_open_events, effective_cash_events = (
            _sync_full_effective_economics(
                validated_events,
                opening_lots=opening_lots,
                voided_event_ids=voided_event_ids,
                accumulator=accumulator,
                replay=replay,
            )
        )
        active_lots = _active_lots_from_accumulator(accumulator)
    else:
        active_lots = _active_lots_from_accumulator(accumulator)
        retained_lots, effective_open_events, effective_cash_events = (
            _finalize_tail_replay(
                accumulator=accumulator,
                replay=replay,
                active_lots=active_lots,
            )
        )

    return _build_resumable_projection_result(
        mode=mode,
        validated_events=validated_events,
        accumulator=accumulator,
        replay=replay,
        active_lots=active_lots,
        retained_lots=retained_lots,
        effective_open_events=effective_open_events,
        effective_cash_events=effective_cash_events,
        build_resumable_state=_build_resumable_state,
    )


def _has_error_diagnostic(diagnostics: list[LedgerDiagnostic]) -> bool:
    return any(item.severity == "error" for item in diagnostics)


def _resolve_resumable_entry_mode(
    entry_mode: str,
    initial_state: ResumableProjectionState | None,
) -> str:
    mode = str(entry_mode or "").strip().lower()
    if mode not in {"full", "tail"}:
        raise ValueError("resumable projection entry_mode must be full or tail")
    if mode == "full" and initial_state is not None:
        raise ValueError("full resumable projection cannot accept initial_state")
    if mode == "tail" and initial_state is None:
        raise ValueError("tail resumable projection requires initial_state")
    return mode


def _init_resumable_replay(
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    *,
    mode: str,
    initial_state: ResumableProjectionState | None,
) -> tuple[set[str], _ProjectionAccumulator, ResumableProjectionResult | None]:
    if mode == "full":
        _append_target_event_graph_diagnostics(validated_events)
        voided_event_ids = {
            event.target_event_id
            for event, event_diagnostics in validated_events
            if event.event_type == "void"
            and event.target_event_id
            and not _has_error_diagnostic(event_diagnostics)
        }
        return voided_event_ids, _ProjectionAccumulator(), None

    if any(
        event.event_type in {"void", "repair", "adjust"}
        for event, _diagnostics in validated_events
    ):
        return (
            set(),
            _ProjectionAccumulator(),
            _force_full_result(initial_state, reason="tail_control_event"),
        )
    return set(), _accumulator_from_resumable_state(initial_state), None


def _tail_target_lot_missing(
    event: TradeEvent,
    accumulator: _ProjectionAccumulator,
) -> bool:
    return (
        event.event_type in CLOSE_EVENT_TYPES | {"adjust"}
        and str(event.target_lot_id or "") not in accumulator.lots_by_id
    )


def _tail_open_fallback_reason(
    event: TradeEvent,
    lot: PositionLot,
) -> str | None:
    if event.event_type != "open" or event.asset_type == "stock":
        return None
    if _effective_open_error(lot, ()) is not None:
        return "tail_effective_open_invalid"
    # Active state omits finalized members needed by the full Combo oracle.
    if _canonical_combo_member(event) is not None:
        return "tail_combo_attribution"
    return None


def _apply_single_validated_event(
    event: TradeEvent,
    event_diagnostics: list[LedgerDiagnostic],
    *,
    mode: str,
    initial_state: ResumableProjectionState | None,
    voided_event_ids: set[str],
    accumulator: _ProjectionAccumulator,
    replay: _EventReplayState,
    opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> ResumableProjectionResult | None:
    if event.event_type == "void":
        replay.diagnostics.extend(event_diagnostics)
        return None
    if event.event_id in voided_event_ids:
        return None
    replay.diagnostics.extend(event_diagnostics)
    if _has_error_diagnostic(event_diagnostics):
        return None

    is_tail = mode == "tail"
    if is_tail and _tail_target_lot_missing(event, accumulator):
        return _force_full_result(
            initial_state,
            reason="target_lot_not_active",
            diagnostics=replay.diagnostics,
            transitions=replay.transitions,
            allocations=replay.allocations,
        )

    tail_open_event = (
        accumulator.open_events_by_lot_id.get(str(event.target_lot_id or ""))
        if is_tail and event.event_type in CLOSE_EVENT_TYPES
        else None
    )
    transition = _apply_event_transition(
        event,
        accumulator=accumulator,
        diagnostics=replay.diagnostics,
        evict_finalized=is_tail,
        allocate_economics=is_tail,
        opening_lots=opening_lots,
    )
    return _record_event_transition(
        transition,
        is_tail=is_tail,
        initial_state=initial_state,
        tail_open_event=tail_open_event,
        replay=replay,
    )


def _record_event_transition(
    transition: ProjectionTransition,
    *,
    is_tail: bool,
    initial_state: ResumableProjectionState | None,
    tail_open_event: TradeEvent | None,
    replay: _EventReplayState,
) -> ResumableProjectionResult | None:
    if transition.applied and transition.lot_after is not None:
        if is_tail:
            fallback_reason = _tail_open_fallback_reason(
                transition.event,
                transition.lot_after,
            )
            if fallback_reason is not None:
                return _force_full_result(initial_state, reason=fallback_reason)
        replay.transitions.append(transition)
        lot_id = transition.lot_after.lot_id
        if lot_id not in replay.retained_by_id:
            replay.retained_order.append(lot_id)
        replay.retained_by_id[lot_id] = transition.lot_after
        if transition.finalized and tail_open_event is not None:
            replay.retained_open_events[lot_id] = tail_open_event
    if transition.allocation is not None:
        replay.allocations.append(transition.allocation)
    return None


def _restate_transition_realized_pnl(
    transition: ProjectionTransition,
    lot_after: PositionLot,
    realized_pnl_by_event: dict[str, Decimal],
) -> tuple[ProjectionTransition, PositionLot]:
    before_key = transition.previous_close_event_id or lot_after.open_event_id
    after_key = (
        transition.event.event_id
        if transition.event.event_type in CLOSE_EVENT_TYPES
        else before_key
    )
    if before_key not in realized_pnl_by_event or after_key not in realized_pnl_by_event:
        return transition, lot_after
    before_pnl = realized_pnl_by_event[before_key]
    after_pnl = realized_pnl_by_event[after_key]
    lot_before = transition.lot_before
    before_changed = lot_before is not None and lot_before.realized_pnl != before_pnl
    if not before_changed and lot_after.realized_pnl == after_pnl:
        return transition, lot_after
    restated_after = replace(lot_after, realized_pnl=after_pnl)
    restated_transition = replace(
        transition,
        lot_before=(
            replace(lot_before, realized_pnl=before_pnl)
            if lot_before is not None
            else None
        ),
        lot_after=restated_after,
    )
    return restated_transition, restated_after


def _sync_full_effective_economics(
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    *,
    opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
    voided_event_ids: set[str],
    accumulator: _ProjectionAccumulator,
    replay: _EventReplayState,
) -> tuple[
    tuple[PositionLot, ...],
    tuple[TradeEvent, ...],
    tuple[TradeEvent, ...],
]:
    (
        allocations,
        economic_diagnostics,
        effective_open_events,
        effective_cash_events,
        economic_accumulator,
        realized_pnl_by_event,
    ) = _project_effective_economic_allocations(
        validated_events,
        opening_lots=opening_lots,
        voided_event_ids=voided_event_ids,
        applied_event_ids={
            item.event.event_id for item in replay.transitions if item.applied
        },
    )
    replay.allocations = allocations
    replay.diagnostics.extend(economic_diagnostics)
    for lot_id, open_event in economic_accumulator.open_events_by_lot_id.items():
        if lot_id in accumulator.lots_by_id:
            accumulator.open_events_by_lot_id[lot_id] = open_event
            accumulator.allocated_open_fee_by_lot_id[lot_id] = (
                economic_accumulator.allocated_open_fee_by_lot_id.get(
                    lot_id,
                    Decimal(0),
                )
            )
    for index, transition in enumerate(replay.transitions):
        if not transition.applied or transition.lot_after is None:
            continue
        restated_transition, lot_after = _restate_transition_realized_pnl(
            transition,
            transition.lot_after,
            realized_pnl_by_event,
        )
        replay.transitions[index] = restated_transition
        # Missing effective prefixes retain the chronological structure too:
        # a later uncorrected close/adjust must replace any earlier snapshot.
        accumulator.lots_by_id[lot_after.lot_id] = lot_after
        replay.retained_by_id[lot_after.lot_id] = lot_after
    retained_lots = tuple(
        replay.retained_by_id[lot_id] for lot_id in replay.retained_order
    )
    return retained_lots, effective_open_events, effective_cash_events


def _finalize_tail_replay(
    *,
    accumulator: _ProjectionAccumulator,
    replay: _EventReplayState,
    active_lots: tuple[PositionLot, ...],
) -> tuple[
    tuple[PositionLot, ...],
    tuple[TradeEvent, ...],
    tuple[TradeEvent, ...],
]:
    finalized_lots: list[PositionLot] = []
    finalized_open_events: list[TradeEvent] = []
    for lot_id in replay.retained_order:
        lot = replay.retained_by_id[lot_id]
        if lot_open_quantity(lot) <= 0:
            finalized_lots.append(lot)
            finalized_open_events.append(replay.retained_open_events[lot_id])

    effective_open_events = (
        *(
            accumulator.open_events_by_lot_id[lot_id]
            for lot_id in sorted(accumulator.open_events_by_lot_id)
            if lot_id in accumulator.lots_by_id
        ),
        *finalized_open_events,
    )
    effective_cash_by_id: dict[str, TradeEvent] = {
        event.event_id: event for event in effective_open_events
    }
    for item in replay.transitions:
        if item.allocation is not None:
            effective_cash_by_id[item.event.event_id] = item.event
    return (
        (*active_lots, *finalized_lots),
        effective_open_events,
        tuple(effective_cash_by_id.values()),
    )


def _active_lots_from_accumulator(
    accumulator: _ProjectionAccumulator,
) -> tuple[PositionLot, ...]:
    return tuple(
        accumulator.lots_by_id[lot_id]
        for lot_id in sorted(accumulator.lots_by_id)
        if lot_open_quantity(accumulator.lots_by_id[lot_id]) > 0
    )


def _build_resumable_projection_result(
    *,
    mode: str,
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    accumulator: _ProjectionAccumulator,
    replay: _EventReplayState,
    active_lots: tuple[PositionLot, ...],
    retained_lots: tuple[PositionLot, ...],
    effective_open_events: tuple[TradeEvent, ...],
    effective_cash_events: tuple[TradeEvent, ...],
    build_resumable_state: bool,
) -> ResumableProjectionResult:
    diagnostics = list(replay.diagnostics)
    diagnostics.extend(check_position_lot_invariants(list(retained_lots)))
    diagnostics = _scope_diagnostics(
        diagnostics,
        validated_events=validated_events,
        lots=list(retained_lots),
    )
    is_tail = mode == "tail"
    state = None
    state_error = False
    if not diagnostics and (build_resumable_state or is_tail):
        try:
            state = _resumable_state_from_accumulator(accumulator)
        except (TypeError, ValueError, OverflowError):
            state_error = True
    requires_full_replay = is_tail and bool(diagnostics or state_error)
    if is_tail and diagnostics:
        state_failure_reason: str | None = "tail_diagnostic"
    elif state_error:
        state_failure_reason = "resumable_state_invalid"
    else:
        state_failure_reason = None
    return ResumableProjectionResult(
        state=state,
        active_lots=active_lots,
        retained_lots=retained_lots,
        views=tuple(build_risk_position_views(list(active_lots))),
        allocations=tuple(replay.allocations),
        diagnostics=tuple(diagnostics),
        transitions=tuple(replay.transitions),
        effective_open_events=effective_open_events,
        effective_cash_events=effective_cash_events,
        requires_full_replay=requires_full_replay,
        full_replay_reason=state_failure_reason,
    )


def _validated_events(
    events: list[TradeEvent],
) -> list[tuple[TradeEvent, list[LedgerDiagnostic]]]:
    normalized_events = sorted(
        events,
        key=lambda item: (
            int(item.event_time_ms or 0),
            item.event_type != "open",
            item.event_id,
        ),
    )
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]] = []
    seen_event_ids: set[str] = set()
    for event in normalized_events:
        event_diagnostics = validate_trade_event(event)
        if event.event_id in seen_event_ids:
            event_diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="duplicate_event_id",
                    message="event_id must be unique",
                )
            )
        seen_event_ids.add(event.event_id)
        validated_events.append((event, event_diagnostics))
    return validated_events


def _append_target_event_graph_diagnostics(
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
) -> None:
    events_by_id: dict[str, list[TradeEvent]] = {}
    for event, _diagnostics in validated_events:
        if event.event_id:
            events_by_id.setdefault(event.event_id, []).append(event)
    forbidden_target_types = {"void", "repair", "verification"}
    for event, diagnostics in validated_events:
        if event.event_type not in {"void", "repair"} or not event.target_event_id:
            continue
        target_id = event.target_event_id
        if target_id == event.event_id:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_self_reference",
                    message="event cannot target itself",
                    details={"target_event_id": target_id},
                )
            )
            continue
        targets = events_by_id.get(target_id, [])
        if not targets:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_not_found",
                    message="target_event_id was not found",
                    details={"target_event_id": target_id},
                )
            )
            continue
        if len(targets) != 1:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_ambiguous",
                    message="target_event_id is not unique",
                    details={"target_event_id": target_id, "match_count": len(targets)},
                )
            )
            continue
        target = targets[0]
        if event.contract_key != target.contract_key:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_contract_mismatch",
                    message="void/repair must have the target event's contract identity",
                    details={"target_event_id": target_id},
                )
            )
        # A replacement may retain the original trade time; its separate void
        # still records a control action at or after the event it invalidates.
        if event.event_time_ms < target.event_time_ms:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_time_invalid",
                    message="void/repair cannot precede its target event",
                    details={"target_event_id": target_id},
                )
            )
        if target.event_type in forbidden_target_types:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_event_type_invalid",
                    message="void/repair cannot target a control or verification event",
                    details={
                        "target_event_id": target_id,
                        "target_event_type": target.event_type,
                    },
                )
            )


def build_risk_position_views(lots: list[PositionLot]) -> list[RiskPositionView]:
    grouped: dict[tuple[ContractKey, str], list[PositionLot]] = {}
    for lot in lots:
        if lot_open_quantity(lot) <= 0:
            continue
        grouped.setdefault((lot.contract_key, lot.position_side), []).append(lot)

    views: list[RiskPositionView] = []
    for (contract_key, position_side), group in grouped.items():
        ordered = sorted(group, key=lambda item: (item.opened_at_ms, item.lot_id))
        if contract_key.asset_type == "stock":
            views.append(
                RiskPositionView(
                    position_key=position_key_for(contract_key, position_side),
                    contract_key=contract_key,
                    total_contracts_open=0,
                    lot_ids=tuple(item.lot_id for item in ordered),
                    cash_secured_amount=0.0,
                    underlying_share_locked=0.0,
                    earliest_expiration_ymd="",
                    diagnostics=("multiple_lots",) if len(ordered) > 1 else (),
                    total_shares_open=sum(
                        float(item.shares_open or 0.0) for item in ordered
                    ),
                )
            )
            continue
        total_open = sum(int(item.contracts_open) for item in ordered)
        cash_secured = 0.0
        locked_shares = 0.0
        if position_side == "short" and contract_key.option_type == "put":
            cash_secured = sum(
                float(contract_key.strike) * contract_share_quantity(item.contracts_open, item.multiplier)
                for item in ordered
            )
        if position_side == "short" and contract_key.option_type == "call":
            locked_shares = sum(contract_share_quantity(item.contracts_open, item.multiplier) for item in ordered)
        diagnostics = ("multiple_lots",) if len(ordered) > 1 else ()
        views.append(
            RiskPositionView(
                position_key=position_key_for(contract_key, position_side),
                contract_key=contract_key,
                total_contracts_open=total_open,
                lot_ids=tuple(item.lot_id for item in ordered),
                cash_secured_amount=cash_secured,
                underlying_share_locked=locked_shares,
                earliest_expiration_ymd=contract_key.expiration_ymd,
                diagnostics=diagnostics,
            )
        )
    return sorted(views, key=lambda item: item.position_key)


def _apply_event_transition(
    event: TradeEvent,
    *,
    accumulator: _ProjectionAccumulator,
    diagnostics: list[LedgerDiagnostic],
    evict_finalized: bool,
    allocate_economics: bool,
    opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> ProjectionTransition:
    if event.event_type == "open":
        lot_id = _apply_open_event(
            event,
            lots_by_id=accumulator.lots_by_id,
            diagnostics=diagnostics,
            opening_lots=opening_lots,
        )
        lot_after = accumulator.lots_by_id.get(lot_id or "")
        if lot_id is not None and lot_after is not None:
            accumulator.open_events_by_lot_id[lot_id] = event
            accumulator.allocated_open_fee_by_lot_id[lot_id] = Decimal(0)
            accumulator.last_close_event_id_by_lot_id[lot_id] = None
        return ProjectionTransition(
            event=event,
            lot_before=None,
            lot_after=lot_after,
            applied=lot_after is not None,
        )

    if event.event_type in CLOSE_EVENT_TYPES:
        target_lot_id = str(event.target_lot_id or "")
        lot_before = accumulator.lots_by_id.get(target_lot_id)
        previous_close_event_id = (
            accumulator.last_close_event_id_by_lot_id.get(target_lot_id)
        )
        allocation = _apply_close_event(
            event,
            lots_by_id=accumulator.lots_by_id,
            open_events_by_lot_id=accumulator.open_events_by_lot_id,
            allocated_open_fee_by_lot_id=(
                accumulator.allocated_open_fee_by_lot_id
            ),
            allocation_sequence_by_close_event=(
                accumulator.allocation_sequence_by_close_event
            ),
            diagnostics=diagnostics,
            allocate_economics=allocate_economics,
        )
        lot_after = accumulator.lots_by_id.get(target_lot_id)
        applied = lot_before is not None and lot_after != lot_before
        finalized = bool(applied and lot_after and lot_open_quantity(lot_after) <= 0)
        if applied:
            accumulator.last_close_event_id_by_lot_id[target_lot_id] = (
                event.event_id
            )
        transition = ProjectionTransition(
            event=event,
            lot_before=lot_before,
            lot_after=lot_after,
            previous_close_event_id=previous_close_event_id,
            allocation=allocation,
            applied=applied,
            finalized=finalized,
        )
        if finalized and evict_finalized:
            accumulator.lots_by_id.pop(target_lot_id, None)
            accumulator.open_events_by_lot_id.pop(target_lot_id, None)
            accumulator.allocated_open_fee_by_lot_id.pop(target_lot_id, None)
            accumulator.last_close_event_id_by_lot_id.pop(target_lot_id, None)
        return transition

    if event.event_type == "adjust":
        target_lot_id = str(event.target_lot_id or "")
        lot_before = accumulator.lots_by_id.get(target_lot_id)
        previous_close_event_id = (
            accumulator.last_close_event_id_by_lot_id.get(target_lot_id)
        )
        _apply_adjust_event(
            event,
            lots_by_id=accumulator.lots_by_id,
            diagnostics=diagnostics,
        )
        lot_after = accumulator.lots_by_id.get(target_lot_id)
        applied = lot_before is not None and lot_after != lot_before
        if applied and lot_after is not None:
            open_event = accumulator.open_events_by_lot_id.get(target_lot_id)
            if open_event is not None:
                try:
                    patch = decode_position_lot_patch(
                        event.raw_payload.get("patch")
                    )
                except (TypeError, ValueError):
                    patch = None
                if patch is not None:
                    strategy_patch = {
                        key: patch.value(key)
                        for key in POSITION_LOT_STRATEGY_PATCH_FIELDS
                        if patch.has(key)
                    }
                    accumulator.open_events_by_lot_id[target_lot_id] = (
                        _effective_open_event(
                            open_event,
                            lot=lot_after,
                            strategy_patch=strategy_patch,
                        )
                    )
        finalized = bool(applied and lot_after and lot_open_quantity(lot_after) <= 0)
        transition = ProjectionTransition(
            event=event,
            lot_before=lot_before,
            lot_after=lot_after,
            previous_close_event_id=previous_close_event_id,
            applied=applied,
            finalized=finalized,
        )
        if finalized and evict_finalized:
            accumulator.lots_by_id.pop(target_lot_id, None)
            accumulator.open_events_by_lot_id.pop(target_lot_id, None)
            accumulator.allocated_open_fee_by_lot_id.pop(target_lot_id, None)
            accumulator.last_close_event_id_by_lot_id.pop(target_lot_id, None)
        return transition

    return ProjectionTransition(
        event=event,
        lot_before=None,
        lot_after=None,
    )


def _accumulator_from_resumable_state(
    state: ResumableProjectionState | None,
) -> _ProjectionAccumulator:
    if state is None:
        return _ProjectionAccumulator()
    accumulator = _ProjectionAccumulator()
    for item in state.active_lots:
        accumulator.lots_by_id[item.lot_id] = item.to_position_lot()
        accumulator.open_events_by_lot_id[item.lot_id] = item.open_event
        accumulator.allocated_open_fee_by_lot_id[item.lot_id] = (
            item.allocated_open_fee
        )
        accumulator.last_close_event_id_by_lot_id[item.lot_id] = (
            item.last_close_event_id
        )
    return accumulator


def _resumable_state_from_accumulator(
    accumulator: _ProjectionAccumulator,
) -> ResumableProjectionState:
    return ResumableProjectionState.from_lots(
        ResumableLotState.from_position_lot(
            accumulator.lots_by_id[lot_id],
            open_event=accumulator.open_events_by_lot_id[lot_id],
            allocated_open_fee=accumulator.allocated_open_fee_by_lot_id.get(
                lot_id,
                Decimal(0),
            ),
            last_close_event_id=(
                accumulator.last_close_event_id_by_lot_id.get(lot_id)
            ),
        )
        for lot_id in sorted(accumulator.lots_by_id)
        if lot_open_quantity(accumulator.lots_by_id[lot_id]) > 0
    )


def _force_full_result(
    state: ResumableProjectionState | None,
    *,
    reason: str,
    diagnostics: list[LedgerDiagnostic] | None = None,
    transitions: list[ProjectionTransition] | None = None,
    allocations: list[OptionEconomicAllocation] | None = None,
) -> ResumableProjectionResult:
    active_lots = tuple(
        item.to_position_lot() for item in (state.active_lots if state else ())
    )
    return ResumableProjectionResult(
        state=None,
        active_lots=active_lots,
        retained_lots=active_lots,
        views=tuple(build_risk_position_views(list(active_lots))),
        allocations=tuple(allocations or ()),
        diagnostics=tuple(diagnostics or ()),
        transitions=tuple(transitions or ()),
        effective_open_events=tuple(
            item.open_event for item in (state.active_lots if state else ())
        ),
        effective_cash_events=tuple(
            item.open_event for item in (state.active_lots if state else ())
        ),
        requires_full_replay=True,
        full_replay_reason=reason,
    )


def _project_effective_economic_allocations(
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    *,
    voided_event_ids: set[str],
    applied_event_ids: set[str],
    opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> tuple[
    list[OptionEconomicAllocation],
    list[LedgerDiagnostic],
    tuple[TradeEvent, ...],
    tuple[TradeEvent, ...],
    _ProjectionAccumulator,
    dict[str, Decimal],
]:
    """Fold effective opening facts first, then replay terminal economics once."""

    surviving = [
        event
        for event, event_diagnostics in validated_events
        if event.event_id not in voided_event_ids
        and not any(item.severity == "error" for item in event_diagnostics)
        and (
            event.event_id in applied_event_ids
            or event.event_type == "adjust"
        )
        and event.asset_type != "stock"
    ]
    opens = {
        _opening_lot_id(event, opening_lots): event
        for event in surviving
        if event.event_type == "open"
    }
    effective_lots = {
        lot_id: _opening_lot(event, lot_id, opening_lots)
        for lot_id, event in opens.items()
    }
    effective_events = dict(opens)
    diagnostics: list[LedgerDiagnostic] = []

    for event in surviving:
        if event.event_type != "adjust":
            continue
        lot_id = str(event.target_lot_id or "")
        lot = effective_lots.get(lot_id)
        open_event = effective_events.get(lot_id)
        if lot is None or open_event is None:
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
        if economic_patch:
            try:
                lot = lot.apply_adjust(
                    replace(
                        event,
                        raw_payload={
                            **event.raw_payload,
                            "patch": economic_patch,
                        },
                    )
                )
            except (TypeError, ValueError) as exc:
                diagnostics.append(
                    _lot_diagnostic(
                        event,
                        code="economic_adjust_invalid",
                        message="opening economic adjustment is invalid",
                        lot_id=lot_id,
                        error=str(exc),
                        cohort_time_unreliable="opened_at" in economic_patch,
                    )
                )
                effective_lots.pop(lot_id, None)
                effective_events.pop(lot_id, None)
                continue
            effective_lots[lot_id] = lot

        strategy_patch = {
            key: patch.value(key)
            for key in POSITION_LOT_STRATEGY_PATCH_FIELDS
            if patch.has(key)
        }
        if economic_patch or strategy_patch:
            effective_events[lot_id] = _effective_open_event(
                open_event,
                lot=effective_lots[lot_id],
                strategy_patch=strategy_patch,
            )

    closes_by_lot: dict[str, list[TradeEvent]] = {}
    for event in surviving:
        if event.event_type in CLOSE_EVENT_TYPES:
            closes_by_lot.setdefault(str(event.target_lot_id or ""), []).append(event)

    for lot_id, lot in list(effective_lots.items()):
        error = _effective_open_error(lot, closes_by_lot.get(lot_id, ()))
        if error is None:
            continue
        event = effective_events[lot_id]
        diagnostics.append(
            _lot_diagnostic(
                event,
                code=error[0],
                message=error[1],
                lot_id=lot_id,
                cohort_time_unreliable=error[2],
            )
        )
        effective_lots.pop(lot_id, None)
        effective_events.pop(lot_id, None)

    _validate_combo_attribution(
        effective_lots,
        effective_events,
        diagnostics=diagnostics,
    )

    replay = _ProjectionAccumulator(
        lots_by_id=dict(effective_lots),
        open_events_by_lot_id=dict(effective_events),
        allocated_open_fee_by_lot_id={
            lot_id: Decimal(0) for lot_id in effective_lots
        },
        last_close_event_id_by_lot_id={
            lot_id: None for lot_id in effective_lots
        },
    )
    realized_pnl_by_event = {
        lot.open_event_id: lot.realized_pnl for lot in effective_lots.values()
    }
    allocations: list[OptionEconomicAllocation] = []
    for event in surviving:
        if event.event_type not in CLOSE_EVENT_TYPES:
            continue
        target_lot_id = str(event.target_lot_id or "")
        if target_lot_id not in replay.lots_by_id:
            continue
        lot_before = replay.lots_by_id[target_lot_id]
        allocation = _apply_close_event(
            event,
            lots_by_id=replay.lots_by_id,
            open_events_by_lot_id=replay.open_events_by_lot_id,
            allocated_open_fee_by_lot_id=(
                replay.allocated_open_fee_by_lot_id
            ),
            allocation_sequence_by_close_event=(
                replay.allocation_sequence_by_close_event
            ),
            diagnostics=diagnostics,
            allocate_economics=True,
        )
        lot_after = replay.lots_by_id[target_lot_id]
        # Economic diagnostics can suppress an allocation while still accepting
        # the close. Reuse the lot owner's exact PnL, including its fee contract.
        if lot_after != lot_before:
            realized_pnl_by_event[event.event_id] = lot_after.realized_pnl
        if allocation is not None:
            allocations.append(allocation)
            replay.last_close_event_id_by_lot_id[target_lot_id] = event.event_id

    allocations.sort(
        key=lambda item: (
            item.closed_at_ms,
            item.close_event_id,
            item.allocation_id,
        )
    )
    effective_cash_event_ids = {
        *(event.event_id for event in effective_events.values()),
        *(allocation.close_event_id for allocation in allocations),
    }
    effective_cash_events_by_id = {
        event.event_id: event
        for event in surviving
        if event.event_id in effective_cash_event_ids
    }
    effective_cash_events_by_id.update(
        {event.event_id: event for event in effective_events.values()}
    )
    return (
        allocations,
        diagnostics,
        tuple(effective_events[lot_id] for lot_id in sorted(effective_events)),
        tuple(
            sorted(
                effective_cash_events_by_id.values(),
                key=lambda event: (event.event_time_ms, event.event_id),
            )
        ),
        replay,
        realized_pnl_by_event,
    )


def _effective_open_event(
    open_event: TradeEvent,
    *,
    lot: PositionLot,
    strategy_patch: dict[str, Any],
) -> TradeEvent:
    payload = apply_strategy_metadata_patch(
        open_event.raw_payload,
        strategy_patch,
    )
    return replace(
        open_event,
        event_time_ms=lot.opened_at_ms,
        contract_key=lot.contract_key,
        contracts=lot.contracts_opened,
        price=lot.premium_open,
        currency=lot.currency,
        multiplier=lot.multiplier,
        raw_payload=payload,
    )


def _effective_open_error(
    lot: PositionLot,
    terminal_events: list[TradeEvent] | tuple[TradeEvent, ...],
) -> tuple[str, str, bool] | None:
    try:
        opened_at_ms = int(lot.opened_at_ms)
        opened_date = datetime.fromtimestamp(
            opened_at_ms / 1000,
            tz=_REPORTING_TIMEZONE,
        ).date()
    except (OverflowError, OSError, TypeError, ValueError):
        return (
            "economic_adjust_invalid",
            "effective opening time is invalid",
            True,
        )
    try:
        expiration = date.fromisoformat(lot.contract_key.expiration_ymd)
    except (TypeError, ValueError):
        return (
            "economic_adjust_invalid",
            "effective expiration is invalid",
            False,
        )
    if opened_at_ms <= 0:
        return (
            "economic_adjust_invalid",
            "effective opening time must be positive",
            True,
        )
    if expiration < opened_date:
        return (
            "economic_adjust_invalid",
            "effective expiration precedes opening time",
            False,
        )
    if any(event.event_time_ms < opened_at_ms for event in terminal_events):
        return (
            "economic_adjust_invalid",
            "effective opening time is later than a terminal event",
            True,
        )
    terminated_contracts = sum(int(event.contracts) for event in terminal_events)
    if terminated_contracts > int(lot.contracts_opened):
        return (
            "economic_adjust_non_conserving",
            "effective opening contracts do not cover terminal allocations",
            False,
        )
    return None


def _canonical_combo_member(event: TradeEvent) -> tuple[str, str] | None:
    resolved = resolve_strategy_metadata(
        event.raw_payload,
        source_id=event.event_id,
    )
    if resolved.issues:
        return None
    metadata = resolved.metadata
    group_id = metadata.strategy_group_id or ""
    role = metadata.leg_role
    if (
        not group_id
        or role not in set().union(*_COMBO_ROLE_SETS.values())
        or (
            metadata.strategy != "combo_yield"
            and not group_id.startswith("combo_yield:")
        )
    ):
        return None
    return group_id, role


def _validate_combo_attribution(
    lots: dict[str, PositionLot],
    events: dict[str, TradeEvent],
    *,
    diagnostics: list[LedgerDiagnostic],
) -> None:
    grouped: dict[
        str,
        list[tuple[str, PositionLot, TradeEvent, str]],
    ] = {}
    for lot_id, event in events.items():
        member = _canonical_combo_member(event)
        if member is None:
            continue
        group_id, role = member
        grouped.setdefault(group_id, []).append(
            (lot_id, lots[lot_id], event, role)
        )

    for group_id, members in grouped.items():
        roles = {role for _lot_id, _lot, _event, role in members}
        kind = next(
            (
                candidate
                for candidate, expected in _COMBO_ROLE_SETS.items()
                if roles & expected
            ),
            None,
        )
        valid = bool(
            kind
            and group_id
            and roles == _COMBO_ROLE_SETS[kind]
            and len(members) == 2
        )
        by_role = {
            role: (lot_id, lot, event)
            for lot_id, lot, event, role in members
        }
        if valid and kind == "csp_lc":
            put_id, put, _put_event = by_role["funding_put"]
            call_id, call, _call_event = by_role["participation_call"]
            valid = _valid_combo_pair(put, call, kind=kind)
        elif valid and kind == "cc_lp":
            call_id, call, _call_event = by_role["short_call"]
            put_id, put, _put_event = by_role["long_put"]
            valid = _valid_combo_pair(put, call, kind=kind)
        if valid:
            continue
        if len(members) == 1:
            continue

        for lot_id, _lot, event, _role in members:
            events[lot_id] = _without_combo_attribution(event)
        accounts = {lot.contract_key.account for _id, lot, _event, _role in members}
        brokers = {lot.contract_key.broker for _id, lot, _event, _role in members}
        diagnostics.append(
            LedgerDiagnostic(
                event_id=members[0][2].event_id,
                severity="warning",
                code=(
                    f"{kind}_membership_incomplete"
                    if kind in _COMBO_ROLE_SETS
                    else "combo_membership_incomplete"
                ),
                message="combo attribution requires one exact surviving signed-leg pair",
                details={
                    "strategy_group_id": group_id or None,
                    "target_lot_ids": sorted(item[0] for item in members),
                },
                account=next(iter(accounts)) if len(accounts) == 1 else None,
                broker=next(iter(brokers)) if len(brokers) == 1 else None,
            )
        )


def _valid_combo_pair(
    put: PositionLot,
    call: PositionLot,
    *,
    kind: str,
) -> bool:
    put_key = put.contract_key
    call_key = call.contract_key
    expected_sides = (
        ("short", "long") if kind == "csp_lc" else ("long", "short")
    )
    valid = (
        put_key.option_type == "put"
        and call_key.option_type == "call"
        and (put.position_side, call.position_side) == expected_sides
        and put.contracts_opened == call.contracts_opened > 0
        and put_key.broker == call_key.broker
        and put_key.account == call_key.account
        and put_key.underlying_symbol == call_key.underlying_symbol
        and put.currency == call.currency
        and Decimal(str(put.multiplier)) == Decimal(str(call.multiplier))
        and Decimal(str(put_key.strike)) < Decimal(str(call_key.strike))
    )
    if not valid:
        return False
    if kind == "cc_lp":
        return put_key.expiration_ymd == call_key.expiration_ymd
    return put_key.expiration_ymd <= call_key.expiration_ymd


def _without_combo_attribution(event: TradeEvent) -> TradeEvent:
    payload = apply_strategy_metadata_patch(
        event.raw_payload,
        {
            "strategy": None,
            "leg_role": None,
            "strategy_group_id": None,
        },
    )
    return replace(event, raw_payload=payload)


def _lot_diagnostic(
    event: TradeEvent,
    *,
    code: str,
    message: str,
    lot_id: str,
    error: str | None = None,
    cohort_time_unreliable: bool | None = None,
) -> LedgerDiagnostic:
    details: dict[str, Any] = {"target_lot_id": lot_id}
    if error:
        details["error"] = error
    if cohort_time_unreliable is not None:
        details["cohort_time_unreliable"] = cohort_time_unreliable
    return LedgerDiagnostic(
        event_id=event.event_id,
        severity="warning",
        code=code,
        message=message,
        details=details,
        account=event.contract_key.account,
        broker=event.contract_key.broker,
    )


def _scope_diagnostics(
    diagnostics: list[LedgerDiagnostic],
    *,
    validated_events: list[tuple[TradeEvent, list[LedgerDiagnostic]]],
    lots: list[PositionLot],
) -> list[LedgerDiagnostic]:
    if not diagnostics:
        return diagnostics
    events_by_id: dict[str, list[TradeEvent]] = {}
    opens_by_lot: dict[str, TradeEvent] = {}
    for event, _event_diagnostics in validated_events:
        events_by_id.setdefault(event.event_id, []).append(event)
        if event.event_type == "open" and not any(
            item.severity == "error" for item in _event_diagnostics
        ):
            opens_by_lot[lot_id_for_open_event(event)] = event
    lots_by_id = {lot.lot_id: lot for lot in lots}

    scoped: list[LedgerDiagnostic] = []
    for diagnostic in diagnostics:
        if diagnostic.account or diagnostic.broker:
            scoped.append(diagnostic)
            continue
        account: str | None = None
        broker: str | None = None
        matches = events_by_id.get(diagnostic.event_id, ())
        if len(matches) == 1:
            account = matches[0].contract_key.account
            broker = matches[0].contract_key.broker
        details = diagnostic.details if isinstance(diagnostic.details, dict) else {}
        target_lot_id = str(details.get("target_lot_id") or "").strip()
        if target_lot_id:
            target = lots_by_id.get(target_lot_id)
            if target is not None:
                account = target.contract_key.account
                broker = target.contract_key.broker
            elif target_lot_id in opens_by_lot:
                target_event = opens_by_lot[target_lot_id]
                account = target_event.contract_key.account
                broker = target_event.contract_key.broker
        scoped.append(
            replace(
                diagnostic,
                account=account,
                broker=broker,
            )
        )
    return scoped


def _opening_lot_id(
    event: TradeEvent, opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> str:
    cached = opening_lots.get(id(event))
    return cached[1].lot_id if cached is not None else lot_id_for_open_event(event)


def _opening_lot(
    event: TradeEvent, lot_id: str, opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> PositionLot:
    if event.asset_type == "stock":
        return PositionLot.from_open_event(event, lot_id=lot_id)
    key = id(event)
    if key not in opening_lots:
        opening_lots[key] = event, PositionLot.from_open_event(event, lot_id=lot_id)
    return opening_lots[key][1]


def _apply_open_event(
    event: TradeEvent,
    *,
    lots_by_id: dict[str, PositionLot],
    diagnostics: list[LedgerDiagnostic],
    opening_lots: dict[int, tuple[TradeEvent, PositionLot]],
) -> str | None:
    lot_id = _opening_lot_id(event, opening_lots)
    if lot_id in lots_by_id:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="duplicate_lot_id",
                message="open event produced an existing lot_id",
                details={"lot_id": lot_id},
            )
        )
        return None
    lots_by_id[lot_id] = _opening_lot(event, lot_id, opening_lots)
    return lot_id


def _apply_close_event(
    event: TradeEvent,
    *,
    lots_by_id: dict[str, PositionLot],
    open_events_by_lot_id: dict[str, TradeEvent],
    allocated_open_fee_by_lot_id: dict[str, Decimal],
    allocation_sequence_by_close_event: dict[str, int],
    diagnostics: list[LedgerDiagnostic],
    allocate_economics: bool = True,
) -> OptionEconomicAllocation | None:
    target_lot_id = event.target_lot_id or ""
    lot = lots_by_id.get(target_lot_id)
    if lot is None:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="target_lot_not_found",
                message="close event target_lot_id was not found",
                details={"target_lot_id": target_lot_id},
            )
        )
        return None
    if lot.contract_key != event.contract_key or (
        event.position_side is not None and lot.position_side != event.position_side
    ):
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="target_contract_mismatch",
                message="close event contract_key does not match target lot",
                details={
                    "target_lot_id": target_lot_id,
                    "lot_contract_key": lot.contract_key.to_dict(),
                    "event_contract_key": event.contract_key.to_dict(),
                },
            )
        )
        return None
    if lot_open_quantity(lot) <= 0:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="target_lot_already_closed",
                message="close event targeted a lot with no open contracts",
                details={"target_lot_id": target_lot_id},
            )
        )
        return None
    if event.contracts > lot_open_quantity(lot):
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="close_contracts_exceed_open",
                message="close event contracts exceed target lot contracts_open",
                details={
                    "target_lot_id": target_lot_id,
                    "contracts_requested": str(event.contracts) if lot_is_stock(lot) else event.contracts,
                    "contracts_open": str(lot_open_quantity(lot)) if lot_is_stock(lot) else lot_open_quantity(lot),
                },
            )
        )
        return None
    open_event = open_events_by_lot_id.get(target_lot_id)
    if open_event is None:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="open_event_not_found_for_lot",
                message="close allocation could not resolve the lot open event",
                details={"target_lot_id": target_lot_id, "open_event_id": lot.open_event_id},
            )
        )
        return None
    allocation: OptionEconomicAllocation | None = None
    allocated_before = allocated_open_fee_by_lot_id.get(target_lot_id, Decimal(0))
    allocated_after = allocated_before
    sequence = int(allocation_sequence_by_close_event.get(event.event_id, 0))
    if allocate_economics and not lot_is_stock(lot):
        unit_mismatch = _economic_unit_mismatch(lot, event)
        if unit_mismatch:
            diagnostics.append(
                LedgerDiagnostic(
                    event_id=event.event_id,
                    severity="error",
                    code="target_economic_units_mismatch",
                    message="close event currency or multiplier does not match target lot",
                    details={"target_lot_id": target_lot_id, **unit_mismatch},
                )
            )
            allocated_after = _advance_open_fee_state_without_allocation(
                lot=lot,
                open_event=open_event,
                close_event=event,
                allocated_before=allocated_before,
                diagnostics=diagnostics,
            )
        else:
            try:
                allocation, allocated_after = build_option_economic_allocation(
                    lot=lot,
                    open_event=open_event,
                    close_event=event,
                    sequence=sequence,
                    open_fee_allocated_before=allocated_before,
                )
            except (TypeError, ValueError) as exc:
                diagnostics.append(
                    LedgerDiagnostic(
                        event_id=event.event_id,
                        severity="error",
                        code="economic_allocation_failed",
                        message="close event economic allocation failed",
                        details={"target_lot_id": target_lot_id, "error": str(exc)},
                    )
                )
                allocated_after = _advance_open_fee_state_without_allocation(
                    lot=lot,
                    open_event=open_event,
                    close_event=event,
                    allocated_before=allocated_before,
                    diagnostics=diagnostics,
                )
    lot_fee = fee_fact_for_event(event)
    actual_fee_amount = (
        lot_fee.amount
        if lot_fee.basis.value == "actual" and lot_fee.amount is not None
        else (None if lot_is_stock(lot) else Decimal("0"))
    )
    # Keep the lot's closing-event pointers identical in full and tail replay.
    lots_by_id[target_lot_id] = lot.apply_close(
        event,
        actual_fee_amount=actual_fee_amount,
        retain_close_event_ids=True,
    )
    allocated_open_fee_by_lot_id[target_lot_id] = allocated_after
    if allocate_economics and allocation is not None:
        allocation_sequence_by_close_event[event.event_id] = sequence + 1
    return allocation


def _economic_unit_mismatch(lot: PositionLot, event: TradeEvent) -> dict[str, Any]:
    details: dict[str, Any] = {}
    lot_currency = str(lot.currency or "").strip().upper()
    event_currency = str(event.currency or "").strip().upper()
    if lot_currency != event_currency:
        details.update(lot_currency=lot_currency, event_currency=event_currency)
    try:
        lot_multiplier = Decimal(str(lot.multiplier))
        event_multiplier = Decimal(str(event.multiplier))
    except Exception as exc:
        details["multiplier_error"] = str(exc)
    else:
        if lot_multiplier != event_multiplier:
            details.update(lot_multiplier=str(lot_multiplier), event_multiplier=str(event_multiplier))
    return details


def _advance_open_fee_state_without_allocation(
    *,
    lot: PositionLot,
    open_event: TradeEvent,
    close_event: TradeEvent,
    allocated_before: Decimal,
    diagnostics: list[LedgerDiagnostic],
) -> Decimal:
    try:
        _fee, allocated_after = allocate_open_fee_for_close(
            lot=lot,
            open_event=open_event,
            close_contracts=int(close_event.contracts),
            open_fee_allocated_before=allocated_before,
        )
        return allocated_after
    except (TypeError, ValueError) as exc:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=close_event.event_id,
                severity="error",
                code="open_fee_allocation_state_failed",
                message="open fee allocation state could not advance for an unallocated close",
                details={"target_lot_id": lot.lot_id, "error": str(exc)},
            )
        )
        return allocated_before


def _apply_adjust_event(
    event: TradeEvent,
    *,
    lots_by_id: dict[str, PositionLot],
    diagnostics: list[LedgerDiagnostic],
) -> None:
    target_lot_id = event.target_lot_id or ""
    lot = lots_by_id.get(target_lot_id)
    if lot is None:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="target_lot_not_found",
                message="adjust event target_lot_id was not found",
                details={"target_lot_id": target_lot_id},
            )
        )
        return
    if lot.contract_key != event.contract_key:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="target_contract_mismatch",
                message="adjust event contract_key does not match target lot",
                details={
                    "target_lot_id": target_lot_id,
                    "lot_contract_key": lot.contract_key.to_dict(),
                    "event_contract_key": event.contract_key.to_dict(),
                },
            )
        )
        return
    try:
        lots_by_id[target_lot_id] = lot.apply_adjust(event)
    except ValueError as exc:
        diagnostics.append(
            LedgerDiagnostic(
                event_id=event.event_id,
                severity="error",
                code="adjust_patch_invalid",
                message="adjust event patch is invalid",
                details={"target_lot_id": target_lot_id, "error": str(exc)},
            )
        )
