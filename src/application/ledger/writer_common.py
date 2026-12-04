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
    STRATEGY_METADATA_KEYS,
    lot_strategy_metadata_from_trade_events,
    merge_lot_strategy_metadata,
)

from domain.domain.lifecycle_allocation import (
    allocation_id_for,
    resolve_allocations,
    terminal_event_id_for,
)

from domain.domain.option_position_identity import normalize_broker, normalize_currency, normalize_option_type

from domain.domain.strategy_vocab import STRATEGY_COMBO_YIELD, canonical_strategy_id

from domain.domain.option_lifecycle import (
    build_lifecycle_case,
    expiration_observation_start_ms,
)
from .external_event_key import stored_order_identities_by_namespace

from domain.domain.performance.models import canonical_decimal_text, quantize_money, to_decimal

from domain.domain.symbol_identity import canonical_symbol, resolve_symbol_identity, symbol_market

from domain.domain.trade_contract_identity import (
    canonical_contract_symbol,
    normalize_asset_type,
    normalize_contract_expiration,
    normalize_position_effect,
    normalize_quantity_unit,
    normalize_trade_side,
)
from domain.domain.trade_execution import ledger_execution_event_set_is_complete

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
_RETIRED_COMBO_STRATEGY_IDS = frozenset({STRATEGY_COMBO_YIELD, "sp_lc", "cc_lp", "csp_lc"})
_RETIRED_COMBO_STRATEGY_LABELS = frozenset({"收益增强", "组合收益"})
_RETIRED_COMBO_LEG_ROLES = frozenset(
    {
        "funding_put",
        "enhancement_put",
        "yield_enhancement_put",
        "participation_call",
        "enhancement_call",
        "long_call",
        "upside_call",
        "convexity_call",
        "long_put",
        "short_call",
    }
)
_RETIRED_COMBO_SNAPSHOT_KEYS = (
    "strategy_snapshot",
    "open_strategy_snapshot",
    "strategy_resolution",
)
_RETIRED_COMBO_ATTRIBUTION_KEYS = (
    "leg_role",
    "strategy_group_id",
    "structure_mode",
    "expiry_structure",
    "pair_intent_id",
    "yield_enhancement_mode",
)


def canonical_retired_combo_strategy_group(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in _RETIRED_COMBO_STRATEGY_LABELS:
        return STRATEGY_COMBO_YIELD
    canonical = canonical_strategy_id(text)
    if canonical == STRATEGY_COMBO_YIELD:
        return STRATEGY_COMBO_YIELD
    if canonical in {"csp_lc", "sp_lc"}:
        return "csp_lc"
    if canonical == "cc_lp":
        return "cc_lp"
    return None


def is_retired_combo_strategy(value: Any) -> bool:
    return canonical_retired_combo_strategy_group(value) is not None


def is_retired_combo_group_id(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text.startswith(_RETIRED_COMBO_GROUP_PREFIXES)


def is_retired_yield_enhancement_mode(value: Any) -> bool:
    if value is None:
        return False
    return bool(str(value).strip())


def _is_retired_combo_leg_role(value: Any, *, has_group_id: bool = False) -> bool:
    role = str(value or "").strip().lower()
    if not role:
        return False
    if role in _RETIRED_COMBO_LEG_ROLES:
        return True
    return has_group_id and role == "sell_put"


def _has_nonempty_group_id(*mappings: Mapping[str, Any] | None, extra_group_ids: Sequence[Any] = ()) -> bool:
    for group_id in extra_group_ids:
        if str(group_id or "").strip():
            return True
    for mapping in mappings:
        if isinstance(mapping, Mapping) and str(mapping.get("strategy_group_id") or "").strip():
            return True
    return False


def _has_retired_combo_attribution(
    mapping: Mapping[str, Any],
    *,
    has_group_id: bool = False,
    check_group_id: bool = True,
) -> bool:
    effective_has_group_id = has_group_id or bool(str(mapping.get("strategy_group_id") or "").strip())
    return (
        is_retired_combo_strategy(mapping.get("strategy"))
        or (check_group_id and is_retired_combo_group_id(mapping.get("strategy_group_id")))
        or _is_retired_combo_leg_role(mapping.get("leg_role"), has_group_id=effective_has_group_id)
        or is_retired_yield_enhancement_mode(mapping.get("yield_enhancement_mode"))
    )


def _iter_retired_combo_snapshots(
    mapping: Mapping[str, Any] | None,
) -> list[tuple[str, Mapping[str, Any], int]]:
    """Collect nested strategy snapshot containers with their key and depth."""
    if not isinstance(mapping, Mapping):
        return []
    out: list[tuple[str, Mapping[str, Any], int]] = []
    seen_ids: set[int] = {id(mapping)}
    queue: list[tuple[Mapping[str, Any], int]] = [(mapping, 0)]
    while queue:
        current, depth = queue.pop(0)
        for key in _RETIRED_COMBO_SNAPSHOT_KEYS:
            child = current.get(key)
            if isinstance(child, Mapping) and id(child) not in seen_ids:
                seen_ids.add(id(child))
                next_depth = depth + 1
                out.append((key, child, next_depth))
                queue.append((child, next_depth))
    return out


def payload_has_retired_combo_attribution(
    payload: Mapping[str, Any] | None,
    *,
    check_group_id: bool = True,
) -> bool:
    if not isinstance(payload, Mapping):
        return False
    snapshots = _iter_retired_combo_snapshots(payload)
    has_group_id = _has_nonempty_group_id(payload, *(snap for _key, snap, _depth in snapshots))
    if _has_retired_combo_attribution(
        payload,
        has_group_id=has_group_id,
        check_group_id=check_group_id,
    ):
        return True
    has_top_group_key = "strategy_group_id" in payload
    top_group_text = str(payload.get("strategy_group_id") or "").strip() if has_top_group_key else ""
    for key, snapshot, depth in snapshots:
        allow_defer_snapshot_group = (
            not check_group_id
            and depth == 1
            and key == "strategy_snapshot"
        )
        if allow_defer_snapshot_group:
            snap_group_text = str(snapshot.get("strategy_group_id") or "").strip()
            if is_retired_combo_group_id(snap_group_text) and has_top_group_key and top_group_text != snap_group_text:
                return True
        if _has_retired_combo_attribution(
            snapshot,
            has_group_id=has_group_id,
            check_group_id=not allow_defer_snapshot_group,
        ):
            return True
    return False


def adjust_payload_has_retired_combo_attribution(
    payload: Mapping[str, Any] | None,
    *,
    allow_patch_retired_group_id: bool = False,
) -> bool:
    """Return True if an adjust event payload attempts to write retired combo_yield attribution."""
    if not isinstance(payload, Mapping):
        return False
    if payload_has_retired_combo_attribution(payload):
        return True
    patch = payload.get("patch")
    if isinstance(patch, Mapping) and payload_has_retired_combo_attribution(
        patch,
        check_group_id=not allow_patch_retired_group_id,
    ):
        return True
    decision = payload.get("attribution_decision")
    if isinstance(decision, Mapping):
        if payload_has_retired_combo_attribution(decision) or is_retired_combo_strategy(
            decision.get("target_strategy")
        ):
            return True
        members = decision.get("members")
        if isinstance(members, Sequence) and not isinstance(members, (str, bytes)):
            for member in members:
                if isinstance(member, Mapping):
                    after = member.get("after")
                    if isinstance(after, Mapping) and payload_has_retired_combo_attribution(after):
                        return True
    return False


def strip_retired_combo_yield_attribution(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip retired combo_yield attribution from new broker open payloads while preserving economics."""

    raw_input = dict(payload or {})
    out = strip_retired_strategy_metadata(raw_input)
    snapshots = {
        key: dict(out[key])
        for key in _RETIRED_COMBO_SNAPSHOT_KEYS
        if isinstance(out.get(key), Mapping)
    }
    for snapshot_dict in snapshots.values():
        snapshot_dict.pop("yield_enhancement_mode", None)
    has_group_id = _has_nonempty_group_id(out, *snapshots.values())
    top_retired = _has_retired_combo_attribution(out, has_group_id=has_group_id)
    snap_retired_by_key = {
        key: _has_retired_combo_attribution(snapshot_dict, has_group_id=has_group_id)
        for key, snapshot_dict in snapshots.items()
    }
    any_retired = top_retired or any(snap_retired_by_key.values())
    if any_retired:
        if is_retired_combo_strategy(out.get("strategy")):
            out.pop("strategy", None)
        top_has_active_strategy = bool(str(out.get("strategy") or "").strip())
        if top_retired or not top_has_active_strategy:
            for key in _RETIRED_COMBO_ATTRIBUTION_KEYS:
                out.pop(key, None)
        else:
            if is_retired_combo_group_id(out.get("strategy_group_id")):
                out.pop("strategy_group_id", None)
            if _is_retired_combo_leg_role(out.get("leg_role"), has_group_id=has_group_id):
                out.pop("leg_role", None)
            out.pop("yield_enhancement_mode", None)
        for snap_key, snapshot_dict in snapshots.items():
            if is_retired_combo_strategy(snapshot_dict.get("strategy")):
                snapshot_dict.pop("strategy", None)
            snap_has_active_strategy = bool(str(snapshot_dict.get("strategy") or "").strip())
            if snap_retired_by_key[snap_key] or not snap_has_active_strategy:
                for key in _RETIRED_COMBO_ATTRIBUTION_KEYS:
                    snapshot_dict.pop(key, None)
            else:
                if is_retired_combo_group_id(snapshot_dict.get("strategy_group_id")):
                    snapshot_dict.pop("strategy_group_id", None)
                if _is_retired_combo_leg_role(snapshot_dict.get("leg_role"), has_group_id=has_group_id):
                    snapshot_dict.pop("leg_role", None)
                snapshot_dict.pop("yield_enhancement_mode", None)
            if snapshot_dict:
                out[snap_key] = snapshot_dict
            else:
                out.pop(snap_key, None)
    else:
        for snap_key, snapshot_dict in snapshots.items():
            if snap_key != "strategy_snapshot":
                if snapshot_dict:
                    out[snap_key] = snapshot_dict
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
    defer_group_id_prefix_check: bool = False,
) -> None:
    snap = strategy_snapshot if isinstance(strategy_snapshot, Mapping) else {}
    payload = strategy_payload if isinstance(strategy_payload, Mapping) else {}
    nested_snaps = [
        child
        for container in (snap, payload)
        for _key, child, _depth in _iter_retired_combo_snapshots(container)
    ]
    mappings: list[Mapping[str, Any]] = [snap, payload, *nested_snaps]
    has_group_id = _has_nonempty_group_id(
        *mappings,
        extra_group_ids=(strategy_group_id, existing_strategy_group_id),
    )
    existing_group_text = str(existing_strategy_group_id or "").strip()
    top_group_text = None if strategy_group_id is None else str(strategy_group_id).strip()
    for candidate_strategy in (strategy, *(m.get("strategy") for m in mappings)):
        if is_retired_combo_strategy(candidate_strategy):
            raise ValueError(f"{action} with strategy=combo_yield has been retired")
    if not defer_group_id_prefix_check:
        for candidate_group_id in (strategy_group_id, *(m.get("strategy_group_id") for m in mappings)):
            candidate_text = str(candidate_group_id or "").strip()
            if is_retired_combo_group_id(candidate_text) and (
                not existing_group_text
                or candidate_text != existing_group_text
                or (top_group_text is not None and top_group_text != candidate_text)
            ):
                raise ValueError(f"{action} with strategy=combo_yield has been retired")
    for candidate_leg_role in (leg_role, *(m.get("leg_role") for m in mappings)):
        if _is_retired_combo_leg_role(candidate_leg_role, has_group_id=has_group_id):
            raise ValueError(f"{action} with strategy=combo_yield has been retired")
    if action != "manual open":
        for candidate_mode in (m.get("yield_enhancement_mode") for m in mappings):
            if is_retired_yield_enhancement_mode(candidate_mode):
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
    event_state: dict[str, Any] = {}
    if event_strategy_states is not None:
        event_state = dict(event_strategy_states.get(key, {}))
    elif event_rows:
        event_state = dict(lot_strategy_metadata_from_trade_events(event_rows).get(key, {}))
    field_state = (
        strategy_metadata_fields_from_payload(dict(current_fields), include_legacy=True)
        if isinstance(current_fields, Mapping)
        else {}
    )
    state = (
        merge_lot_strategy_metadata(event_state, field_state)
        if event_state
        else field_state
    )
    if lot_strategy_states is not None and key:
        lot_strategy_states[key] = dict(state)
    return state


_FUTU_PHYSICAL_ACCOUNT_KEYS = (
    "futu_account_id",
    "trd_acc_id",
    "acc_id",
    "account_id",
    "trade_acc_id",
    "accID",
)

_OPEND_ORDER_EVIDENCE_SCHEMA = "opend_order_evidence.v1"
_VALID_OPEND_EVIDENCE_CLASSIFICATIONS = frozenset(
    {"single_order", "contract_lineage", "multi_order_aggregate", "opend_price_override"}
)

_COMBO_RELATION_SEMANTIC_FIELDS = (
    "strategy",
    "strategy_group_id",
    "leg_role",
    "yield_enhancement_mode",
    "pair_intent_id",
)


def _physical_account_from_futu_event_id(event_id: Any) -> str:
    text = str(event_id or "").strip()
    if not text:
        return ""
    parts = text.split(":")
    if len(parts) >= 4 and parts[0] == "futu" and parts[2].isdigit():
        return parts[2]
    return ""


def has_malformed_top_level_broker_account_ref(raw_map: Mapping[str, Any] | None) -> bool:
    if not isinstance(raw_map, Mapping) or "broker_account_ref" not in raw_map:
        return False
    top_ref = raw_map.get("broker_account_ref")
    return top_ref not in (None, {}) and not isinstance(top_ref, Mapping)


def broker_account_ref_maps_from_raw(
    raw_map: Mapping[str, Any] | None,
    *,
    ref_map: Mapping[str, Any] | None = None,
) -> list[Mapping[str, Any]]:
    """Collect all explicit broker_account_ref mappings (passed, nested execution_input, and top-level raw)."""
    refs: list[Mapping[str, Any]] = []
    seen_ids: set[int] = set()

    def _add(candidate: Any) -> None:
        if isinstance(candidate, Mapping) and id(candidate) not in seen_ids:
            seen_ids.add(id(candidate))
            refs.append(candidate)

    _add(ref_map)
    if isinstance(raw_map, Mapping):
        execution = raw_map.get("execution_input")
        if isinstance(execution, Mapping):
            _add(execution.get("broker_account_ref"))
        _add(raw_map.get("broker_account_ref"))
    return refs


def is_invalid_physical_account_value(value: Any) -> bool:
    """Return True for explicit non-empty account reference values that are not str or non-bool int."""
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return True
    return not isinstance(value, (str, int))


def raw_has_invalid_account_reference_value(
    raw_map: Mapping[str, Any] | None,
    *,
    broker: Any = None,
    ref_map: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when any explicit physical/account reference field carries an invalid scalar type."""
    raw = raw_map if isinstance(raw_map, Mapping) else {}
    ref_maps = broker_account_ref_maps_from_raw(raw, ref_map=ref_map)
    normalized_broker = normalize_broker(broker)
    values: list[Any] = [
        *(ref.get("external_account_id") for ref in ref_maps),
        *(ref.get("account_label") for ref in ref_maps),
        *(ref.get("broker_account_id") for ref in ref_maps),
        *(ref.get("broker_id") for ref in ref_maps),
        *(ref.get("environment") for ref in ref_maps),
        raw.get("external_account_id"),
        raw.get("account"),
        raw.get("internal_account"),
        raw.get("account_label"),
        raw.get("broker_account_id"),
        raw.get("broker_id"),
        raw.get("broker"),
        raw.get("environment"),
        raw.get("trd_env"),
    ]
    if normalized_broker == "富途" or not normalized_broker:
        values.extend(raw.get(key) for key in _FUTU_PHYSICAL_ACCOUNT_KEYS)
    else:
        values.append(raw.get("futu_account_id"))
    return any(is_invalid_physical_account_value(val) for val in values)


def futu_physical_account_ids_from_raw(
    raw_map: Mapping[str, Any] | None,
    *,
    ref_map: Mapping[str, Any] | None = None,
    event_id: Any = "",
    internal_accounts: Sequence[Any] = (),
    include_event_id: bool = False,
) -> set[str]:
    """Collect all explicit physical broker account identifiers present on a Futu event."""
    raw = raw_map if isinstance(raw_map, Mapping) else {}
    ref_maps = broker_account_ref_maps_from_raw(raw, ref_map=ref_map)
    normalized_internals = {
        str(val or "").strip().lower()
        for val in internal_accounts
        if not is_invalid_physical_account_value(val) and str(val or "").strip()
    }
    ids: set[str] = set()
    for val in (
        *(ref.get("external_account_id") for ref in ref_maps),
        raw.get("external_account_id"),
        *(raw.get(key) for key in _FUTU_PHYSICAL_ACCOUNT_KEYS),
    ):
        if val is None or val == "":
            continue
        if is_invalid_physical_account_value(val):
            raise ValueError("trade_execution_identity_conflict")
        text = str(val).strip()
        if text:
            ids.add(text)
    raw_account_val = raw.get("account")
    if is_invalid_physical_account_value(raw_account_val):
        raise ValueError("trade_execution_identity_conflict")
    raw_account = str(raw_account_val).strip() if raw_account_val is not None else ""
    if raw_account and raw_account.isdigit() and raw_account.lower() not in normalized_internals:
        ids.add(raw_account)
    if include_event_id:
        event_physical = _physical_account_from_futu_event_id(event_id)
        if event_physical:
            ids.add(event_physical)
    return ids


def opend_trade_time_evidence_requires_event_physical_account(
    *,
    event_source: Any,
    raw_payload: Mapping[str, Any] | None,
) -> bool:
    """Return True when a Futu event must declare its own physical account ID for OpenD time evidence."""
    raw = raw_payload if isinstance(raw_payload, Mapping) else {}
    source = str(event_source or "").strip().lower()
    source_type = str(raw.get("source_type") or "").strip().lower()
    return bool(
        source == "opend_push"
        or source_type == "broker_trade_event"
        or isinstance(raw.get("execution_input"), Mapping)
        or raw.get("schema_version") == "trade_execution.v1"
        or isinstance(raw.get("broker_account_ref"), Mapping)
    )


_OPEND_DEAL_NAMESPACE_KEYS = (
    "external_id_namespace",
    "execution_id_namespace",
    "deal_id_namespace",
    "external_execution_namespace",
)
_OPEND_ORDER_NAMESPACE_KEYS = ("external_order_namespace", "order_id_namespace")


def _collect_declared_namespaces(
    mapping: Mapping[str, Any],
    keys: Sequence[str],
    *,
    error_msg: str,
) -> set[str]:
    declared: set[str] = set()
    for key in keys:
        val = mapping.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, bool) or not isinstance(val, str):
            raise ValueError(error_msg)
        text = val.strip()
        if text:
            declared.add(text)
    return declared


def validate_opend_trade_time_evidence_details(
    *,
    event_id: Any,
    raw_payload: Mapping[str, Any] | None,
    expected_contracts: Decimal | None,
    internal_account: str = "",
    require_event_physical_account: bool = False,
) -> tuple[int, list[str], list[dict[str, str]], int]:
    """Validate stored opend_order_evidence.v1 and bind every order to the event's physical account."""
    raw = raw_payload if isinstance(raw_payload, Mapping) else {}
    evidence = raw.get("opend_order_evidence")
    if not isinstance(evidence, Mapping):
        raise ValueError("trade time correction requires stored OpenD order evidence")
    if str(evidence.get("provider") or "").strip().lower() != "opend":
        raise ValueError("trade time correction evidence provider must be OpenD")
    if str(evidence.get("schema_version") or "").strip() != _OPEND_ORDER_EVIDENCE_SCHEMA:
        raise ValueError("trade time correction requires opend_order_evidence.v1")
    orders = evidence.get("orders")
    if not isinstance(orders, list) or not orders:
        raise ValueError("trade time correction requires at least one OpenD order")
    classification = str(evidence.get("classification") or "").strip()
    if classification in {"single_order", "contract_lineage"} and len(orders) != 1:
        raise ValueError("single-order OpenD evidence must contain exactly one order")
    if classification == "multi_order_aggregate" and len(orders) < 2:
        raise ValueError("multi_order_aggregate OpenD evidence must contain multiple orders")
    if classification not in _VALID_OPEND_EVIDENCE_CLASSIFICATIONS:
        raise ValueError("trade time correction OpenD evidence classification is unsupported")

    if raw_has_invalid_account_reference_value(raw, broker="富途"):
        raise ValueError("trade time correction event physical account is conflicting")
    event_physical_ids = futu_physical_account_ids_from_raw(
        raw,
        event_id=event_id,
        internal_accounts=(internal_account, raw.get("internal_account")),
        include_event_id=True,
    )
    if len(event_physical_ids) > 1:
        raise ValueError("trade time correction event physical account is conflicting")
    if require_event_physical_account and not event_physical_ids:
        raise ValueError("trade time correction requires event physical account identity")
    expected_physical_account = next(iter(event_physical_ids), "")

    execution = raw.get("execution_input")
    exec_map = execution if isinstance(execution, Mapping) else {}
    exec_order_namespaces = _collect_declared_namespaces(
        exec_map,
        _OPEND_ORDER_NAMESPACE_KEYS,
        error_msg="trade time correction event order identity is conflicting",
    )
    raw_order_namespaces = _collect_declared_namespaces(
        raw,
        _OPEND_ORDER_NAMESPACE_KEYS,
        error_msg="trade time correction event order identity is conflicting",
    )
    all_order_namespaces = exec_order_namespaces | raw_order_namespaces
    if len(all_order_namespaces) > 1:
        raise ValueError("trade time correction event order identity is conflicting")
    exec_order_ns = next(iter(all_order_namespaces), "")
    event_order_by_ns, event_order_conflict = stored_order_identities_by_namespace({"raw_payload": raw})
    if event_order_conflict:
        raise ValueError("trade time correction event order identity is conflicting")
    non_empty_event_order_ns = [(ns, ids) for ns, ids in event_order_by_ns.items() if ids]
    if len(non_empty_event_order_ns) > 1:
        raise ValueError("trade time correction event order identity is conflicting")
    if non_empty_event_order_ns:
        expected_order_ns, expected_order_id_set = non_empty_event_order_ns[0]
        if len(expected_order_id_set) != 1:
            raise ValueError("trade time correction event order identity is conflicting")
        expected_order_id = next(iter(expected_order_id_set))
    else:
        expected_order_ns = exec_order_ns
        expected_order_id = ""
    expected_order_identity = (expected_order_ns, expected_order_id) if expected_order_id else None

    exec_deal_namespaces = _collect_declared_namespaces(
        exec_map,
        _OPEND_DEAL_NAMESPACE_KEYS,
        error_msg="trade time correction event execution identity is conflicting",
    )
    raw_deal_namespaces = _collect_declared_namespaces(
        raw,
        _OPEND_DEAL_NAMESPACE_KEYS,
        error_msg="trade time correction event execution identity is conflicting",
    )
    if len(exec_deal_namespaces) > 1 or len(raw_deal_namespaces) > 1:
        raise ValueError("trade time correction event execution identity is conflicting")
    exec_deal_id = str(exec_map.get("external_execution_id") or "").strip() if isinstance(execution, Mapping) else ""
    is_standard_single_execution = bool(exec_deal_id)
    if is_standard_single_execution:
        if len(exec_deal_namespaces) != 1:
            raise ValueError("trade time correction event execution identity is conflicting")
        expected_deal_ns = next(iter(exec_deal_namespaces))
        expected_deal_id = exec_deal_id
        raw_matches_exec_ns = not raw_deal_namespaces or raw_deal_namespaces == {expected_deal_ns}
        if raw_matches_exec_ns:
            same_ns_top_values = [raw.get("external_execution_id"), raw.get("source_deal_id")]
            if expected_deal_ns == "futu.deal":
                same_ns_top_values.extend((raw.get("deal_id"), raw.get("dealID"), raw.get("futu_deal_id")))
            for top_val in same_ns_top_values:
                top_text = str(top_val or "").strip()
                if top_text and top_text != expected_deal_id:
                    raise ValueError("trade time correction event execution identity is conflicting")
    else:
        all_deal_namespaces = exec_deal_namespaces | raw_deal_namespaces
        if len(all_deal_namespaces) > 1:
            raise ValueError("trade time correction event execution identity is conflicting")
        declared_deal_ns = next(iter(all_deal_namespaces), "")
        if declared_deal_ns in {"", "futu.deal"}:
            event_deal_ids = {
                text
                for val in (
                    raw.get("source_deal_id"),
                    raw.get("deal_id"),
                    raw.get("dealID"),
                    raw.get("futu_deal_id"),
                    raw.get("external_execution_id"),
                )
                for text in [str(val or "").strip()]
                if text
            }
            if len(event_deal_ids) > 1:
                raise ValueError("trade time correction event execution identity is conflicting")
            expected_deal_id = next(iter(event_deal_ids), "")
            expected_deal_ns = "futu.deal" if expected_deal_id else ""
        else:
            ext_deal_ids = {
                text
                for val in (raw.get("external_execution_id"), raw.get("source_deal_id"))
                for text in [str(val or "").strip()]
                if text
            }
            if len(ext_deal_ids) > 1:
                raise ValueError("trade time correction event execution identity is conflicting")
            expected_deal_id = next(iter(ext_deal_ids), "")
            expected_deal_ns = declared_deal_ns if expected_deal_id else ""

    order_ids: list[str] = []
    order_identities: list[tuple[str, str]] = []
    order_accounts: set[str] = set()
    trade_times: list[int] = []
    any_declared_deals = False
    order_deal_records: list[tuple[tuple[str, str], bool, bool, bool]] = []
    seen_deals_by_scope: dict[tuple[str, str, str], tuple[str, str]] = {}
    quantity = 0
    for order in orders:
        if not isinstance(order, Mapping):
            raise ValueError("trade time correction OpenD order must be an object")
        order_id = str(order.get("order_id") or "").strip()
        raw_order_futu_acc = order.get("futu_account_id")
        if is_invalid_physical_account_value(raw_order_futu_acc):
            raise ValueError("trade time correction OpenD order account identity is conflicting")
        futu_account_id = str(raw_order_futu_acc).strip() if raw_order_futu_acc is not None else ""
        raw_time = order.get("trade_time_ms")
        raw_quantity = order.get("quantity")
        if not order_id or not futu_account_id:
            raise ValueError("trade time correction OpenD order identity is incomplete")
        order_physical_ids: set[str] = set()
        for val in (
            futu_account_id,
            order.get("external_account_id"),
            *(order.get(key) for key in _FUTU_PHYSICAL_ACCOUNT_KEYS),
        ):
            if val is None or val == "":
                continue
            if is_invalid_physical_account_value(val):
                raise ValueError("trade time correction OpenD order account identity is conflicting")
            text = str(val).strip()
            if text:
                order_physical_ids.add(text)
        if len(order_physical_ids) != 1:
            raise ValueError("trade time correction OpenD order account identity is conflicting")
        order_physical = next(iter(order_physical_ids))
        if expected_physical_account and order_physical != expected_physical_account:
            raise ValueError("trade time correction OpenD order account does not match the event")
        order_accounts.add(order_physical)
        if type(raw_time) is not int or raw_time <= 0:
            raise ValueError("trade time correction OpenD order time is invalid")
        if type(raw_quantity) is not int or raw_quantity <= 0:
            raise ValueError("trade time correction OpenD order quantity is invalid")
        order_has_deal_ids_list = False
        order_list_deals: set[str] = set()
        if "deal_ids" in order and order.get("deal_ids") is not None:
            raw_deal_ids = order.get("deal_ids")
            if not isinstance(raw_deal_ids, Sequence) or isinstance(raw_deal_ids, (str, bytes)):
                raise ValueError("trade time correction OpenD order deal_ids must be a list")
            if not raw_deal_ids:
                raise ValueError("trade time correction OpenD order deal_ids must not be empty")
            order_has_deal_ids_list = True
            for deal_item in raw_deal_ids:
                if is_invalid_physical_account_value(deal_item):
                    raise ValueError("trade time correction OpenD order deal_ids contains invalid value")
                deal_text = str(deal_item).strip() if deal_item is not None else ""
                if not deal_text:
                    raise ValueError("trade time correction OpenD order deal_ids contains empty value")
                if deal_text in order_list_deals:
                    raise ValueError("trade time correction OpenD order deal_ids must be unique")
                order_list_deals.add(deal_text)
        declared_order_ns = _collect_declared_namespaces(
            order,
            _OPEND_ORDER_NAMESPACE_KEYS,
            error_msg="trade time correction OpenD order namespace is invalid",
        )
        if len(declared_order_ns) > 1:
            raise ValueError("trade time correction OpenD order namespace is conflicting")
        order_id_ns = next(iter(declared_order_ns), "")
        effective_order_ns = order_id_ns or "futu.order"
        order_by_ns, order_id_conflict = stored_order_identities_by_namespace(order)
        if order_id_conflict:
            raise ValueError("trade time correction OpenD order identity is conflicting")
        non_empty_order_ns = [(ns, ids) for ns, ids in order_by_ns.items() if ids]
        if len(non_empty_order_ns) != 1:
            raise ValueError("trade time correction OpenD order identity is conflicting")
        resolved_order_ns, resolved_order_ids = non_empty_order_ns[0]
        if resolved_order_ns != effective_order_ns or resolved_order_ids != {order_id}:
            raise ValueError("trade time correction OpenD order identity is conflicting")
        order_identity = (effective_order_ns, order_id)
        if expected_order_ns and effective_order_ns != expected_order_ns and not (
            classification == "multi_order_aggregate" and not is_standard_single_execution
        ):
            raise ValueError("trade time correction OpenD order namespace does not match the event")

        declared_deal_ns = _collect_declared_namespaces(
            order,
            _OPEND_DEAL_NAMESPACE_KEYS,
            error_msg="trade time correction OpenD order deal namespace is invalid",
        )
        if len(declared_deal_ns) > 1:
            raise ValueError("trade time correction OpenD order deal namespace is conflicting")
        order_deal_ns = next(iter(declared_deal_ns), "")
        effective_deal_ns = order_deal_ns or "futu.deal"
        scalar_deal_keys = (
            ("deal_id", "dealID", "external_execution_id")
            if order_deal_ns in {"", "futu.deal"}
            else ("deal_id", "dealID")
        )
        order_scalar_deals_by_ns: dict[str, set[str]] = {}
        for deal_key in scalar_deal_keys:
            if deal_key in order and order.get(deal_key) is not None:
                raw_scalar = order.get(deal_key)
                if is_invalid_physical_account_value(raw_scalar):
                    raise ValueError(f"trade time correction OpenD order {deal_key} is invalid")
                deal_text = str(raw_scalar).strip()
                if not deal_text:
                    raise ValueError(f"trade time correction OpenD order {deal_key} is empty")
                order_scalar_deals_by_ns.setdefault("futu.deal", set()).add(deal_text)
        if order_deal_ns not in {"", "futu.deal"} and "external_execution_id" in order and order.get("external_execution_id") is not None:
            raw_ext_exec = order.get("external_execution_id")
            if is_invalid_physical_account_value(raw_ext_exec):
                raise ValueError("trade time correction OpenD order external_execution_id is invalid")
            ext_exec_text = str(raw_ext_exec).strip()
            if not ext_exec_text:
                raise ValueError("trade time correction OpenD order external_execution_id is empty")
            order_scalar_deals_by_ns.setdefault(effective_deal_ns, set()).add(ext_exec_text)
        for scalar_values in order_scalar_deals_by_ns.values():
            if len(scalar_values) > 1:
                raise ValueError("trade time correction OpenD order deal id is conflicting")
        order_scalar_scoped_deals: set[tuple[str, str, str]] = {
            (order_physical, scalar_ns, deal_text)
            for scalar_ns, scalar_values in order_scalar_deals_by_ns.items()
            for deal_text in scalar_values
        }
        order_list_scoped_deals: set[tuple[str, str, str]] = {
            (order_physical, effective_deal_ns, deal_text)
            for deal_text in order_list_deals
        }
        if order_has_deal_ids_list:
            for scope_key in order_scalar_scoped_deals:
                if scope_key[1] == effective_deal_ns and scope_key not in order_list_scoped_deals:
                    raise ValueError("trade time correction OpenD order deal id is conflicting")
        order_scoped_deals = order_scalar_scoped_deals | order_list_scoped_deals
        for scope_key in order_scoped_deals:
            prior_order = seen_deals_by_scope.get(scope_key)
            if prior_order is not None and prior_order != order_identity:
                raise ValueError("trade time correction OpenD deal id must be unique across orders")
            seen_deals_by_scope[scope_key] = order_identity
        order_has_declared_deals = bool(order_scoped_deals)
        if order_has_declared_deals:
            any_declared_deals = True
        if expected_deal_id and expected_deal_ns and order_has_declared_deals:
            expected_deal_key = (order_physical, expected_deal_ns, expected_deal_id)
            order_claims_expected_deal = expected_deal_key in order_scoped_deals
            expected_ns_scalars = {
                scope_key for scope_key in order_scalar_scoped_deals if scope_key[1] == expected_deal_ns
            }
            if expected_ns_scalars:
                order_matches_expected_deal = expected_deal_key in expected_ns_scalars
            else:
                order_matches_expected_deal = expected_deal_key in order_list_scoped_deals
        else:
            order_claims_expected_deal = False
            order_matches_expected_deal = False
        order_deal_records.append(
            (order_identity, order_has_declared_deals, order_matches_expected_deal, order_claims_expected_deal)
        )
        order_ids.append(order_id)
        order_identities.append(order_identity)
        trade_times.append(raw_time)
        quantity += raw_quantity
    if len(order_accounts) != 1:
        raise ValueError("trade time correction OpenD order accounts must match")
    if len(order_identities) != len(set(order_identities)):
        raise ValueError("trade time correction OpenD order ids must be unique")
    is_historical_multi_order_aggregate = (
        classification == "multi_order_aggregate" and not is_standard_single_execution
    )
    if expected_order_identity is not None:
        if classification == "single_order" or is_standard_single_execution:
            if order_identities != [expected_order_identity]:
                raise ValueError("trade time correction OpenD order id does not match the event")
        elif len(order_identities) == 1:
            if order_identities[0] != expected_order_identity:
                raise ValueError("trade time correction OpenD order id does not match the event")
        elif expected_order_identity not in order_identities:
            raise ValueError("trade time correction OpenD order id does not match the event")
    elif is_standard_single_execution:
        if len(order_identities) != 1:
            raise ValueError("trade time correction OpenD order id does not match the event")
        if expected_deal_id and not order_deal_records[0][2]:
            raise ValueError("trade time correction OpenD deal id does not match the event")
    if expected_deal_id and any_declared_deals:
        if is_historical_multi_order_aggregate:
            if expected_order_identity is not None:
                target_matched = False
                for ord_identity, has_declared, matches, claims in order_deal_records:
                    if ord_identity == expected_order_identity:
                        if not has_declared or not matches:
                            raise ValueError("trade time correction OpenD deal id does not match the event")
                        target_matched = True
                    elif claims:
                        raise ValueError("trade time correction OpenD deal id does not match the event")
                if not target_matched:
                    raise ValueError("trade time correction OpenD deal id does not match the event")
            else:
                matching_orders = [ord_identity for ord_identity, _has, matches, _claims in order_deal_records if matches]
                claiming_orders = [ord_identity for ord_identity, _has, _matches, claims in order_deal_records if claims]
                if len(matching_orders) != 1 or len(claiming_orders) != 1 or matching_orders != claiming_orders:
                    raise ValueError("trade time correction OpenD deal id does not match the event")
        elif not all(has_declared and matches for _oid, has_declared, matches, _claims in order_deal_records):
            raise ValueError("trade time correction OpenD deal id does not match the event")
    if expected_contracts is None or Decimal(quantity) != expected_contracts:
        raise ValueError("trade time correction OpenD quantity does not match the event")
    observed_at_ms = evidence.get("observed_at_ms")
    if type(observed_at_ms) is not int or observed_at_ms <= 0:
        raise ValueError("trade time correction OpenD observation time is invalid")
    sorted_order_identities = [
        {"external_order_namespace": ns, "order_id": oid}
        for ns, oid in sorted(order_identities)
    ]
    return min(trade_times), sorted(order_ids), sorted_order_identities, observed_at_ms


def validate_opend_trade_time_evidence(
    *,
    event_id: Any,
    raw_payload: Mapping[str, Any] | None,
    expected_contracts: Decimal | None,
    internal_account: str = "",
    require_event_physical_account: bool = False,
) -> tuple[int, list[str], int]:
    """Validate stored opend_order_evidence.v1 and return earliest time, sorted bare order IDs, and observation time."""
    evidence_time_ms, order_ids, _order_identities, observed_at_ms = (
        validate_opend_trade_time_evidence_details(
            event_id=event_id,
            raw_payload=raw_payload,
            expected_contracts=expected_contracts,
            internal_account=internal_account,
            require_event_physical_account=require_event_physical_account,
        )
    )
    return evidence_time_ms, order_ids, observed_at_ms


def is_futu_physical_account_alias(
    *,
    broker: Any,
    raw_account: Any,
    physical_account_id: Any,
) -> bool:
    """Return True when raw_payload['account'] carries the Futu physical account ID rather than a ledger label."""
    raw_text = str(raw_account or "").strip()
    physical_text = str(physical_account_id or "").strip()
    return bool(
        normalize_broker(broker) == "富途"
        and raw_text
        and physical_text
        and raw_text == physical_text
    )


def execution_event_set_is_complete(rows: Sequence[Mapping[str, Any]]) -> bool:
    """Check execution set completeness with unified Futu physical-account alias semantics."""
    if not rows:
        return False
    group_physical_ids: set[str] = set()
    prepared_rows: list[tuple[dict[str, Any], Mapping[str, Any], Any, str]] = []
    for row in rows:
        row_dict = dict(row)
        raw = row_dict.get("raw_payload")
        raw_map = raw if isinstance(raw, Mapping) else {}
        contract = row_dict.get("contract_key")
        contract_map = contract if isinstance(contract, Mapping) else {}
        execution = raw_map.get("execution_input")
        exec_map = execution if isinstance(execution, Mapping) else {}
        ref = exec_map.get("broker_account_ref")
        ref_map = ref if isinstance(ref, Mapping) else {}
        broker = (
            ref_map.get("broker_id")
            or row_dict.get("broker")
            or contract_map.get("broker")
            or raw_map.get("broker")
        )
        if has_malformed_top_level_broker_account_ref(raw_map):
            return False
        if raw_has_invalid_account_reference_value(raw_map, broker=broker, ref_map=ref_map):
            return False
        if normalize_broker(broker) == "富途":
            row_physical_ids = futu_physical_account_ids_from_raw(
                raw_map,
                ref_map=ref_map,
                event_id=row_dict.get("event_id"),
                internal_accounts=(
                    row_dict.get("account"),
                    contract_map.get("account"),
                    raw_map.get("internal_account"),
                ),
                include_event_id=True,
            )
            if len(row_physical_ids) > 1:
                return False
            group_physical_ids.update(row_physical_ids)
            if len(group_physical_ids) > 1:
                return False
            exec_physical = str(
                ref_map.get("external_account_id")
                or raw_map.get("futu_account_id")
                or (next(iter(row_physical_ids)) if len(row_physical_ids) == 1 else "")
            ).strip()
        else:
            ref_maps = broker_account_ref_maps_from_raw(raw_map, ref_map=ref_map)
            non_futu_physical_ids = {
                str(val).strip()
                for val in (
                    *(ref.get("external_account_id") for ref in ref_maps),
                    raw_map.get("external_account_id"),
                )
                if val not in (None, "") and str(val).strip()
            }
            if len(non_futu_physical_ids) > 1:
                return False
            group_physical_ids.update(non_futu_physical_ids)
            if len(group_physical_ids) > 1:
                return False
            exec_physical = ""
        prepared_rows.append((row_dict, raw_map, broker, exec_physical))

    normalized_rows: list[dict[str, Any]] = []
    for row_dict, raw_map, broker, exec_physical in prepared_rows:
        if is_futu_physical_account_alias(
            broker=broker,
            raw_account=raw_map.get("account"),
            physical_account_id=exec_physical,
        ):
            copied_raw = dict(raw_map)
            copied_raw.pop("account", None)
            copied_raw.setdefault("futu_account_id", exec_physical)
            row_dict["raw_payload"] = copied_raw
        normalized_rows.append(row_dict)
    return ledger_execution_event_set_is_complete(normalized_rows)


def _normalize_combo_relation_field(field: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if field in {"strategy", "leg_role", "yield_enhancement_mode"}:
        return text.lower()
    return text


def _effective_combo_relation_fields(
    state: Mapping[str, Any] | None,
) -> dict[str, str]:
    mapping = state if isinstance(state, Mapping) else {}
    normalized = strategy_metadata_fields_from_payload(dict(mapping), include_legacy=True)
    pair_intent_id = _normalize_combo_relation_field("pair_intent_id", mapping.get("pair_intent_id"))
    if not pair_intent_id:
        for snap_key in _RETIRED_COMBO_SNAPSHOT_KEYS:
            snap = mapping.get(snap_key)
            if isinstance(snap, Mapping):
                candidate = _normalize_combo_relation_field("pair_intent_id", snap.get("pair_intent_id"))
                if candidate:
                    pair_intent_id = candidate
                    break
    return {
        "strategy": _normalize_combo_relation_field("strategy", normalized.get("strategy")),
        "strategy_group_id": _normalize_combo_relation_field("strategy_group_id", normalized.get("strategy_group_id")),
        "leg_role": _normalize_combo_relation_field("leg_role", normalized.get("leg_role")),
        "yield_enhancement_mode": _normalize_combo_relation_field(
            "yield_enhancement_mode",
            normalized.get("yield_enhancement_mode"),
        ),
        "pair_intent_id": pair_intent_id,
    }


def _snapshot_combo_relation_values(
    state: Mapping[str, Any] | None,
) -> dict[str, set[str]]:
    mapping = state if isinstance(state, Mapping) else {}
    out: dict[str, set[str]] = {field: set() for field in _COMBO_RELATION_SEMANTIC_FIELDS}
    if not any(isinstance(mapping.get(key), Mapping) for key in _RETIRED_COMBO_SNAPSHOT_KEYS):
        return out
    seen_ids = {id(mapping)}
    stack: list[Mapping[str, Any]] = []
    for key in _RETIRED_COMBO_SNAPSHOT_KEYS:
        snap = mapping.get(key)
        if isinstance(snap, Mapping) and id(snap) not in seen_ids:
            seen_ids.add(id(snap))
            stack.append(snap)
    while stack:
        snap = stack.pop()
        for field in _COMBO_RELATION_SEMANTIC_FIELDS:
            val = _normalize_combo_relation_field(field, snap.get(field))
            if val:
                out[field].add(val)
        for key in _RETIRED_COMBO_SNAPSHOT_KEYS:
            child = snap.get(key)
            if isinstance(child, Mapping) and id(child) not in seen_ids:
                seen_ids.add(id(child))
                stack.append(child)
    return out


def adjust_patch_retired_combo_declarations_forbidden(
    patch: Mapping[str, Any] | None,
    *,
    pre_event_state: Mapping[str, Any] | None,
) -> bool:
    """Validate every retired-combo declaration in an adjust patch and its snapshots BEFORE merge.

    Every retired combo_yield declaration (strategy/alias, combo_yield: group ID,
    leg_role, yield_enhancement_mode, pair_intent_id) in the top-level patch or any
    nested snapshot must strictly match the authoritative lot attribution immediately
    preceding this event. Masking a retired snapshot declaration under a different or
    cleared top-level strategy_group_id is forbidden.
    """
    if not isinstance(patch, Mapping):
        return False

    def _has_strategy_or_group_declaration(container: Mapping[str, Any]) -> bool:
        return any(
            key in container
            for key in _COMBO_RELATION_SEMANTIC_FIELDS
        ) or any(
            key in container and bool(str(container.get(key) or "").strip())
            for key in ("structure_mode", "expiry_structure")
        )

    if not _has_strategy_or_group_declaration(patch) and not any(
        isinstance(patch.get(key), Mapping) for key in _RETIRED_COMBO_SNAPSHOT_KEYS
    ):
        return False
    snapshots = _iter_retired_combo_snapshots(patch)
    containers: list[Mapping[str, Any]] = [patch, *(snap for _key, snap, _depth in snapshots)]
    if not _has_strategy_or_group_declaration(patch) and not any(
        _has_strategy_or_group_declaration(snap) for _key, snap, _depth in snapshots
    ):
        return False
    pre_is_retired = payload_has_retired_combo_attribution(pre_event_state)
    pre_fields = _effective_combo_relation_fields(pre_event_state)
    has_group_id = _has_nonempty_group_id(
        *containers,
        extra_group_ids=(pre_fields["strategy_group_id"],),
    )
    has_top_group_key = "strategy_group_id" in patch
    top_group_val = str(patch.get("strategy_group_id") or "").strip() if has_top_group_key else ""

    for container in containers:
        if is_retired_combo_strategy(container.get("strategy")):
            return True
        if is_retired_yield_enhancement_mode(container.get("yield_enhancement_mode")):
            return True
        role = _normalize_combo_relation_field("leg_role", container.get("leg_role"))
        if _is_retired_combo_leg_role(role, has_group_id=has_group_id):
            if not pre_is_retired or role != pre_fields["leg_role"]:
                return True
        gid = str(container.get("strategy_group_id") or "").strip()
        if is_retired_combo_group_id(gid):
            if (
                not pre_is_retired
                or not pre_fields["strategy_group_id"]
                or gid != pre_fields["strategy_group_id"]
            ):
                return True
            if has_top_group_key and top_group_val != gid:
                return True
        pair_id = _normalize_combo_relation_field("pair_intent_id", container.get("pair_intent_id"))
        if pair_id and pre_is_retired and pair_id != pre_fields["pair_intent_id"]:
            return True
        if pre_is_retired:
            for field in _COMBO_RELATION_SEMANTIC_FIELDS:
                val = _normalize_combo_relation_field(field, container.get(field))
                if val and val != pre_fields[field]:
                    return True

    for snap_key, snap, depth in snapshots:
        if (depth > 1 or snap_key != "strategy_snapshot") and is_retired_combo_group_id(
            snap.get("strategy_group_id")
        ):
            return True
    if pre_is_retired:
        for field in _COMBO_RELATION_SEMANTIC_FIELDS:
            declared_vals = {
                _normalize_combo_relation_field(field, container.get(field))
                for container in containers
                if field in container
            }
            if len(declared_vals) > 1:
                return True
            for val in declared_vals:
                if val and val != pre_fields[field]:
                    return True
    return False


def retired_combo_attribution_transition_forbidden(
    before_state: Mapping[str, Any] | None,
    after_state: Mapping[str, Any] | None,
) -> bool:
    """Return True when a transition newly forms or rebinds retired combo attribution.

    For non-retired lots, any transition that newly introduces retired combo attribution
    is forbidden. For existing historical combo lots, each semantic relation field
    (strategy, strategy_group_id, leg_role, yield_enhancement_mode, pair_intent_id)
    may only preserve its authoritative pre-change value or be explicitly cleared;
    replacing or injecting any different non-empty value (including multi-field
    replacements or snapshot-only mutations) is forbidden.
    """
    before_retired = payload_has_retired_combo_attribution(before_state)
    after_retired = payload_has_retired_combo_attribution(after_state)
    if not before_retired:
        return after_retired
    before_fields = _effective_combo_relation_fields(before_state)
    after_fields = _effective_combo_relation_fields(after_state)
    for field in _COMBO_RELATION_SEMANTIC_FIELDS:
        after_val = after_fields[field]
        if after_val and after_val != before_fields[field]:
            return True
    after_snap_values = _snapshot_combo_relation_values(after_state)
    for field in _COMBO_RELATION_SEMANTIC_FIELDS:
        for snap_val in after_snap_values[field]:
            if snap_val != before_fields[field]:
                return True
    return False


def reject_newly_formed_retired_combo_attribution(
    *,
    action: str,
    before_state: Mapping[str, Any] | None,
    patch: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Apply patch to authoritative pre-change strategy state and reject newly formed or rebound retired combo attribution."""
    before = dict(before_state or {})
    if not isinstance(patch, Mapping):
        return before
    if adjust_patch_retired_combo_declarations_forbidden(
        patch,
        pre_event_state=before,
    ):
        raise ValueError(f"{action} with strategy=combo_yield has been retired")
    after = apply_strategy_metadata_patch(before, dict(patch), include_legacy=True)
    if retired_combo_attribution_transition_forbidden(before, after):
        raise ValueError(f"{action} with strategy=combo_yield has been retired")
    return after


def safe_int_count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
