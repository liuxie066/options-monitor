from __future__ import annotations

import json

from dataclasses import replace

from datetime import date, datetime, timezone

from decimal import Decimal, InvalidOperation

from typing import Any, Mapping, Sequence

from domain.domain.combo_identity import (
    build_combo_identity_intent,
    identity_from_intent,
    validate_combo_identity,
)

from domain.domain.fee_calc import estimate_futu_executed_option_fee

from domain.domain.ledger import ContractKey, TradeEvent

from domain.domain.ledger.position_fields import (
    apply_strategy_metadata_patch,
    effective_contracts_open,
    effective_expiration_ymd,
    effective_multiplier,
    effective_strike,
    strategy_metadata_fields_from_payload,
    strip_retired_strategy_metadata,
)
from domain.domain.wheel.projection import (
    lot_strategy_metadata_from_trade_events,
    merge_lot_strategy_metadata,
)

from domain.domain.lifecycle_allocation import (
    allocation_id_for,
    resolve_allocations,
    terminal_event_id_for,
)

from domain.domain.option_position_identity import normalize_broker, normalize_currency

from domain.domain.strategy_vocab import STRATEGY_COMBO_YIELD, canonical_strategy_id

from domain.domain.option_lifecycle import (
    build_lifecycle_case,
    expiration_observation_start_ms,
)

from domain.domain.performance.models import canonical_decimal_text, quantize_money, to_decimal

from domain.domain.symbol_identity import canonical_symbol, symbol_market

from domain.domain.trade_contract_identity import (
    canonical_contract_symbol,
    normalize_asset_type,
    normalize_contract_expiration,
    normalize_position_effect,
    normalize_quantity_unit,
    normalize_trade_side,
)

from src.application.ledger.lot_resolver import LotCloseResolutionError, LotCloseSelector, resolve_fifo_close_targets

from src.application.ledger.combo_membership import (
    ComboMembershipResolution,
    resolve_combo_group_membership,
)

from src.application.ledger.current_decision_projection import (
    advance_lifecycle_case_decision_fact,
    build_initial_lifecycle_case_decision_fact,
    capture_current_decision_projection_fence,
    capture_trade_event_decision_projection_fence,
    defer_current_decision_projection,
    finalize_current_decision_projection,
    read_current_assigned_stock_fact,
    read_lifecycle_case_decision_fact,
    update_assigned_stock_fact,
    validate_assigned_stock_fact,
    write_lifecycle_case_decision_fact,
)

from src.application.ledger.lifecycle_overlay import (
    advance_direct_lifecycle_anchor_resolution,
    lifecycle_case_generation_token,
    lifecycle_evidence_facts,
    resolve_lifecycle_account_rows,
)

from src.application.ledger.lifecycle_attempt_audit import (
    LifecycleAttemptAuditEnvelope,
)

from src.application.ledger.lifecycle_settlement_semantics import (
    LegacySettlementSemanticUnavailable,
    SETTLEMENT_SEMANTIC_SCHEMA,
    SettlementAdmissionStateIncoherent,
    SettlementSemanticUnavailable,
    settlement_evidence_id,
    settlement_semantic_from_evidence,
)

from src.application.ledger.notification_outbox import (
    build_notification_intent,
    canonical_payload_hash,
    canonical_state_fingerprint,
)

from src.application.ledger.source_consumption import (
    build_source_consumption_claim,
    canonical_source_economic_payload,
    canonical_source_payload_hash,
)

from src.application.ledger.event_codec import (
    encode_trade_event_for_storage,
    valid_void_target_event_id,
)

from src.application.ledger.external_event_key import broker_external_event_key

from src.application.ledger.position_projection_runtime import (
    projection_diagnostics_summary,
    projection_refresh_result_from_runtime,
    run_position_projection_in_transaction,
)

from src.application.ledger.projection_verify import compare_projection_lots

from src.application.ledger.publisher import (
    ensure_projection_publishable,
    project_stored_trade_events_to_position_lots,
)

from src.application.ledger.repository import with_sqlite_repo_transaction

from src.application.ledger.results import LedgerWriteResult, ProjectionRefreshResult

from src.application.cash_conversion import (
    attach_trade_event_cash_conversions,
    load_cash_fx_payload,
    utc_now_ms,
)

_APPEND_SAFE_EVENT_TYPES = frozenset(
    {
        "open",
        "close",
        "expire_close",
        "assignment",
        "exercise",
        "adjust",
        "verification",
    }
)

_ACTUAL_FEE_TOTAL_KEYS = (
    "fee_amount",
    "total_fee",
    "total_fees",
    "fee_total",
    "fees_total",
    "fees",
)

_ACTUAL_FEE_COMPONENT_KEYS = (
    "commission",
    "commission_fee",
    "platform_fee",
    "system_fee",
    "settlement_fee",
    "trading_fee",
    "transaction_fee",
    "stamp_duty",
    "transaction_levy",
    "trading_tariff",
    "orf",
    "occ_fee",
    "cat_fee",
    "sec_fee",
    "taf",
    "exercise_fee",
)

_ACTUAL_FEE_RAW_SOURCE_KEYS = (
    "raw",
    "raw_payload",
    "broker_payload",
    "deal",
)

_RETIRED_COMBO_GROUP_PREFIXES = ("combo_yield:", "combo:", "combo-yield:")
_RETIRED_COMBO_STRATEGY_LABELS = frozenset({"收益增强", "组合收益"})
_RETIRED_COMBO_LEG_ROLES = frozenset({
    "funding_put", "enhancement_put", "yield_enhancement_put", "participation_call",
    "enhancement_call", "long_call", "upside_call", "convexity_call", "long_put", "short_call",
})
_RETIRED_COMBO_SNAPSHOT_KEYS = ("strategy_snapshot", "open_strategy_snapshot", "strategy_resolution")
_RETIRED_COMBO_ATTRIBUTION_KEYS = (
    "leg_role", "strategy_group_id", "structure_mode", "expiry_structure", "pair_intent_id", "yield_enhancement_mode",
)
_COMBO_RELATION_SEMANTIC_FIELDS = ("strategy", "strategy_group_id", "leg_role", "yield_enhancement_mode", "pair_intent_id")


def canonical_retired_combo_strategy_group(value: Any) -> str | None:
    text = str(value or "").strip() if value is not None else ""
    if not text:
        return None
    if text in _RETIRED_COMBO_STRATEGY_LABELS:
        return STRATEGY_COMBO_YIELD
    canonical = canonical_strategy_id(text)
    if canonical == STRATEGY_COMBO_YIELD:
        return STRATEGY_COMBO_YIELD
    if canonical in {"csp_lc", "sp_lc"}:
        return "csp_lc"
    return "cc_lp" if canonical == "cc_lp" else None


def is_retired_combo_strategy(value: Any) -> bool:
    return canonical_retired_combo_strategy_group(value) is not None


def is_retired_combo_group_id(value: Any) -> bool:
    return str(value or "").strip().lower().startswith(_RETIRED_COMBO_GROUP_PREFIXES)


def is_retired_yield_enhancement_mode(value: Any) -> bool:
    return value is not None and bool(str(value).strip())


def _is_retired_combo_leg_role(value: Any, *, has_group_id: bool = False) -> bool:
    role = str(value or "").strip().lower()
    return bool(role) and (role in _RETIRED_COMBO_LEG_ROLES or (has_group_id and role == "sell_put"))


def _has_nonempty_group_id(*mappings: Mapping[str, Any] | None, extra_group_ids: Sequence[Any] = ()) -> bool:
    return any(str(g or "").strip() for g in extra_group_ids) or any(
        isinstance(m, Mapping) and str(m.get("strategy_group_id") or "").strip() for m in mappings
    )


def _has_retired_combo_attribution(mapping: Mapping[str, Any], *, has_group_id: bool = False) -> bool:
    eff_group = has_group_id or bool(str(mapping.get("strategy_group_id") or "").strip())
    return (
        is_retired_combo_strategy(mapping.get("strategy"))
        or is_retired_combo_group_id(mapping.get("strategy_group_id"))
        or _is_retired_combo_leg_role(mapping.get("leg_role"), has_group_id=eff_group)
        or is_retired_yield_enhancement_mode(mapping.get("yield_enhancement_mode"))
    )


def payload_has_retired_combo_attribution(payload: Mapping[str, Any] | None) -> bool:
    if not isinstance(payload, Mapping):
        return False
    snapshots = [payload[k] for k in _RETIRED_COMBO_SNAPSHOT_KEYS if isinstance(payload.get(k), Mapping)]
    has_group_id = _has_nonempty_group_id(payload, *snapshots)
    return _has_retired_combo_attribution(payload, has_group_id=has_group_id) or any(
        _has_retired_combo_attribution(s, has_group_id=has_group_id) for s in snapshots
    )


def adjust_payload_has_retired_combo_attribution(payload: Mapping[str, Any] | None) -> bool:
    """Return True if an adjust event payload attempts to write retired combo_yield attribution."""
    if not isinstance(payload, Mapping):
        return False
    if payload_has_retired_combo_attribution(payload):
        return True
    patch = payload.get("patch")
    if isinstance(patch, Mapping) and payload_has_retired_combo_attribution(patch):
        return True
    decision = payload.get("attribution_decision")
    if isinstance(decision, Mapping):
        if payload_has_retired_combo_attribution(decision) or is_retired_combo_strategy(decision.get("target_strategy")):
            return True
        members = decision.get("members")
        if isinstance(members, Sequence) and not isinstance(members, (str, bytes)):
            return any(
                isinstance(m, Mapping) and isinstance(m.get("after"), Mapping)
                and payload_has_retired_combo_attribution(m["after"])
                for m in members
            )
    return False


def strip_retired_combo_yield_attribution(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip retired combo_yield attribution from new broker open payloads while preserving economics."""
    out = strip_retired_strategy_metadata(dict(payload or {}))
    snapshots = {k: dict(out[k]) for k in _RETIRED_COMBO_SNAPSHOT_KEYS if isinstance(out.get(k), Mapping)}
    for snap in snapshots.values():
        snap.pop("yield_enhancement_mode", None)
    has_group_id = _has_nonempty_group_id(out, *snapshots.values())
    top_retired = _has_retired_combo_attribution(out, has_group_id=has_group_id)
    snap_retired = {k: _has_retired_combo_attribution(s, has_group_id=has_group_id) for k, s in snapshots.items()}

    def _clean(target: dict[str, Any], retired_here: bool) -> None:
        if is_retired_combo_strategy(target.get("strategy")):
            target.pop("strategy", None)
        if retired_here or not str(target.get("strategy") or "").strip():
            for key in _RETIRED_COMBO_ATTRIBUTION_KEYS:
                target.pop(key, None)
        else:
            if is_retired_combo_group_id(target.get("strategy_group_id")):
                target.pop("strategy_group_id", None)
            if _is_retired_combo_leg_role(target.get("leg_role"), has_group_id=has_group_id):
                target.pop("leg_role", None)
            target.pop("yield_enhancement_mode", None)

    if top_retired or any(snap_retired.values()):
        _clean(out, top_retired)
        for snap_key, snap in snapshots.items():
            _clean(snap, snap_retired[snap_key])
            if snap:
                out[snap_key] = snap
            else:
                out.pop(snap_key, None)
    else:
        for snap_key, snap in snapshots.items():
            if snap_key != "strategy_snapshot":
                if snap:
                    out[snap_key] = snap
                else:
                    out.pop(snap_key, None)
    return out


def reject_retired_combo_yield_manual_write(
    *,
    action: str,
    strategy: Any = None,
    strategy_group_id: Any = None,
    strategy_snapshot: Any = None,
    strategy_payload: Any = None,
    leg_role: Any = None,
    existing_strategy_group_id: Any = None,
) -> None:
    snap = strategy_snapshot if isinstance(strategy_snapshot, Mapping) else {}
    payload = strategy_payload if isinstance(strategy_payload, Mapping) else {}
    mappings: list[Mapping[str, Any]] = [
        snap, payload,
        *(c[k] for c in (snap, payload) for k in _RETIRED_COMBO_SNAPSHOT_KEYS if isinstance(c.get(k), Mapping)),
    ]
    has_group_id = _has_nonempty_group_id(*mappings, extra_group_ids=(strategy_group_id, existing_strategy_group_id))
    if (
        any(is_retired_combo_strategy(v) for v in (strategy, *(m.get("strategy") for m in mappings)))
        or any(is_retired_combo_group_id(v) for v in (strategy_group_id, *(m.get("strategy_group_id") for m in mappings)))
        or any(_is_retired_combo_leg_role(v, has_group_id=has_group_id) for v in (leg_role, *(m.get("leg_role") for m in mappings)))
        or (action != "manual open" and any(is_retired_yield_enhancement_mode(m.get("yield_enhancement_mode")) for m in mappings))
    ):
        raise ValueError(f"{action} with strategy=combo_yield has been retired")


def authoritative_lot_strategy_state(
    *,
    lot_id: str,
    event_rows: Sequence[Mapping[str, Any]] | None = None,
    current_fields: Mapping[str, Any] | None = None,
    lot_strategy_states: dict[str, dict[str, Any]] | None = None,
    event_strategy_states: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a lot's authoritative strategy metadata from event history + current fields."""
    key = str(lot_id or "").strip()
    if lot_strategy_states is not None and key in lot_strategy_states:
        return dict(lot_strategy_states[key])
    event_state = (
        dict(event_strategy_states.get(key, {})) if event_strategy_states is not None
        else dict(lot_strategy_metadata_from_trade_events(event_rows).get(key, {})) if event_rows else {}
    )
    field_state = strategy_metadata_fields_from_payload(dict(current_fields), include_legacy=True) if isinstance(current_fields, Mapping) else {}
    state = merge_lot_strategy_metadata(event_state, field_state) if event_state else field_state
    if "pair_intent_id" not in state and event_rows and key:
        for row in event_rows:
            if row.get("event_type") == "open" and str(row.get("lot_id") or "").strip() == key:
                raw = row.get("raw_payload")
                if isinstance(raw, Mapping) and str(raw.get("pair_intent_id") or "").strip():
                    state["pair_intent_id"] = str(raw["pair_intent_id"]).strip()
                    break
    if lot_strategy_states is not None and key:
        lot_strategy_states[key] = dict(state)
    return state


def _norm_combo_field(field: str, value: Any) -> str:
    text = str(value or "").strip()
    return text.lower() if text and field in {"strategy", "leg_role", "yield_enhancement_mode"} else text


def _effective_combo_relation_fields(state: Mapping[str, Any] | None) -> dict[str, str]:
    mapping = state if isinstance(state, Mapping) else {}
    norm = strategy_metadata_fields_from_payload(dict(mapping), include_legacy=True)
    pair_id = _norm_combo_field("pair_intent_id", mapping.get("pair_intent_id"))
    if not pair_id:
        pair_id = next(
            (v for k in _RETIRED_COMBO_SNAPSHOT_KEYS if isinstance(mapping.get(k), Mapping)
             for v in (_norm_combo_field("pair_intent_id", mapping[k].get("pair_intent_id")),) if v),
            "",
        )
    return {
        "strategy": _norm_combo_field("strategy", norm.get("strategy")),
        "strategy_group_id": _norm_combo_field("strategy_group_id", norm.get("strategy_group_id")),
        "leg_role": _norm_combo_field("leg_role", norm.get("leg_role")),
        "yield_enhancement_mode": _norm_combo_field("yield_enhancement_mode", norm.get("yield_enhancement_mode")),
        "pair_intent_id": pair_id,
    }


def retired_combo_attribution_transition_forbidden(
    before_state: Mapping[str, Any] | None,
    after_state: Mapping[str, Any] | None,
) -> bool:
    """Return True when a transition newly forms or rebinds retired combo attribution."""
    if not payload_has_retired_combo_attribution(before_state):
        return payload_has_retired_combo_attribution(after_state)
    before_fields = _effective_combo_relation_fields(before_state)
    after_fields = _effective_combo_relation_fields(after_state)
    if any(after_fields[f] and after_fields[f] != before_fields[f] for f in _COMBO_RELATION_SEMANTIC_FIELDS):
        return True
    after_map = after_state if isinstance(after_state, Mapping) else {}
    return any(
        (v := _norm_combo_field(f, after_map[k].get(f))) and v != before_fields[f]
        for k in _RETIRED_COMBO_SNAPSHOT_KEYS if isinstance(after_map.get(k), Mapping)
        for f in _COMBO_RELATION_SEMANTIC_FIELDS
    )


def reject_newly_formed_retired_combo_attribution(
    *,
    action: str,
    before_state: Mapping[str, Any] | None,
    patch: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Apply patch to pre-change strategy state and reject newly formed or rebound retired combo attribution."""
    before = dict(before_state or {})
    if not isinstance(patch, Mapping):
        return before
    after = apply_strategy_metadata_patch(before, dict(patch), include_legacy=True)
    if retired_combo_attribution_transition_forbidden(before, after):
        raise ValueError(f"{action} with strategy=combo_yield has been retired")
    return after


def safe_int_count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
