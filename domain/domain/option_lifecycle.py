from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from domain.domain.expiration_dates import MARKET_TIMEZONES
from domain.domain.symbol_identity import symbol_market
from domain.domain.lifecycle_timing import (
    INSTRUMENT_POLICY_REGISTRY,
    INSTRUMENT_POLICY_SCHEMA,
    canonical_hash,
    derive_effective_lifecycle_timing,
    instrument_policy_matches,
)
from domain.domain.lifecycle_allocation import (
    AllocationResolution,
    normalize_target_manifest,
    resolve_allocations,
)


LIFECYCLE_CASE_SCHEMA = "lifecycle_case.v2"
PENDING_ELAPSED_HOURS = 72
ASSIGNMENT_WAITING_STATUS = "waiting_settlement_evidence"
PENDING_STATUSES = {
    "pending",
    ASSIGNMENT_WAITING_STATUS,
    "needs_review",
    "partially_resolved",
}
FINAL_STATUSES = {"ledger_written"}

SUPPORTED_LAST_TRADE_SOURCES = frozenset({
    "broker_contract_metadata",
    "instrument_policy_registry",
})


@dataclass(frozen=True)
class LifecycleReadModel:
    lifecycle_state: str
    lifecycle_reason_codes: tuple[str, ...]
    observation_start_ms: int | None
    pending_until_ms: int | None
    resolved_contracts_by_lot: dict[str, int]
    remaining_contracts_by_lot: dict[str, int]
    resolved_contracts_by_terminal_type: dict[str, int]
    reserved_contracts_by_lot: dict[str, int]
    closure_fact: str
    reason_state: str
    close_reason: str | None
    actionable: bool


def normalize_market(market: Any) -> str:
    value = str(market or "").strip().upper()
    aliases = {"USA": "US", "NYSE": "US", "NASDAQ": "US", "HONG_KONG": "HK"}
    return aliases.get(value, value)


def expiration_observation_start_ms(expiration_ymd: str, market: str) -> int | None:
    observed, _ = _expiration_observation_boundary(expiration_ymd, market)
    return observed


def _expiration_observation_boundary(expiration_ymd: str, market: str) -> tuple[int | None, str | None]:
    market_code = normalize_market(market)
    timezone_name = MARKET_TIMEZONES.get(market_code)
    if not timezone_name:
        return None, "market_expiration_policy_missing"
    try:
        expiration_date = date.fromisoformat(str(expiration_ymd or "").strip())
    except ValueError:
        return None, "expiration_date_invalid"
    next_day = expiration_date + timedelta(days=1)
    observed = datetime.combine(next_day, time.min, tzinfo=ZoneInfo(timezone_name))
    return int(observed.timestamp() * 1000), None


def lifecycle_case_key(
    *,
    account: str,
    broker: str,
    contract_key: str,
    position_side: str,
    expiration_ymd: str,
    target_lot_ids: list[str] | tuple[str, ...],
    futu_account_id: str | None = None,
) -> str:
    account_value = str(account or "").strip().lower()
    broker_value = str(broker or "").strip().lower()
    contract = str(contract_key or "").strip()
    side = str(position_side or "").strip().lower()
    expiration = str(expiration_ymd or "").strip()
    lot_ids = sorted(str(item or "").strip() for item in target_lot_ids if str(item or "").strip())
    if not account_value or not broker_value or not contract or not side or not expiration or not lot_ids:
        raise ValueError("lifecycle case key requires account, broker, contract, side, expiration and target lots")
    if len(lot_ids) != len(set(lot_ids)):
        raise ValueError("lifecycle case key target lot ids must be unique")
    pieces = (
        account_value,
        broker_value,
        contract,
        side,
        expiration,
        ",".join(lot_ids),
    )
    futu_account_value = str(futu_account_id or "").strip()
    if futu_account_value:
        pieces = (*pieces, futu_account_value)
    return hashlib.sha256("\x1f".join(pieces).encode("utf-8")).hexdigest()


def build_lifecycle_case(
    *,
    account: str,
    broker: str,
    contract_key: str,
    position_side: str,
    expiration_ymd: str,
    market: str,
    target_contracts_by_lot: dict[str, Any],
    futu_account_id: str | None = None,
) -> dict[str, Any]:
    target_manifest = normalize_target_manifest(target_contracts_by_lot)
    observation_start, boundary_reason = _expiration_observation_boundary(expiration_ymd, market)
    case_key = lifecycle_case_key(
        account=account,
        broker=broker,
        contract_key=contract_key,
        position_side=position_side,
        expiration_ymd=expiration_ymd,
        target_lot_ids=tuple(target_manifest),
        futu_account_id=futu_account_id,
    )
    if observation_start is None:
        status = "needs_review"
        reason_codes = [boundary_reason or "market_expiration_policy_missing"]
        pending_until = None
    else:
        status = "waiting_settlement_evidence"
        reason_codes = []
        pending_until = observation_start + PENDING_ELAPSED_HOURS * 60 * 60 * 1000
    return {
        "schema_version": LIFECYCLE_CASE_SCHEMA,
        "case_id": case_key,
        "case_key": case_key,
        "account": str(account or "").strip().lower(),
        "broker": str(broker or "").strip().lower(),
        "futu_account_id": str(futu_account_id or "").strip() or None,
        "contract_key": str(contract_key or "").strip(),
        "position_side": str(position_side or "").strip().lower(),
        "expiration_ymd": str(expiration_ymd or "").strip(),
        "target_contracts_by_lot": target_manifest,
        "observation_start_ms": observation_start,
        "pending_until_ms": pending_until,
        "status": status,
        "reason_codes": reason_codes,
    }


def _active_close_event_id(allocation: dict[str, Any], voided: set[str]) -> str | None:
    if str(allocation.get("terminal_type") or "").strip().lower() != "close":
        return None
    event_id = str(allocation.get("canonical_terminal_event_id") or "").strip()
    return None if event_id in voided or bool(allocation.get("voided")) else event_id


def _index_lifecycle_events(trade_events: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(event.get("event_id") or ""): event for event in trade_events if isinstance(event, dict)}


def pending_close_quantities(
    allocations: Iterable[dict[str, Any]],
    trade_events: Iterable[dict[str, Any]],
    *,
    void_event_ids: Iterable[str] = (),
    _events_by_id: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Read reason-pending quantities from effective close events."""
    voided = set(void_event_ids)
    pending: dict[str, int] = {}
    for allocation in allocations:
        event_id = _active_close_event_id(allocation, voided)
        if event_id is None:
            continue
        if _events_by_id is None:
            _events_by_id = _index_lifecycle_events(trade_events)
        event = _events_by_id.get(event_id)
        if event is None:
            raise ValueError("lifecycle_close_event_missing")
        payload = event.get("raw_payload") or {}
        if not isinstance(payload, dict):
            raise ValueError("lifecycle_close_payload_invalid")
        if str(payload.get("close_type") or "").strip().lower() != "cause_pending":
            continue
        lot_id = str(allocation.get("target_lot_id") or "").strip()
        quantity = int(allocation.get("contracts_allocated") or 0)
        if not lot_id or quantity <= 0:
            raise ValueError("lifecycle_pending_close_allocation_invalid")
        pending[lot_id] = pending.get(lot_id, 0) + quantity
    return pending


def derive_lifecycle_read_model(
    *,
    expiration_ymd: str,
    market: str,
    target_contracts_by_lot: dict[str, Any],
    allocations: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    void_event_ids: Iterable[str] = (),
    accepted_option_close_contracts_by_lot: dict[str, Any] | None = None,
    pending_close_contracts_by_lot: dict[str, int] | None = None,
    now_ms: int | None = None,
    conflict_reason_codes: list[str] | tuple[str, ...] = (),
    orphan_evidence: bool = False,
    quantity_drift: bool = False,
    observation_start_ms_override: int | None = None,
    pending_until_ms_override: int | None = None,
) -> LifecycleReadModel:
    target_manifest = normalize_target_manifest(target_contracts_by_lot)
    pending_close = dict(pending_close_contracts_by_lot or {})
    reservation, reservation_reasons = _reservation_overlay(
        target_manifest=target_manifest,
        allocations=allocations,
        void_event_ids=void_event_ids,
        accepted_option_close_contracts_by_lot=accepted_option_close_contracts_by_lot,
    )
    observation_start, boundary_reason = _expiration_observation_boundary(
        expiration_ymd,
        market,
    )
    if observation_start_ms_override is not None:
        observation_start = int(observation_start_ms_override)
        boundary_reason = None
    if observation_start is None:
        target = resolve_allocations(
            target_manifest,
            allocations,
            void_event_ids=void_event_ids,
        )
        return _read_model(
            state="needs_review",
            reasons=tuple(
                sorted(
                    set(
                        (
                            boundary_reason
                            or "market_expiration_policy_missing",
                            *reservation_reasons,
                        )
                    )
                )
            ),
            observation_start=None,
            pending_until=None,
            resolution=target,
            reservation=reservation,
        )
    pending_until = (
        int(pending_until_ms_override)
        if pending_until_ms_override is not None
        else observation_start
        + PENDING_ELAPSED_HOURS * 60 * 60 * 1000
    )
    resolution = resolve_allocations(
        target_manifest,
        allocations,
        void_event_ids=void_event_ids,
    )
    explicit_conflicts = tuple(sorted(set(str(item) for item in conflict_reason_codes if str(item))))
    if resolution.status == "conflict" or explicit_conflicts or reservation_reasons:
        return _read_model(
            state="conflict",
            reasons=tuple(
                sorted(
                    set(
                        resolution.reason_codes
                        + explicit_conflicts
                        + reservation_reasons
                    )
                )
            ),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if quantity_drift:
        return _read_model(
            state="conflict",
            reasons=("target_lot_quantity_drift",),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if orphan_evidence:
        return _read_model(
            state="needs_review",
            reasons=("evidence_without_allocation",),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    current_ms = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
    deadline_reason_codes = (
        ("settlement_evidence_deadline_elapsed",)
        if pending_until_ms_override is not None
        else ("lifecycle_timing_policy_unavailable",)
    )
    if any(pending_close.values()):
        if any(
            lot_id not in target_manifest
            or int(quantity) <= 0
            or int(quantity) > int(resolution.resolved_contracts_by_lot.get(lot_id, 0))
            for lot_id, quantity in pending_close.items()
        ):
            return _read_model(
                state="conflict", reasons=("pending_close_quantity_conflict",),
                observation_start=observation_start, pending_until=pending_until,
                resolution=resolution, reservation=reservation,
            )
        state = "settlement_pending" if resolution.remaining_contracts == 0 else "partially_resolved"
        reasons = ("close_reason_pending",)
        if current_ms >= pending_until:
            state = "needs_review"
            reasons = deadline_reason_codes
        return _read_model(
            state=state,
            reasons=reasons,
            observation_start=observation_start, pending_until=pending_until,
            resolution=resolution, reservation=reservation,
            pending_close=pending_close,
        )
    if current_ms < observation_start and not any(reservation.values()):
        return _read_model(
            state="open",
            reasons=(),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if resolution.remaining_contracts == 0:
        terminal_types = set(resolution.resolved_contracts_by_terminal_type)
        if terminal_types == {"assignment"}:
            state = "assigned"
        elif terminal_types == {"exercise"}:
            state = "exercised"
        elif terminal_types == {"expire_close"}:
            state = "expired_unassigned"
        elif terminal_types == {"close"}:
            state = "closed"
        else:
            state = "resolved_mixed"
        return _read_model(
            state=state,
            reasons=(),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if resolution.resolved_contracts > 0 and current_ms < pending_until:
        return _read_model(
            state="partially_resolved",
            reasons=("terminal_evidence_partial",),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if any(reservation.values()):
        return _read_model(
            state="settlement_pending",
            reasons=("awaiting_settlement_evidence",),
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    if current_ms >= pending_until:
        return _read_model(
            state="needs_review",
            reasons=deadline_reason_codes,
            observation_start=observation_start,
            pending_until=pending_until,
            resolution=resolution,
            reservation=reservation,
        )
    return _read_model(
        state="settlement_pending",
        reasons=("awaiting_settlement_evidence",),
        observation_start=observation_start,
        pending_until=pending_until,
        resolution=resolution,
        reservation=reservation,
    )


def _reservation_overlay(
    *,
    target_manifest: dict[str, int],
    allocations: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    void_event_ids: Iterable[str],
    accepted_option_close_contracts_by_lot: dict[str, Any] | None,
) -> tuple[dict[str, int], tuple[str, ...]]:
    resolution = resolve_allocations(
        target_manifest,
        allocations,
        void_event_ids=void_event_ids,
    )
    raw = accepted_option_close_contracts_by_lot or {}
    if not isinstance(raw, dict):
        return ({lot_id: 0 for lot_id in target_manifest}, ("reservation_manifest_invalid",))
    reservation = {lot_id: 0 for lot_id in target_manifest}
    reasons: set[str] = set()
    for raw_lot_id, raw_contracts in raw.items():
        lot_id = str(raw_lot_id or "").strip()
        if lot_id not in target_manifest or isinstance(raw_contracts, bool):
            reasons.add("reservation_target_unknown")
            continue
        try:
            numeric = Decimal(str(raw_contracts))
            contracts = int(numeric)
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            reasons.add("reservation_quantity_invalid")
            continue
        if not numeric.is_finite() or contracts <= 0 or numeric != contracts:
            reasons.add("reservation_quantity_invalid")
            continue
        effective_remaining = resolution.remaining_contracts_by_lot.get(lot_id, 0)
        if contracts > effective_remaining:
            reasons.add("reservation_exceeds_effective_remaining")
            continue
        reservation[lot_id] = contracts
    return reservation, tuple(sorted(reasons))


def _read_model(
    *,
    state: str,
    reasons: tuple[str, ...],
    observation_start: int | None,
    pending_until: int | None,
    resolution: AllocationResolution,
    reservation: dict[str, int],
    pending_close: dict[str, int] | None = None,
) -> LifecycleReadModel:
    covered_by_lot = {
        lot_id: int(resolution.resolved_contracts_by_lot.get(lot_id, 0))
        + int(reservation.get(lot_id, 0))
        for lot_id in resolution.target_contracts_by_lot
    }
    covered_total = sum(covered_by_lot.values())
    target_total = sum(resolution.target_contracts_by_lot.values())
    if state == "conflict":
        closure_fact = "closure_conflict"
    elif covered_total <= 0:
        closure_fact = "open"
    elif covered_total < target_total:
        closure_fact = "partial_close_observed"
    else:
        closure_fact = "option_leg_closed"

    if state == "conflict":
        reason_state = "conflict"
    elif any((pending_close or {}).values()):
        # A review deadline does not resolve the economic close's pending reason.
        reason_state = "cause_pending"
    elif state == "needs_review":
        reason_state = "needs_review"
    elif resolution.remaining_contracts == 0:
        reason_state = "resolved"
    elif resolution.resolved_contracts > 0:
        reason_state = "partially_resolved"
    elif any(reservation.values()):
        reason_state = "cause_pending"
    else:
        reason_state = "not_started"

    terminal_types = set(resolution.resolved_contracts_by_terminal_type)
    close_reason = None
    if reason_state == "resolved" and len(terminal_types) == 1:
        terminal_type = next(iter(terminal_types))
        close_reason = {
            "close": "trade_close",
            "assignment": "assignment",
            "exercise": "exercise",
            "expire_close": "expiration_no_settlement",
        }.get(terminal_type)
    return LifecycleReadModel(
        lifecycle_state=state,
        lifecycle_reason_codes=reasons,
        observation_start_ms=observation_start,
        pending_until_ms=pending_until,
        resolved_contracts_by_lot=resolution.resolved_contracts_by_lot,
        remaining_contracts_by_lot=resolution.remaining_contracts_by_lot,
        resolved_contracts_by_terminal_type=resolution.resolved_contracts_by_terminal_type,
        reserved_contracts_by_lot=dict(reservation),
        closure_fact=closure_fact,
        reason_state=reason_state,
        close_reason=close_reason,
        actionable=state == "open" and not any(reservation.values()),
    )


__all__ = [
    "ASSIGNMENT_WAITING_STATUS",
    "FINAL_STATUSES",
    "INSTRUMENT_POLICY_REGISTRY",
    "INSTRUMENT_POLICY_SCHEMA",
    "instrument_policy_matches",
    "LIFECYCLE_CASE_SCHEMA",
    "LifecycleReadModel",
    "MARKET_TIMEZONES",
    "SUPPORTED_LAST_TRADE_SOURCES",
    "PENDING_ELAPSED_HOURS",
    "PENDING_STATUSES",
    "build_lifecycle_case",
    "derive_lifecycle_read_model",
    "expiration_observation_start_ms",
    "lifecycle_case_key",
    "normalize_market",
    "pending_close_quantities",
]


class LifecycleCaseDataError(ValueError):
    """A malformed case-local fact that may be isolated by a batch reader."""


def build_lifecycle_read_models_from_resolved_account(
    *,
    cases: list[dict[str, Any]],
    allocations: list[dict[str, Any]],
    trade_events: list[dict[str, Any]],
    timing_policies: list[dict[str, Any]],
    position_lots: list[dict[str, Any]],
    account_resolution: Mapping[str, Any],
    void_event_ids: tuple[str, ...] | list[str] = (),
    now_ms: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Build lot models from one already-resolved account generation."""

    cases_by_id = {
        str(item.get("case_id") or "").strip(): dict(item)
        for item in cases
        if isinstance(item, dict)
        and str(item.get("case_id") or "").strip()
    }
    allocations_by_case: dict[str, list[dict[str, Any]]] = {}
    for item in allocations:
        if not isinstance(item, dict):
            continue
        allocations_by_case.setdefault(
            str(item.get("case_id") or "").strip(),
            [],
        ).append(dict(item))
    timing_by_case = {
        str(item.get("case_id") or "").strip(): dict(item)
        for item in timing_policies
        if isinstance(item, dict)
        and str(item.get("case_id") or "").strip()
    }
    lots_by_id = {
        str(item.get("record_id") or "").strip(): dict(item.get("fields") or {})
        for item in position_lots
        if isinstance(item, dict)
        and str(item.get("record_id") or "").strip()
    }
    tokens_by_case = {
        str(item.get("case_id") or "").strip(): dict(item)
        for item in account_resolution.get("generation_tokens") or []
        if isinstance(item, Mapping)
        and str(item.get("case_id") or "").strip()
    }
    voided = set(void_event_ids)
    events_by_id = (
        _index_lifecycle_events(trade_events)
        if any(_active_close_event_id(item, voided) is not None
               for case_allocations in allocations_by_case.values() for item in case_allocations)
        else None
    )
    output: dict[str, dict[str, Any]] = {}
    for raw_resolution in account_resolution.get("case_resolutions") or []:
        if not isinstance(raw_resolution, Mapping):
            continue
        case_resolution = dict(raw_resolution)
        case_id = str(case_resolution.get("case_id") or "").strip()
        lifecycle_case = cases_by_id.get(case_id)
        generation_token = tokens_by_case.get(case_id)
        if lifecycle_case is None or generation_token is None:
            continue
        target_ids = sorted(
            str(item or "").strip()
            for item in dict(
                lifecycle_case.get("target_contracts_by_lot") or {}
            )
            if str(item or "").strip()
        )
        try:
            model = build_lifecycle_case_read_model_from_resolved_facts(
                lifecycle_case=lifecycle_case,
                case_resolution=case_resolution,
                generation_token=generation_token,
                allocations=allocations_by_case.get(case_id, []),
                trade_events=trade_events,
                timing_policy=timing_by_case.get(case_id),
                position_lot_fields_by_id=lots_by_id,
                void_event_ids=tuple(void_event_ids),
                _events_by_id=events_by_id,
                now_ms=now_ms,
            )
        except LifecycleCaseDataError as exc:
            model = _isolated_case_error_model(
                lifecycle_case=lifecycle_case,
                case_id=case_id,
                generation_token=generation_token,
                error=exc,
            )
        for lot_id in target_ids:
            if lot_id not in output:
                output[lot_id] = dict(model)
                continue
            prior = output[lot_id]
            case_ids = sorted(
                {
                    str(prior.get("lifecycle_case_id") or ""),
                    case_id,
                }
                - {""}
            )
            output[lot_id] = {
                **prior,
                "lifecycle_state": "conflict",
                "lifecycle_case_ids": case_ids,
                "lifecycle_evidence_status": "conflict",
                "lifecycle_reason_codes": sorted(
                    {
                        *prior.get("lifecycle_reason_codes", []),
                        *model.get("lifecycle_reason_codes", []),
                        "reservation_target_overlap",
                    }
                ),
                "reason_state": "conflict",
                "actionable": False,
            }
    return output


_NON_ACTIONABLE_REASON_STATES = frozenset(
    {
        "cause_pending",
        "partially_resolved",
        "needs_review",
        "conflict",
    }
)
_PERSISTED_OVERRIDE_STATES = frozenset({"needs_review", "conflict"})


def _non_empty_reason_codes(values: Any) -> list[str]:
    return [
        str(item)
        for item in values or ()
        if str(item or "").strip()
    ]


def _sorted_non_empty_field(
    items: Iterable[Mapping[str, Any]],
    field_name: str,
) -> list[str]:
    values = []
    for item in items:
        text = str(item.get(field_name) or "").strip()
        if text:
            values.append(text)
    return sorted(values)


def _resolve_case_target_quantities(
    *,
    lifecycle_case: Mapping[str, Any],
    allocations: list[dict[str, Any]],
    position_lot_fields_by_id: dict[str, dict[str, Any]],
    void_event_ids: tuple[str, ...] | list[str],
) -> tuple[dict[str, int], bool]:
    try:
        target_manifest = {
            str(key): int(value)
            for key, value in dict(
                lifecycle_case.get("target_contracts_by_lot") or {}
            ).items()
        }
        resolution = resolve_allocations(
            target_manifest,
            allocations,
            void_event_ids=void_event_ids,
        )
        quantity_drift = any(
            lot_id not in position_lot_fields_by_id
            or int(
                position_lot_fields_by_id[lot_id].get("contracts_open")
                or 0
            )
            != expected_remaining
            for lot_id, expected_remaining in (
                resolution.remaining_contracts_by_lot.items()
            )
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise LifecycleCaseDataError(
            "lifecycle_case_quantity_invalid"
        ) from exc
    return target_manifest, quantity_drift


def _derive_case_effective_timing(
    *,
    lifecycle_case: Mapping[str, Any],
    case_resolution: Mapping[str, Any],
    timing_policy: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str | None]:
    anchor_facts = [
        dict(item)
        for item in case_resolution.get("anchor_facts") or []
        if isinstance(item, Mapping)
    ]
    if timing_policy is None or not anchor_facts:
        return anchor_facts, None, None
    try:
        effective_timing = derive_effective_lifecycle_timing(
            policy=timing_policy,
            expiration_ymd=str(lifecycle_case.get("expiration_ymd") or "") or None,
            option_close_evidence=[
                {
                    "evidence_type": "option_zero_price_close",
                    "received_at_ms": item.get("received_at_ms"),
                }
                for item in anchor_facts
            ],
        )
    except (TypeError, ValueError, OverflowError) as exc:
        return anchor_facts, None, str(exc)
    return anchor_facts, effective_timing, None


def _collect_case_conflict_reasons(
    *,
    case_resolution: Mapping[str, Any],
    persisted_status: str,
    summary: Mapping[str, Any],
    timing_error: str | None,
) -> tuple[str, ...]:
    conflict_reasons = set(
        _non_empty_reason_codes(case_resolution.get("reason_codes"))
    )
    if persisted_status == "conflict":
        conflict_reasons.update(
            _non_empty_reason_codes(summary.get("lifecycle_reason_codes"))
        )
    if timing_error and case_resolution.get("status") in {"direct", "bridged"}:
        conflict_reasons.add("lifecycle_effective_timing_invalid")
    return tuple(sorted(conflict_reasons))


def _derive_case_read_model(
    *,
    lifecycle_case: Mapping[str, Any],
    case_resolution: Mapping[str, Any],
    target_manifest: dict[str, int],
    allocations: list[dict[str, Any]],
    trade_events: list[dict[str, Any]],
    void_event_ids: tuple[str, ...] | list[str],
    now_ms: int | None,
    conflict_reason_codes: tuple[str, ...],
    quantity_drift: bool,
    effective_timing: dict[str, Any] | None,
    timing_policy: dict[str, Any] | None,
    events_by_id: Mapping[str, dict[str, Any]] | None,
) -> tuple[dict[str, int], LifecycleReadModel]:
    try:
        pending_close = pending_close_quantities(
            allocations,
            trade_events,
            void_event_ids=void_event_ids,
            _events_by_id=events_by_id,
        )
        observation_start_raw = lifecycle_case.get("observation_start_ms")
        observation_start_ms_override = (
            int(observation_start_raw)
            if observation_start_raw is not None
            else None
        )
        deadline_source = effective_timing or timing_policy or {}
        deadline_raw = deadline_source.get("settlement_deadline_ms")
        pending_until_ms_override = (
            int(deadline_raw) if deadline_raw is not None else None
        )
        read_model = derive_lifecycle_read_model(
            expiration_ymd=str(lifecycle_case.get("expiration_ymd") or ""),
            market=str(
                lifecycle_case.get("market")
                or symbol_market(lifecycle_case.get("symbol"))
                or ""
            ),
            target_contracts_by_lot=target_manifest,
            allocations=allocations,
            pending_close_contracts_by_lot=pending_close,
            void_event_ids=void_event_ids,
            accepted_option_close_contracts_by_lot=dict(
                case_resolution.get("effective_reservations_by_lot") or {}
            ),
            now_ms=now_ms,
            conflict_reason_codes=conflict_reason_codes,
            quantity_drift=quantity_drift,
            observation_start_ms_override=observation_start_ms_override,
            pending_until_ms_override=pending_until_ms_override,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise LifecycleCaseDataError(
            "lifecycle_case_read_model_invalid"
        ) from exc
    return pending_close, read_model


def _determine_case_evidence_status(
    *,
    read_model: LifecycleReadModel,
    case_resolution: Mapping[str, Any],
    pending_close: Mapping[str, int],
    has_effective_allocations: bool,
) -> str:
    anchor_status = str(case_resolution.get("status") or "missing")
    if read_model.lifecycle_state == "conflict":
        return "conflict"
    if anchor_status in {"direct", "bridged"} and any(
        read_model.reserved_contracts_by_lot.values()
    ):
        return "closure_observed_cause_pending"
    if pending_close:
        return "closure_observed_cause_pending"
    if anchor_status == "missing" and not has_effective_allocations:
        return "missing"
    if any(read_model.remaining_contracts_by_lot.values()):
        return "partial"
    return "complete"


def _apply_persisted_reason_overrides(
    *,
    read_model: LifecycleReadModel,
    persisted_status: str,
    summary: Mapping[str, Any],
) -> tuple[str, list[str], str | None, bool]:
    persisted_reason_state = str(
        summary.get("reason_state") or ""
    ).strip().lower()
    if (
        persisted_status in _PERSISTED_OVERRIDE_STATES
        and persisted_reason_state in _PERSISTED_OVERRIDE_STATES
    ):
        effective_reason_state = persisted_reason_state
    else:
        effective_reason_state = read_model.reason_state

    reason_codes = sorted(
        {
            *read_model.lifecycle_reason_codes,
            *_non_empty_reason_codes(summary.get("lifecycle_reason_codes")),
        }
    )
    persisted_close_reason = (
        str(summary.get("close_reason") or "").strip()
        if effective_reason_state in _PERSISTED_OVERRIDE_STATES
        else ""
    )
    close_reason = persisted_close_reason or read_model.close_reason
    actionable = (
        read_model.actionable
        and effective_reason_state not in _NON_ACTIONABLE_REASON_STATES
    )
    return effective_reason_state, reason_codes, close_reason, actionable


def _case_timing_output_fields(
    *,
    effective_timing: dict[str, Any] | None,
    timing_policy: dict[str, Any] | None,
    timing_error: str | None,
) -> dict[str, Any]:
    if effective_timing is not None:
        return {
            "pairing_until_ms": int(effective_timing["pairing_until_ms"]),
            "review_after_ms": int(effective_timing["review_after_ms"]),
            "first_option_close_received_at_ms": int(
                effective_timing["first_option_close_received_at_ms"]
            ),
            "last_option_close_received_at_ms": int(
                effective_timing["last_option_close_received_at_ms"]
            ),
            "timing_policy_hash": str(effective_timing["timing_policy_hash"]),
            "timing_error": timing_error,
        }
    return {
        "pairing_until_ms": None,
        "review_after_ms": None,
        "first_option_close_received_at_ms": None,
        "last_option_close_received_at_ms": None,
        "timing_policy_hash": (
            canonical_hash(timing_policy)
            if timing_policy is not None
            else None
        ),
        "timing_error": timing_error,
    }


def _collect_case_reference_ids(
    *,
    allocations: list[dict[str, Any]],
    anchor_facts: list[dict[str, Any]],
    void_event_ids: tuple[str, ...] | list[str],
    has_reserved_contracts: bool,
) -> tuple[bool, dict[str, list[str]]]:
    void_event_id_set = set(void_event_ids)
    effective_allocations = [
        item
        for item in allocations
        if not bool(item.get("voided"))
        and str(item.get("canonical_terminal_event_id") or "").strip()
        not in void_event_id_set
    ]
    voided_terminal_event_ids = sorted(
        {
            event_id
            for item in allocations
            if (
                event_id := str(
                    item.get("canonical_terminal_event_id") or ""
                ).strip()
            )
            in void_event_id_set
        }
    )
    reservation_evidence_ids = (
        _sorted_non_empty_field(anchor_facts, "source_owner_evidence_id")
        if has_reserved_contracts
        else []
    )
    return bool(effective_allocations), {
        "terminal_event_ids": _sorted_non_empty_field(
            effective_allocations,
            "canonical_terminal_event_id",
        ),
        "allocation_ids": _sorted_non_empty_field(
            effective_allocations,
            "allocation_id",
        ),
        "voided_terminal_event_ids": voided_terminal_event_ids,
        "reservation_evidence_ids": reservation_evidence_ids,
    }


def build_lifecycle_case_read_model_from_resolved_facts(
    *,
    lifecycle_case: dict[str, Any],
    case_resolution: dict[str, Any],
    generation_token: dict[str, Any],
    allocations: list[dict[str, Any]],
    trade_events: list[dict[str, Any]],
    timing_policy: dict[str, Any] | None,
    position_lot_fields_by_id: dict[str, dict[str, Any]],
    void_event_ids: tuple[str, ...] | list[str],
    now_ms: int | None,
    _events_by_id: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    case_id = str(lifecycle_case.get("case_id") or "").strip()
    if not case_id or str(case_resolution.get("case_id") or "") != case_id:
        raise LifecycleCaseDataError("lifecycle_case_resolution_mismatch")
    target_manifest, quantity_drift = _resolve_case_target_quantities(
        lifecycle_case=lifecycle_case,
        allocations=allocations,
        position_lot_fields_by_id=position_lot_fields_by_id,
        void_event_ids=void_event_ids,
    )
    anchor_facts, effective_timing, timing_error = _derive_case_effective_timing(
        lifecycle_case=lifecycle_case,
        case_resolution=case_resolution,
        timing_policy=timing_policy,
    )
    persisted_status = str(lifecycle_case.get("status") or "").strip().lower()
    raw_summary = lifecycle_case.get("derived_summary")
    summary = dict(raw_summary) if isinstance(raw_summary, dict) else {}
    conflict_reasons = _collect_case_conflict_reasons(
        case_resolution=case_resolution,
        persisted_status=persisted_status,
        summary=summary,
        timing_error=timing_error,
    )
    pending_close, read_model = _derive_case_read_model(
        lifecycle_case=lifecycle_case,
        case_resolution=case_resolution,
        target_manifest=target_manifest,
        allocations=allocations,
        trade_events=trade_events,
        void_event_ids=void_event_ids,
        now_ms=now_ms,
        conflict_reason_codes=conflict_reasons,
        quantity_drift=quantity_drift,
        effective_timing=effective_timing,
        timing_policy=timing_policy,
        events_by_id=_events_by_id,
    )
    has_effective_allocations, reference_ids = _collect_case_reference_ids(
        allocations=allocations,
        anchor_facts=anchor_facts,
        void_event_ids=void_event_ids,
        has_reserved_contracts=any(
            read_model.reserved_contracts_by_lot.values()
        ),
    )
    evidence_status = _determine_case_evidence_status(
        read_model=read_model,
        case_resolution=case_resolution,
        pending_close=pending_close,
        has_effective_allocations=has_effective_allocations,
    )
    (
        effective_reason_state,
        effective_reason_codes,
        effective_close_reason,
        actionable,
    ) = _apply_persisted_reason_overrides(
        read_model=read_model,
        persisted_status=persisted_status,
        summary=summary,
    )
    timing_fields = _case_timing_output_fields(
        effective_timing=effective_timing,
        timing_policy=timing_policy,
        timing_error=timing_error,
    )
    return {
        "schema_version": "option_lifecycle_read_model.v3",
        "lifecycle_state": read_model.lifecycle_state,
        "lifecycle_case_id": case_id,
        "lifecycle_evidence_status": evidence_status,
        "lifecycle_reason_codes": effective_reason_codes,
        "observation_start_ms": read_model.observation_start_ms,
        "pending_until_ms": read_model.pending_until_ms,
        **timing_fields,
        "terminal_event_ids": reference_ids["terminal_event_ids"],
        "target_contracts_by_lot": target_manifest,
        "resolved_contracts_by_lot": read_model.resolved_contracts_by_lot,
        "remaining_contracts_by_lot": read_model.remaining_contracts_by_lot,
        "resolved_contracts_by_terminal_type": (
            read_model.resolved_contracts_by_terminal_type
        ),
        "reserved_contracts_by_lot": read_model.reserved_contracts_by_lot,
        "pending_close_contracts_by_lot": pending_close,
        "closure_fact": read_model.closure_fact,
        "reason_state": effective_reason_state,
        "close_reason": effective_close_reason,
        "allocation_ids": reference_ids["allocation_ids"],
        "voided_terminal_event_ids": reference_ids["voided_terminal_event_ids"],
        "reservation_evidence_ids": reference_ids["reservation_evidence_ids"],
        "orphan_evidence_ids": [],
        "lifecycle_generation_token": str(
            generation_token.get("generation_token") or ""
        ),
        "actionable": actionable,
    }


def _isolated_case_error_model(
    *,
    lifecycle_case: dict[str, Any],
    case_id: str,
    generation_token: dict[str, Any],
    error: LifecycleCaseDataError,
) -> dict[str, Any]:
    return {
        "schema_version": "option_lifecycle_read_model.v3",
        "lifecycle_state": "conflict",
        "lifecycle_case_id": case_id,
        "lifecycle_evidence_status": "conflict",
        "lifecycle_reason_codes": [str(error)],
        "target_contracts_by_lot": dict(
            lifecycle_case.get("target_contracts_by_lot") or {}
        ),
        "resolved_contracts_by_lot": {},
        "remaining_contracts_by_lot": {},
        "resolved_contracts_by_terminal_type": {},
        "reserved_contracts_by_lot": {},
        "closure_fact": "unknown",
        "reason_state": "conflict",
        "close_reason": None,
        "allocation_ids": [],
        "terminal_event_ids": [],
        "voided_terminal_event_ids": [],
        "reservation_evidence_ids": [],
        "orphan_evidence_ids": [],
        "pairing_until_ms": None,
        "pending_until_ms": None,
        "timing_error": str(error),
        "lifecycle_generation_token": str(
            generation_token.get("generation_token") or ""
        ),
        "actionable": False,
    }
