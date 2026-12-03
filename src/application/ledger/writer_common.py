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
    effective_contracts_open,
    effective_expiration_ymd,
    effective_multiplier,
    effective_strike,
    strip_retired_strategy_metadata,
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
_RETIRED_COMBO_STRATEGY_IDS = frozenset({STRATEGY_COMBO_YIELD, "sp_lc", "cc_lp", "csp_lc"})
_RETIRED_COMBO_STRATEGY_LABELS = frozenset({"收益增强", "组合收益"})
_RETIRED_COMBO_LEG_ROLES = frozenset(
    {"funding_put", "participation_call", "enhancement_call", "long_put", "short_call"}
)
_RETIRED_COMBO_ATTRIBUTION_KEYS = (
    "leg_role",
    "strategy_group_id",
    "structure_mode",
    "expiry_structure",
    "pair_intent_id",
)


def is_retired_combo_strategy(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    return (
        canonical_strategy_id(text) in _RETIRED_COMBO_STRATEGY_IDS
        or text in _RETIRED_COMBO_STRATEGY_LABELS
    )


def is_retired_combo_group_id(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text.startswith(_RETIRED_COMBO_GROUP_PREFIXES)


def _is_retired_combo_leg_role(value: Any) -> bool:
    return str(value or "").strip().lower() in _RETIRED_COMBO_LEG_ROLES


def _has_retired_combo_attribution(mapping: Mapping[str, Any]) -> bool:
    return (
        is_retired_combo_strategy(mapping.get("strategy"))
        or is_retired_combo_group_id(mapping.get("strategy_group_id"))
        or _is_retired_combo_leg_role(mapping.get("leg_role"))
    )


def payload_has_retired_combo_attribution(payload: Mapping[str, Any] | None) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if _has_retired_combo_attribution(payload):
        return True
    snapshot = payload.get("strategy_snapshot")
    return isinstance(snapshot, Mapping) and _has_retired_combo_attribution(snapshot)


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
        if _has_retired_combo_attribution(decision) or is_retired_combo_strategy(
            decision.get("target_strategy")
        ):
            return True
        members = decision.get("members")
        if isinstance(members, Sequence) and not isinstance(members, (str, bytes)):
            for member in members:
                if isinstance(member, Mapping):
                    after = member.get("after")
                    if isinstance(after, Mapping) and _has_retired_combo_attribution(after):
                        return True
    return False


def strip_retired_combo_yield_attribution(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip retired combo_yield attribution from new broker open payloads while preserving economics."""

    out = strip_retired_strategy_metadata(dict(payload or {}))
    snapshot = out.get("strategy_snapshot")
    snapshot_dict = dict(snapshot) if isinstance(snapshot, Mapping) else None
    top_retired = _has_retired_combo_attribution(out)
    snap_retired = (
        _has_retired_combo_attribution(snapshot_dict)
        if snapshot_dict is not None
        else False
    )
    if top_retired or snap_retired:
        if is_retired_combo_strategy(out.get("strategy")):
            out.pop("strategy", None)
        top_has_active_strategy = bool(str(out.get("strategy") or "").strip())
        if top_retired or not top_has_active_strategy:
            for key in _RETIRED_COMBO_ATTRIBUTION_KEYS:
                out.pop(key, None)
        else:
            if is_retired_combo_group_id(out.get("strategy_group_id")):
                out.pop("strategy_group_id", None)
            if _is_retired_combo_leg_role(out.get("leg_role")):
                out.pop("leg_role", None)
        if snapshot_dict is not None:
            if is_retired_combo_strategy(snapshot_dict.get("strategy")):
                snapshot_dict.pop("strategy", None)
            snap_has_active_strategy = bool(str(snapshot_dict.get("strategy") or "").strip())
            if snap_retired or not snap_has_active_strategy:
                for key in _RETIRED_COMBO_ATTRIBUTION_KEYS:
                    snapshot_dict.pop(key, None)
            else:
                if is_retired_combo_group_id(snapshot_dict.get("strategy_group_id")):
                    snapshot_dict.pop("strategy_group_id", None)
                if _is_retired_combo_leg_role(snapshot_dict.get("leg_role")):
                    snapshot_dict.pop("leg_role", None)
            if snapshot_dict:
                out["strategy_snapshot"] = snapshot_dict
            else:
                out.pop("strategy_snapshot", None)
    return out


def reject_retired_combo_yield_manual_write(
    *,
    action: str,
    strategy: Any = None,
    strategy_group_id: Any = None,
    strategy_snapshot: Any = None,
    strategy_payload: Any = None,
) -> None:
    snap = strategy_snapshot if isinstance(strategy_snapshot, dict) else {}
    payload = strategy_payload if isinstance(strategy_payload, dict) else {}
    for candidate_strategy in (strategy, snap.get("strategy"), payload.get("strategy")):
        if is_retired_combo_strategy(candidate_strategy):
            raise ValueError(f"{action} with strategy=combo_yield has been retired")
    for candidate_group_id in (
        strategy_group_id,
        snap.get("strategy_group_id"),
        payload.get("strategy_group_id"),
    ):
        if is_retired_combo_group_id(candidate_group_id):
            raise ValueError(f"{action} with strategy=combo_yield has been retired")


def safe_int_count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
