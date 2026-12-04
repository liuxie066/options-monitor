from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
from dataclasses import is_dataclass
import hashlib
from types import SimpleNamespace

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.ledger import position_lots_fingerprint
from domain.domain.lifecycle_allocation import validate_stock_settlement_allocation_group
from domain.domain.trade_execution import (
    _FUTU_ECONOMIC_ALIASES,
    _parse_futu_option_code,
    canonical_decimal, canonical_utc_instant, execution_economic_content, execution_instant_milliseconds,
    execution_source_identity_conflicts, ledger_close_allocation_set_is_complete, ledger_event_economic_fingerprint,
    normalize_execution_input, normalize_persisted_execution_input, structured_deal_keys_from_ledger_event,
)
from src.application.symbol_aliases import symbol_aliases_from_config
from .event_codec import trade_event_application_payload, valid_void_target_event_id

from .writer_common import (
    Any,
    ContractKey,
    Decimal,
    InvalidOperation,
    LedgerWriteResult,
    LotCloseResolutionError,
    LotCloseSelector,
    Mapping,
    ProjectionRefreshResult,
    Sequence,
    STRATEGY_METADATA_KEYS,
    TradeEvent,
    _ACTUAL_FEE_COMPONENT_KEYS,
    _ACTUAL_FEE_RAW_SOURCE_KEYS,
    _ACTUAL_FEE_TOTAL_KEYS,
    _RETIRED_COMBO_SNAPSHOT_KEYS,
    adjust_patch_retired_combo_declarations_forbidden,
    adjust_payload_has_retired_combo_attribution,
    apply_strategy_metadata_patch,
    attach_trade_event_cash_conversions,
    broker_account_ref_maps_from_raw,
    broker_external_event_key,
    build_notification_intent,
    canonical_contract_symbol,
    canonical_decimal_text,
    canonical_retired_combo_strategy_group,
    canonical_state_fingerprint,
    canonical_symbol,
    capture_current_decision_projection_fence,
    capture_trade_event_decision_projection_fence,
    defer_current_decision_projection,
    encode_trade_event_for_storage,
    ensure_projection_publishable,
    estimate_futu_executed_option_fee,
    execution_event_set_is_complete,
    finalize_current_decision_projection,
    futu_physical_account_ids_from_raw,
    has_malformed_top_level_broker_account_ref,
    is_futu_physical_account_alias,
    is_invalid_physical_account_value,
    is_retired_combo_strategy,
    json,
    load_cash_fx_payload,
    lot_strategy_metadata_from_trade_events,
    normalize_broker,
    normalize_asset_type,
    normalize_contract_expiration,
    normalize_currency,
    normalize_option_type,
    normalize_position_effect,
    normalize_quantity_unit,
    normalize_trade_side,
    opend_trade_time_evidence_requires_event_physical_account,
    payload_has_retired_combo_attribution,
    project_stored_trade_events_to_position_lots,
    projection_diagnostics_summary,
    projection_refresh_result_from_runtime,
    quantize_money,
    raw_has_invalid_account_reference_value,
    reject_newly_formed_retired_combo_attribution,
    replace,
    resolve_fifo_close_targets,
    resolve_symbol_identity,
    retired_combo_attribution_transition_forbidden,
    run_position_projection_in_transaction,
    strategy_metadata_fields_from_payload,
    strip_retired_combo_yield_attribution,
    strip_retired_strategy_metadata,
    to_decimal,
    utc_now_ms,
    validate_opend_trade_time_evidence,
    validate_opend_trade_time_evidence_details,
    with_sqlite_repo_transaction,
)

from .writer_decision import (
    _begin_lifecycle_decision_projection,
    _defer_lifecycle_decision_projection,
    _event_position_lot_id,
    _finish_lifecycle_decision_projection,
    _finish_trade_event_decision_projection,
    _lifecycle_resolution_after_allocations,
    _projection_mode_for_events,
    _trade_events_by_id,
    lot_id_for_open_event,
)

from .order_fee_semantics import option_fee_input_identity, source_deal_fee_group_problem as _source_deal_group_problem, zero_option_fee_lifecycle_reason
from .external_event_key import (
    applied_execution_association_conflicts,
    broker_deal_completion_payload,
    broker_execution_identity,
    execution_identity_from_input,
    futu_compatibility_source_key,
    require_same_execution,
    require_same_execution_with_aliases,
    stored_order_identities_by_namespace,
)


def rebuild_position_lots_from_trade_events(repo: Any) -> ProjectionRefreshResult:
    def _run(sqlite_repo: Any, conn: Any | None) -> ProjectionRefreshResult:
        if conn is None:
            raise TypeError("position projection rebuild requires SQLite transaction authority")
        event_count = int(
            conn.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0]
        )
        decision_fence = capture_trade_event_decision_projection_fence(
            sqlite_repo,
            conn=conn,
        )
        runtime = run_position_projection_in_transaction(
            sqlite_repo,
            conn=conn,
            mode="forced_full",
        )
        return projection_refresh_result_from_runtime(
            runtime,
            trade_event_count=event_count,
            decision_projection=defer_current_decision_projection(decision_fence),
        )

    return with_sqlite_repo_transaction(
        repo,
        _run,
        require_projection_publication=True,
    )

_ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION: ContextVar[bool] = ContextVar(
    "_ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION",
    default=False,
)
_INCOMING_NORMALIZED_RAW_PAYLOADS: ContextVar[Mapping[str, Mapping[str, Any]] | None] = ContextVar(
    "_INCOMING_NORMALIZED_RAW_PAYLOADS",
    default=None,
)
_INCOMING_TRUSTED_SYMBOL_ALIASES: ContextVar[Mapping[str, Mapping[str, str]] | None] = ContextVar(
    "_INCOMING_TRUSTED_SYMBOL_ALIASES",
    default=None,
)
_TRUSTED_CALLER_SYMBOL_ALIASES: ContextVar[Mapping[str, str] | None] = ContextVar(
    "_TRUSTED_CALLER_SYMBOL_ALIASES",
    default=None,
)


def _resolve_trusted_symbol_aliases(
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve trusted symbol aliases exclusively from caller-supplied runtime config/aliases."""
    if symbol_aliases is None and config is None:
        scoped = _TRUSTED_CALLER_SYMBOL_ALIASES.get()
        if isinstance(scoped, Mapping):
            return {
                str(k).strip().upper(): str(v).strip().upper()
                for k, v in scoped.items()
                if k not in (None, "") and v not in (None, "")
            }
        return {}
    out: dict[str, str] = {}
    if isinstance(config, Mapping):
        for raw_key, raw_val in symbol_aliases_from_config(config).items():
            key = str(raw_key or "").strip().upper()
            val = str(raw_val or "").strip().upper()
            if key and val:
                out[key] = val
    if isinstance(symbol_aliases, Mapping):
        for raw_key, raw_val in symbol_aliases.items():
            key = str(raw_key or "").strip().upper()
            val = str(raw_val or "").strip().upper()
            if key and val:
                out[key] = val
    return out


@contextmanager
def trusted_symbol_aliases_scope(
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
):
    """Bind trusted runtime symbol aliases across write-facade callbacks without touching DTO diagnostics."""
    if symbol_aliases is None and config is None:
        yield
        return
    resolved = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    token = _TRUSTED_CALLER_SYMBOL_ALIASES.set(resolved)
    try:
        yield
    finally:
        _TRUSTED_CALLER_SYMBOL_ALIASES.reset(token)


def _persisted_symbol_aliases_from_raw_input(
    raw_input: Mapping[str, Any],
    *,
    canonical_target: str,
    trusted_symbol_aliases: Mapping[str, str],
) -> dict[str, str]:
    """Extract only raw symbol spellings actually verified via trusted runtime aliases for durable replay."""
    target = str(canonical_target or "").strip().upper()
    if not target or not trusted_symbol_aliases or not isinstance(raw_input, Mapping):
        return {}
    candidates: list[str] = []

    def _collect_container(container: Mapping[str, Any]) -> None:
        for key in (*_FLAT_SYMBOL_KEYS, *_FLAT_OPTION_CODE_KEYS):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        inst = container.get("instrument_ref")
        if isinstance(inst, Mapping):
            sym_val = inst.get("symbol")
            if isinstance(sym_val, str) and sym_val.strip():
                candidates.append(sym_val.strip())

    _collect_container(raw_input)
    nested_exec = raw_input.get("execution_input")
    if isinstance(nested_exec, Mapping) and nested_exec is not raw_input:
        _collect_container(nested_exec)

    aliases: dict[str, str] = {}
    for raw_val in candidates:
        raw_upper = raw_val.upper()
        opt_info = _parse_futu_option_code(raw_val)
        if opt_info:
            root = str(opt_info.get("option_code_root") or "").strip().upper()
            if root:
                resolved_root = canonical_symbol(root, symbol_aliases=trusted_symbol_aliases)
                if resolved_root == target and canonical_symbol(root) != target:
                    aliases[root] = target
            continue
        ident = resolve_symbol_identity(raw_val, symbol_aliases=trusted_symbol_aliases)
        resolved = ident.canonical if ident is not None else canonical_symbol(raw_val, symbol_aliases=trusted_symbol_aliases)
        if resolved == target and canonical_symbol(raw_upper) != target:
            aliases[raw_upper] = target
    return aliases


_ADJUST_STRATEGY_TOUCH_KEYS = frozenset(
    {
        *STRATEGY_METADATA_KEYS,
        *_RETIRED_COMBO_SNAPSHOT_KEYS,
        "pair_intent_id",
    }
)


def _adjust_payload_touches_strategy(payload: Mapping[str, Any] | None) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if "attribution_decision" in payload:
        return True
    patch = payload.get("patch")
    return isinstance(patch, Mapping) and any(
        key in patch for key in _ADJUST_STRATEGY_TOUCH_KEYS
    )


def _new_strategy_touching_adjust_lot_ids(
    events: Sequence[TradeEvent],
    *,
    existing_by_id: Mapping[str, dict[str, Any]],
) -> set[str]:
    """Validate explicit retired-combo payloads and return lot IDs touched by strategy-bearing new adjusts."""
    incoming_raw_map = _INCOMING_NORMALIZED_RAW_PAYLOADS.get() or {}
    affected_lot_ids: set[str] = set()
    for item in events:
        if item.event_type != "adjust" or item.event_id in existing_by_id:
            continue
        payload = item.raw_payload or {}
        lot_id = str(
            item.target_lot_id
            or payload.get("target_lot_id")
            or payload.get("record_id")
            or ""
        ).strip()
        raw_input = incoming_raw_map.get(item.event_id)
        if adjust_payload_has_retired_combo_attribution(
            item.raw_payload,
            allow_patch_retired_group_id=bool(lot_id),
        ) or (
            isinstance(raw_input, Mapping)
            and adjust_payload_has_retired_combo_attribution(
                raw_input,
                allow_patch_retired_group_id=bool(lot_id),
            )
        ):
            raise ValueError(
                "normalized trade adjust with strategy=combo_yield has been retired"
            )
        if not (
            _adjust_payload_touches_strategy(payload)
            or (isinstance(raw_input, Mapping) and _adjust_payload_touches_strategy(raw_input))
        ):
            continue
        if lot_id:
            affected_lot_ids.add(lot_id)
    return affected_lot_ids


def _event_order_key(row: Mapping[str, Any]) -> tuple[int, str]:
    return (int(row.get("event_time_ms") or 0), str(row.get("event_id") or ""))


def _row_adjust_lot_id(row: Mapping[str, Any]) -> str:
    payload = row.get("raw_payload")
    payload_map = payload if isinstance(payload, Mapping) else {}
    return str(
        row.get("target_lot_id")
        or payload_map.get("target_lot_id")
        or payload_map.get("record_id")
        or ""
    ).strip()


def _is_attribution_decision_row(row: Mapping[str, Any]) -> bool:
    if str(row.get("event_type") or "").strip().lower() != "adjust":
        return False
    payload = row.get("raw_payload")
    return isinstance(payload, Mapping) and "attribution_decision" in payload


def _cached_open_strategy_metadata(
    row: Mapping[str, Any],
    lot_id: str,
    cache: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    row_key = id(row)
    cached = cache.get(row_key)
    if cached is not None:
        return cached
    payload = row.get("raw_payload")
    payload_map = payload if isinstance(payload, Mapping) else {}
    if not payload_map:
        metadata: dict[str, Any] = {}
    else:
        metadata = strategy_metadata_fields_from_payload(
            dict(payload_map),
            include_legacy=True,
        )
        if not metadata and isinstance(payload_map.get("fields"), Mapping):
            metadata = lot_strategy_metadata_from_trade_events([row]).get(lot_id, {})
    cache[row_key] = metadata
    return metadata


class _ComponentStrategyPrefixTracker:
    """Exact incremental prefix evaluator for one causally closed lot component."""

    def __init__(
        self,
        ordered_rows: Sequence[Mapping[str, Any]],
        *,
        void_target_by_row_id: Mapping[int, str],
        decision_timestamps: set[int],
        open_meta_cache: dict[int, dict[str, Any]],
        component_affected_lots: set[str],
    ) -> None:
        self._ordered_rows = ordered_rows
        self._void_target_by_row_id = void_target_by_row_id
        self._decision_timestamps = decision_timestamps
        self._has_decision = bool(decision_timestamps)
        self._open_meta_cache = open_meta_cache
        self._component_affected_lots = component_affected_lots
        self._cursor = 0
        self.states: dict[str, dict[str, Any]] = {}
        self._openings_by_lot: dict[str, Mapping[str, Any]] = {}
        self._voided_ids: set[str] = set()
        self._applied_rows_by_lot: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
        self._event_id_to_lot: dict[str, str] = {}
        self._seen_event_ids: set[str] = set()

    def _apply_row_direct(self, row: Mapping[str, Any]) -> str:
        event_type = str(row.get("event_type") or "").strip().lower()
        if event_type == "open":
            lot_id = lot_id_for_open_event(row)
            if lot_id in self._openings_by_lot and self._openings_by_lot[lot_id] != row:
                raise ValueError("duplicate_lot_id")
            self._openings_by_lot[lot_id] = row
            metadata = _cached_open_strategy_metadata(row, lot_id, self._open_meta_cache)
            if metadata:
                self.states.setdefault(lot_id, {}).update(metadata)
            return lot_id
        if event_type != "adjust":
            return ""
        payload = row.get("raw_payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        lot_id = str(row.get("target_lot_id") or payload_map.get("target_lot_id") or "").strip()
        patch = payload_map.get("patch")
        if not lot_id or not isinstance(patch, Mapping):
            return ""
        if not any(key in patch for key in STRATEGY_METADATA_KEYS):
            return ""
        merged = apply_strategy_metadata_patch(
            self.states.get(lot_id, {}),
            dict(patch),
            include_legacy=True,
        )
        self.states[lot_id] = {
            key: merged[key] for key in STRATEGY_METADATA_KEYS if key in merged
        }
        return lot_id

    def _recompute_single_lot(self, lot_id: str) -> None:
        self.states.pop(lot_id, None)
        self._openings_by_lot.pop(lot_id, None)
        for eid, row in self._applied_rows_by_lot.get(lot_id, ()):
            if eid in self._voided_ids:
                continue
            self._apply_row_direct(row)

    def advance_while(self, predicate: Any) -> set[str]:
        dirty: set[str] = set()
        needs_decision_refresh = False
        rows = self._ordered_rows
        total = len(rows)
        while self._cursor < total and predicate(rows[self._cursor]):
            row = rows[self._cursor]
            self._cursor += 1
            event_type = str(row.get("event_type") or "").strip().lower()
            if event_type == "void":
                target_id = self._void_target_by_row_id.get(id(row))
                if not target_id or target_id in self._voided_ids:
                    continue
                self._voided_ids.add(target_id)
                if target_id not in self._seen_event_ids:
                    continue
                if self._has_decision:
                    needs_decision_refresh = True
                else:
                    target_lot = self._event_id_to_lot.get(target_id, "")
                    if target_lot:
                        self._recompute_single_lot(target_lot)
                        dirty.add(target_lot)
                continue
            eid = str(row.get("event_id") or "").strip()
            if eid:
                self._seen_event_ids.add(eid)
            lot_id = (
                lot_id_for_open_event(row)
                if event_type == "open"
                else _row_adjust_lot_id(row)
            )
            if lot_id:
                self._applied_rows_by_lot.setdefault(lot_id, []).append((eid, row))
                if eid:
                    self._event_id_to_lot[eid] = lot_id
            if self._has_decision:
                row_ts = int(row.get("event_time_ms") or 0)
                if (
                    needs_decision_refresh
                    or event_type == "open"
                    or row_ts in self._decision_timestamps
                    or _is_attribution_decision_row(row)
                ):
                    needs_decision_refresh = True
                    continue
            if eid and eid in self._voided_ids:
                continue
            changed_lot = self._apply_row_direct(row)
            if changed_lot:
                dirty.add(changed_lot)
        if needs_decision_refresh:
            self.states = lot_strategy_metadata_from_trade_events(rows[: self._cursor])
            dirty.update(self._component_affected_lots)
        return dirty


def _partition_strategy_causal_components(
    existing_rows: Sequence[Mapping[str, Any]],
    new_event_dicts: Sequence[Mapping[str, Any]],
    *,
    affected_lot_ids: set[str],
) -> tuple[
    dict[str, set[str]],
    dict[str, list[Mapping[str, Any]]],
    dict[str, list[Mapping[str, Any]]],
    dict[int, str],
]:
    """Partition affected lots and causally linked rows into independent connected components in O(N)."""
    parent: dict[str, str] = {lot_id: lot_id for lot_id in affected_lot_ids}

    def _find(lot_id: str) -> str:
        root = lot_id
        while parent[root] != root:
            root = parent[root]
        while parent[lot_id] != root:
            nxt = parent[lot_id]
            parent[lot_id] = root
            lot_id = nxt
        return root

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for source in (existing_rows, new_event_dicts):
        for row in source:
            if not _is_attribution_decision_row(row):
                continue
            decision = (row.get("raw_payload") or {}).get("attribution_decision")
            if not isinstance(decision, Mapping):
                continue
            members = decision.get("members")
            if not isinstance(members, list):
                continue
            member_lots = [
                str(member.get("lot_id") or "").strip()
                for member in members
                if isinstance(member, Mapping) and str(member.get("lot_id") or "").strip()
            ]
            target_lot = _row_adjust_lot_id(row)
            if target_lot:
                member_lots.append(target_lot)
            if not member_lots:
                continue
            first = member_lots[0]
            parent.setdefault(first, first)
            for other in member_lots[1:]:
                parent.setdefault(other, other)
                _union(first, other)

    active_roots = {_find(lot_id) for lot_id in affected_lot_ids}
    lot_to_root = {
        lot_id: root
        for lot_id in parent
        if (root := _find(lot_id)) in active_roots
    }
    affected_by_root: dict[str, set[str]] = {root: set() for root in active_roots}
    for lot_id, root in lot_to_root.items():
        affected_by_root[root].add(lot_id)

    existing_by_root: dict[str, list[Mapping[str, Any]]] = {root: [] for root in active_roots}
    new_by_root: dict[str, list[Mapping[str, Any]]] = {root: [] for root in active_roots}
    event_id_to_root: dict[str, str] = {}
    existing_voids: list[Mapping[str, Any]] = []
    new_voids: list[Mapping[str, Any]] = []

    def _collect_non_voids(
        rows: Sequence[Mapping[str, Any]],
        buckets: dict[str, list[Mapping[str, Any]]],
        void_sink: list[Mapping[str, Any]],
    ) -> None:
        for row in rows:
            event_type = str(row.get("event_type") or "").strip().lower()
            if event_type == "open":
                root = lot_to_root.get(lot_id_for_open_event(row))
                if root is not None:
                    buckets[root].append(row)
                    eid = str(row.get("event_id") or "").strip()
                    if eid:
                        event_id_to_root[eid] = root
            elif event_type == "adjust":
                payload = row.get("raw_payload")
                if _adjust_payload_touches_strategy(payload):
                    root = lot_to_root.get(_row_adjust_lot_id(row))
                    if root is not None:
                        buckets[root].append(row)
                        eid = str(row.get("event_id") or "").strip()
                        if eid:
                            event_id_to_root[eid] = root
            elif event_type == "void":
                void_sink.append(row)

    _collect_non_voids(existing_rows, existing_by_root, existing_voids)
    _collect_non_voids(new_event_dicts, new_by_root, new_voids)

    void_target_by_row_id: dict[int, str] = {}
    for void_list, buckets in ((existing_voids, existing_by_root), (new_voids, new_by_root)):
        for row in void_list:
            target_id = valid_void_target_event_id(row)
            if not target_id:
                continue
            root = event_id_to_root.get(target_id)
            if root is not None:
                buckets[root].append(row)
                void_target_by_row_id[id(row)] = target_id

    return affected_by_root, existing_by_root, new_by_root, void_target_by_row_id


def _reject_new_retired_combo_adjust_events(
    events: Sequence[TradeEvent],
    *,
    existing_by_id: Mapping[str, dict[str, Any]],
    existing_trade_events: Sequence[Mapping[str, Any]] | None = None,
    precomputed_affected_lot_ids: set[str] | None = None,
) -> None:
    """Reject new normalized adjust events carrying or newly forming retired combo_yield attribution.

    Pure-economic adjustments skip strategy-prefix projection in O(1). Strategy-touching
    adjustments partition affected lots into independent causal components and sweep each
    component incrementally (with selective single-lot rollback on valid voids), preserving
    exact per-cutoff equivalence with lot_strategy_metadata_from_trade_events without O(N^2)
    full-history replay under the SQLite write lock.
    """
    affected_lot_ids = (
        set(precomputed_affected_lot_ids)
        if precomputed_affected_lot_ids is not None
        else _new_strategy_touching_adjust_lot_ids(events, existing_by_id=existing_by_id)
    )
    if not affected_lot_ids:
        return
    existing_rows = list(existing_trade_events or ())
    new_event_dicts: list[dict[str, Any]] = []
    for item in events:
        if item.event_id in existing_by_id:
            continue
        event_dict = item.to_dict()
        if item.event_type == "adjust" and not event_dict.get("target_lot_id"):
            payload = item.raw_payload or {}
            resolved_target = str(
                payload.get("target_lot_id") or payload.get("record_id") or ""
            ).strip()
            if resolved_target:
                event_dict["target_lot_id"] = resolved_target
        new_event_dicts.append(event_dict)
    if not new_event_dicts:
        return

    affected_by_root, existing_by_root, new_by_root, void_target_by_row_id = (
        _partition_strategy_causal_components(
            existing_rows,
            new_event_dicts,
            affected_lot_ids=affected_lot_ids,
        )
    )
    open_meta_cache: dict[int, dict[str, Any]] = {}
    incoming_raw_map = _INCOMING_NORMALIZED_RAW_PAYLOADS.get() or {}

    for root in sorted(affected_by_root):
        comp_new = new_by_root[root]
        if not comp_new:
            continue
        comp_existing = existing_by_root[root]
        comp_affected_lots = affected_by_root[root]
        ordered_existing = sorted(comp_existing, key=_event_order_key)
        ordered_all = sorted([*comp_existing, *comp_new], key=_event_order_key)
        new_adjust_by_cutoff = {
            _event_order_key(row): row
            for row in comp_new
            if str(row.get("event_type") or "").strip().lower() == "adjust"
        }
        min_new_key = min(_event_order_key(row) for row in comp_new)
        candidate_cutoffs = sorted(
            {
                _event_order_key(row)
                for row in ordered_all
                if _event_order_key(row) >= min_new_key
            }
        )
        existing_decision_ts = {
            int(row.get("event_time_ms") or 0)
            for row in ordered_existing
            if _is_attribution_decision_row(row)
        }
        all_decision_ts = {
            int(row.get("event_time_ms") or 0)
            for row in ordered_all
            if _is_attribution_decision_row(row)
        }
        before_tracker = _ComponentStrategyPrefixTracker(
            ordered_existing,
            void_target_by_row_id=void_target_by_row_id,
            decision_timestamps=existing_decision_ts,
            open_meta_cache=open_meta_cache,
            component_affected_lots=comp_affected_lots,
        )
        after_tracker = _ComponentStrategyPrefixTracker(
            ordered_all,
            void_target_by_row_id=void_target_by_row_id,
            decision_timestamps=all_decision_ts,
            open_meta_cache=open_meta_cache,
            component_affected_lots=comp_affected_lots,
        )

        def _assert_lots_allowed(lots_to_check: set[str]) -> None:
            for lot_id in sorted(lots_to_check):
                if retired_combo_attribution_transition_forbidden(
                    before_tracker.states.get(lot_id, {}),
                    after_tracker.states.get(lot_id, {}),
                ):
                    raise ValueError(
                        "normalized trade adjust with strategy=combo_yield has been retired"
                    )

        for idx, cutoff in enumerate(candidate_cutoffs):
            new_adjust_row = new_adjust_by_cutoff.get(cutoff)
            pre_after_dirty: set[str] = set()
            pre_new_state: dict[str, Any] | None = None
            new_adjust_lot_id = ""
            if new_adjust_row is not None:
                pre_after_dirty = after_tracker.advance_while(
                    lambda row, c=cutoff: _event_order_key(row) < c
                )
                new_adjust_lot_id = _row_adjust_lot_id(new_adjust_row)
                pre_new_state = dict(after_tracker.states.get(new_adjust_lot_id, {}))
                new_payload = new_adjust_row.get("raw_payload")
                raw_input = incoming_raw_map.get(str(new_adjust_row.get("event_id") or ""))
                for candidate_payload in (new_payload, raw_input):
                    if not isinstance(candidate_payload, Mapping):
                        continue
                    candidate_patch = candidate_payload.get("patch")
                    if isinstance(candidate_patch, Mapping) and adjust_patch_retired_combo_declarations_forbidden(
                        candidate_patch,
                        pre_event_state=pre_new_state,
                    ):
                        raise ValueError(
                            "normalized trade adjust with strategy=combo_yield has been retired"
                        )
            before_dirty = before_tracker.advance_while(
                lambda row, c=cutoff: _event_order_key(row) <= c
            )
            after_dirty = pre_after_dirty | after_tracker.advance_while(
                lambda row, c=cutoff: _event_order_key(row) <= c
            )
            if new_adjust_row is not None and new_adjust_lot_id and pre_new_state is not None:
                if retired_combo_attribution_transition_forbidden(
                    pre_new_state,
                    after_tracker.states.get(new_adjust_lot_id, {}),
                ):
                    raise ValueError(
                        "normalized trade adjust with strategy=combo_yield has been retired"
                    )
            check_lots = (
                comp_affected_lots
                if idx == 0
                else (before_dirty | after_dirty) & comp_affected_lots
            )
            if check_lots:
                _assert_lots_allowed(check_lots)
            is_ts_boundary = (
                idx + 1 == len(candidate_cutoffs)
                or candidate_cutoffs[idx + 1][0] != cutoff[0]
            )
            if is_ts_boundary:
                ts = cutoff[0]
                ts_before_dirty = before_tracker.advance_while(
                    lambda row, limit=ts: int(row.get("event_time_ms") or 0) <= limit
                )
                ts_after_dirty = after_tracker.advance_while(
                    lambda row, limit=ts: int(row.get("event_time_ms") or 0) <= limit
                )
                ts_check_lots = (ts_before_dirty | ts_after_dirty) & comp_affected_lots
                if ts_check_lots:
                    _assert_lots_allowed(ts_check_lots)

        tail_before_dirty = before_tracker.advance_while(lambda _row: True)
        tail_after_dirty = after_tracker.advance_while(lambda _row: True)
        tail_check_lots = (
            comp_affected_lots
            if not candidate_cutoffs
            else (tail_before_dirty | tail_after_dirty) & comp_affected_lots
        )
        if tail_check_lots:
            _assert_lots_allowed(tail_check_lots)


def _legacy_completion_group_identity(row: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    raw = row.get("raw_payload") if isinstance(row.get("raw_payload"), Mapping) else {}
    if execution_identity_from_input(raw.get("execution_input")):
        return None
    comp = raw.get("broker_deal_completion") if isinstance(raw.get("broker_deal_completion"), Mapping) else {}
    source_deal_id = str(comp.get("source_deal_id") or raw.get("source_deal_id") or "").strip()
    if not source_deal_id:
        return None
    contract = row.get("contract_key") if isinstance(row.get("contract_key"), Mapping) else {}
    broker = normalize_broker(row.get("broker") or contract.get("broker") or raw.get("broker") or "")
    account = str(
        row.get("account")
        or contract.get("account")
        or raw.get("internal_account")
        or ""
    ).strip().lower()
    futu_account_id = str(raw.get("futu_account_id") or "").strip()
    return (broker, account, futu_account_id, source_deal_id)


def _validate_legacy_completion_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        raise ValueError("trade_execution_split_incomplete")
    completions: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    event_ids: list[str] = []
    group_identities: set[tuple[str, str, str, str]] = set()
    for row in rows:
        raw = row.get("raw_payload") if isinstance(row.get("raw_payload"), Mapping) else {}
        comp = raw.get("broker_deal_completion")
        if not isinstance(comp, Mapping) or not comp:
            raise ValueError("trade_execution_split_incomplete")
        raw_deal_id = str(raw.get("source_deal_id") or "").strip()
        comp_deal_id = str(comp.get("source_deal_id") or "").strip()
        if raw_deal_id and comp_deal_id and raw_deal_id != comp_deal_id:
            raise ValueError("trade_execution_split_incomplete")
        ident = _legacy_completion_group_identity(row)
        if ident is not None:
            group_identities.add(ident)
        eid = str(row.get("event_id") or "").strip()
        if not eid:
            raise ValueError("trade_execution_split_incomplete")
        event_ids.append(eid)
        completions.append((row, comp))
    if len(set(event_ids)) != len(rows):
        raise ValueError("trade_execution_split_incomplete")
    if len(group_identities) > 1:
        raise ValueError("trade_execution_split_incomplete")
    split_counts = {comp.get("split_count") for _row, comp in completions}
    expected_totals = {comp.get("expected_contracts") for _row, comp in completions}
    if len(split_counts) != 1 or len(expected_totals) != 1:
        raise ValueError("trade_execution_split_incomplete")
    split_count = next(iter(split_counts))
    expected_total = next(iter(expected_totals))
    if (
        type(split_count) is not int
        or split_count <= 0
        or type(expected_total) is not int
        or expected_total <= 0
        or len(rows) != split_count
    ):
        raise ValueError("trade_execution_split_incomplete")
    raw_indexes = [comp.get("split_index") for _row, comp in completions]
    if any(type(idx) is not int for idx in raw_indexes) or set(raw_indexes) != set(range(1, split_count + 1)):
        raise ValueError("trade_execution_split_incomplete")
    total_contracts = 0
    for row, comp in completions:
        allocated = comp.get("allocated_contracts")
        try:
            row_contracts = int(row.get("contracts"))
        except (TypeError, ValueError):
            raise ValueError("trade_execution_split_incomplete") from None
        if type(allocated) is not int or allocated <= 0 or allocated != row_contracts:
            raise ValueError("trade_execution_split_incomplete")
        total_contracts += row_contracts
    if total_contracts != expected_total:
        raise ValueError("trade_execution_split_incomplete")
    if len(rows) > 1:
        event_types = {str(row.get("event_type") or "").strip().lower() for row in rows}
        close_types = {"close", "expire_close", "assignment", "exercise"}
        if event_types == {"open", "close"}:
            opens = [row for row in rows if str(row.get("event_type") or "").strip().lower() == "open"]
            closes = [row for row in rows if str(row.get("event_type") or "").strip().lower() == "close"]
            close_targets = [
                str(
                    row.get("target_lot_id")
                    or (row.get("raw_payload") or {}).get("target_lot_id")
                    or (row.get("raw_payload") or {}).get("record_id")
                    or ""
                ).strip()
                for row in closes
            ]
            if (
                len(opens) != 1
                or opens[0].get("target_lot_id")
                or not all(close_targets)
                or len(set(close_targets)) != len(closes)
            ):
                raise ValueError("trade_execution_split_incomplete")
            if any("close_target_resolution" in (row.get("raw_payload") or {}) for row in rows):
                if not ledger_close_allocation_set_is_complete([dict(r) for r in closes], check_source_quantity=False):
                    raise ValueError("trade_execution_split_incomplete")
            fingerprints = {
                tuple(
                    val
                    for idx, val in enumerate(ledger_event_economic_fingerprint(dict(row)))
                    if idx not in {0, 5}
                )
                for row in rows
            }
            if len(fingerprints) != 1 or any(val in (None, "") for val in next(iter(fingerprints))):
                raise ValueError("trade_execution_split_incomplete")
        elif event_types <= close_types:
            targets = [
                str(
                    row.get("target_lot_id")
                    or (row.get("raw_payload") or {}).get("target_lot_id")
                    or (row.get("raw_payload") or {}).get("record_id")
                    or ""
                ).strip()
                for row in rows
            ]
            if not all(targets) or len(set(targets)) != len(rows):
                raise ValueError("trade_execution_split_incomplete")
            if any("close_target_resolution" in (row.get("raw_payload") or {}) for row in rows):
                if not ledger_close_allocation_set_is_complete([dict(r) for r in rows]):
                    raise ValueError("trade_execution_split_incomplete")
            fingerprints = {ledger_event_economic_fingerprint(dict(row)) for row in rows}
            if len(fingerprints) != 1 or any(val in (None, "") for val in next(iter(fingerprints))):
                raise ValueError("trade_execution_split_incomplete")
        else:
            raise ValueError("trade_execution_split_incomplete")


def _verify_stored_legacy_completion_group(
    group_items: Sequence[TradeEvent],
    *,
    existing_by_id: Mapping[str, dict[str, Any]],
    ledger_rows: Sequence[Mapping[str, Any]],
) -> None:
    voided = {valid_void_target_event_id(dict(row)) for row in ledger_rows}
    if any(item.event_id in voided for item in group_items):
        raise ValueError("trade_execution_split_incomplete")
    identities = {
        _legacy_completion_group_identity(existing_by_id[item.event_id])
        for item in group_items
    }
    if len(identities) != 1:
        raise ValueError("trade_execution_split_incomplete")
    identity = next(iter(identities))
    if identity is not None:
        stored_group = [
            row
            for row in ledger_rows
            if str(row.get("event_id") or "") not in voided
            and _legacy_completion_group_identity(row) == identity
        ]
    else:
        stored_group = [existing_by_id[item.event_id] for item in group_items]
    stored_ids = {str(row.get("event_id") or "") for row in stored_group}
    if not all(item.event_id in stored_ids for item in group_items):
        raise ValueError("trade_execution_split_incomplete")
    _validate_legacy_completion_rows(stored_group)


def _assert_execution_allocation_groups_complete(
    storage_events: Sequence[TradeEvent],
    *,
    existing_by_id: Mapping[str, dict[str, Any]],
    allow_existing_single_child_replay: bool,
    repo: Any | None = None,
    conn: Any | None = None,
) -> None:
    """Reject first-time publication or legacy replay of incomplete execution split allocations."""
    allocation_groups: dict[Any, list[TradeEvent]] = {}
    for item in storage_events:
        raw = item.raw_payload or {}
        existing_row = existing_by_id.get(item.event_id)
        existing_raw = (existing_row.get("raw_payload") or {}) if isinstance(existing_row, Mapping) else {}
        exec_id = execution_identity_from_input(raw.get("execution_input")) or execution_identity_from_input(
            existing_raw.get("execution_input")
        )
        if raw.get("broker_deal_completion") or existing_raw.get("broker_deal_completion") or exec_id:
            if exec_id:
                key: Any = ("exec", exec_id)
            else:
                legacy_ident = _legacy_completion_group_identity(existing_row or item.to_dict())
                key = ("legacy", legacy_ident) if legacy_ident is not None else ("legacy_id", item.event_id)
            allocation_groups.setdefault(key, []).append(item)
    cached_ledger_rows: list[dict[str, Any]] | None = None
    for group in allocation_groups.values():
        has_exec_id = any(
            execution_identity_from_input((item.raw_payload or {}).get("execution_input"))
            or execution_identity_from_input(
                ((existing_by_id.get(item.event_id) or {}).get("raw_payload") or {}).get("execution_input")
            )
            for item in group
        )
        has_completion = any(
            (item.raw_payload or {}).get("broker_deal_completion")
            or ((existing_by_id.get(item.event_id) or {}).get("raw_payload") or {}).get("broker_deal_completion")
            for item in group
        )
        if not has_exec_id and not has_completion:
            continue
        all_existing = all(item.event_id in existing_by_id for item in group)
        any_existing = any(item.event_id in existing_by_id for item in group)
        if any_existing and not all_existing:
            raise ValueError("trade_execution_split_incomplete")
        if all_existing and allow_existing_single_child_replay and has_exec_id:
            # Already verified against the full stored execution group by _verify_standard_execution_replay_rows.
            continue
        if has_exec_id:
            group_dicts = [item.to_dict() for item in group]
            if not execution_event_set_is_complete(group_dicts):
                raise ValueError("trade_execution_split_incomplete")
            exec_quantities = {
                Decimal(str((item.raw_payload or {})["execution_input"]["quantity"]))
                for item in group
                if isinstance((item.raw_payload or {}).get("execution_input"), Mapping)
                and (item.raw_payload or {})["execution_input"].get("quantity") not in (None, "")
            }
            if len(exec_quantities) > 1 or (
                len(exec_quantities) == 1
                and sum(Decimal(str(item.contracts)) for item in group) != next(iter(exec_quantities))
            ):
                raise ValueError("trade_execution_split_incomplete")
        elif has_completion:
            if all_existing:
                if cached_ledger_rows is None:
                    cached_ledger_rows = (
                        list(repo.list_trade_events(conn=conn))
                        if repo is not None
                        else list(existing_by_id.values())
                    )
                _verify_stored_legacy_completion_group(
                    group,
                    existing_by_id=existing_by_id,
                    ledger_rows=cached_ledger_rows,
                )
            else:
                _validate_legacy_completion_rows([item.to_dict() for item in group])


def persist_trade_event_object(repo: Any, event: Any) -> LedgerWriteResult:
    def _run(sqlite_repo: Any, conn: Any | None) -> LedgerWriteResult:
        if conn is None:
            raise TypeError("trade event persistence requires SQLite transaction authority")
        storage_events = [
            _canonical_storage_event(item)
            for item in _events_for_storage(sqlite_repo, event, conn=conn)
        ]
        existing_by_id = _trade_events_by_id(
            sqlite_repo,
            [item.event_id for item in storage_events],
            conn=conn,
        )
        _assert_execution_allocation_groups_complete(
            storage_events,
            existing_by_id=existing_by_id,
            allow_existing_single_child_replay=True,
            repo=sqlite_repo,
            conn=conn,
        )
        if _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.get():
            affected_strategy_lots = _new_strategy_touching_adjust_lot_ids(
                storage_events,
                existing_by_id=existing_by_id,
            )
            if affected_strategy_lots:
                _reject_new_retired_combo_adjust_events(
                    storage_events,
                    existing_by_id=existing_by_id,
                    existing_trade_events=sqlite_repo.list_trade_events(conn=conn),
                    precomputed_affected_lot_ids=affected_strategy_lots,
                )
        storage_events = [
            _event_with_existing_historical_combo_attribution(
                item,
                existing_by_id[item.event_id],
            )
            if item.event_id in existing_by_id
            else item
            for item in storage_events
        ]
        storage_events = [
            _event_with_existing_audited_trade_time_correction(
                item,
                existing_by_id[item.event_id],
            )
            if item.event_id in existing_by_id
            else item
            for item in storage_events
        ]
        observed_at_ms = utc_now_ms()
        storage_events = _prepare_fee_evidence_for_storage(
            storage_events,
            existing_by_id=existing_by_id,
            frozen_at_ms=observed_at_ms,
        )
        fx_payload = load_cash_fx_payload(sqlite_repo, conn=conn)
        storage_events = [
            _event_with_existing_cash_conversions(item, existing_by_id[item.event_id])
            if item.event_id in existing_by_id
            else attach_trade_event_cash_conversions(
                item,
                fx_payload=fx_payload,
                observed_at_ms=observed_at_ms,
            )
            for item in storage_events
        ]
        decision_fence = capture_trade_event_decision_projection_fence(
            sqlite_repo,
            conn=conn,
        )
        runtime = run_position_projection_in_transaction(
            sqlite_repo,
            storage_events,
            conn=conn,
            mode=_projection_mode_for_events(storage_events),
        )
        result = {
            "event_id": storage_events[0].event_id,
            "record_id": _event_position_lot_id(storage_events[0]),
            "created": any(runtime.created_flags),
            "position_lot_count": int(runtime.position_lot_count),
            "decision_projection": _finish_trade_event_decision_projection(
                sqlite_repo,
                conn=conn,
                fence=decision_fence,
                events=storage_events,
                created_flags=runtime.created_flags,
            ),
        }
        result.update(projection_diagnostics_summary(runtime.diagnostics))
        return LedgerWriteResult.from_payload(result)

    return with_sqlite_repo_transaction(
        repo,
        _run,
        require_projection_publication=True,
    )

def _canonical_rows(rows: Sequence[dict[str, Any]]) -> list[str]:
    return sorted(
        json.dumps(dict(item or {}), ensure_ascii=False, sort_keys=True)
        for item in rows
    )

def _canonical_storage_event(item: Any) -> TradeEvent:
    encoded = encode_trade_event_for_storage(item)
    if encoded.event is None:  # pragma: no cover - encoder raises before this branch
        raise ValueError("trade event could not be canonicalized for storage")
    return encoded.event

def _prepare_fee_evidence_for_storage(
    events: Sequence[TradeEvent],
    *,
    existing_by_id: Mapping[str, dict[str, Any]],
    frozen_at_ms: int,
) -> list[TradeEvent]:
    """Freeze fee estimates only for new events and preserve replay evidence."""

    rows = list(events)
    grouped: dict[str, list[int]] = {}
    for index, event in enumerate(rows):
        payload = event.raw_payload or {}
        fee_order_group_id = str(
            payload.get("source_deal_id") or payload.get("fee_order_group_id") or ""
        ).strip()
        if fee_order_group_id and (event.event_type == "close" or (event.event_type == "open" and payload.get("broker_deal_completion"))):
            grouped.setdefault(fee_order_group_id, []).append(index)
    handled: set[int] = set()
    for indexes in grouped.values():
        if len(indexes) < 2:
            continue
        existing_count = sum(rows[index].event_id in existing_by_id for index in indexes)
        if 0 < existing_count < len(indexes):
            raise ValueError("broker close split replay is only partially present")
        if existing_count:
            continue
        group = [rows[index] for index in indexes]
        frozen = _freeze_source_deal_fee_group(
            group,
            frozen_at_ms=frozen_at_ms,
        )
        for index, event in zip(indexes, frozen, strict=True):
            rows[index] = event
            handled.add(index)

    for index, event in enumerate(rows):
        existing = existing_by_id.get(event.event_id)
        if existing is not None:
            rows[index] = _event_with_existing_fee_evidence(event, existing)
        elif index not in handled:
            rows[index] = _freeze_new_event_fee(event, frozen_at_ms=frozen_at_ms)
    return rows

def _freeze_source_deal_fee_group(
    events: Sequence[TradeEvent],
    *,
    frozen_at_ms: int,
) -> list[TradeEvent]:
    problem = _source_deal_group_problem(events)
    resolutions = [_incoming_fee_resolution(event) for event in events]
    diagnostics = _group_fee_candidate_diagnostics(resolutions)
    if problem is not None:
        return [
            _event_with_missing_fee(event, reason=problem, diagnostics=diagnostics)
            for event in events
        ]
    if all(item["status"] == "explicit_missing" for item in resolutions):
        return [replace(event, fees=0.0) for event in events]
    if any(item["status"] == "explicit_missing" for item in resolutions):
        return [
            _event_with_missing_fee(
                event,
                reason="source_deal_fee_evidence_conflict",
                diagnostics=diagnostics,
            )
            for event in events
        ]
    blocked = [item for item in resolutions if item["status"] == "missing"]
    actual = [item for item in resolutions if item["status"] == "actual"]
    if blocked or (actual and len(actual) != len(events)):
        reason = (
            str(blocked[0]["reason"])
            if blocked
            else "source_deal_fee_evidence_conflict"
        )
        return [
            _event_with_missing_fee(event, reason=reason, diagnostics=diagnostics)
            for event in events
        ]
    if actual:
        amounts = {item["amount"] for item in actual}
        sources = {str(item["source"]) for item in actual}
        if len(amounts) != 1 or len(sources) != 1:
            return [
                _event_with_missing_fee(
                    event,
                    reason="source_deal_fee_evidence_conflict",
                    diagnostics=diagnostics,
                )
                for event in events
            ]
        return _allocate_actual_fee_group(
            events,
            total=next(iter(amounts)),
            source=next(iter(sources)),
            frozen_at_ms=frozen_at_ms,
        )
    return _freeze_formula_fee_group(events, frozen_at_ms=frozen_at_ms)

def _allocate_actual_fee_group(
    events: Sequence[TradeEvent],
    *,
    total: Decimal,
    source: str,
    frozen_at_ms: int,
) -> list[TradeEvent]:
    rows = sorted(events, key=lambda item: (item.event_time_ms, item.event_id))
    total_contracts = sum(event.contracts for event in rows)
    allocated = Decimal(0)
    by_id: dict[str, TradeEvent] = {}
    for index, event in enumerate(rows):
        amount = (
            quantize_money(total - allocated)
            if index == len(rows) - 1
            else quantize_money(total * Decimal(event.contracts) / Decimal(total_contracts))
        )
        allocated = quantize_money(allocated + amount)
        by_id[event.event_id] = _event_with_actual_fee(
            event,
            amount=amount,
            source=source,
            frozen_at_ms=frozen_at_ms,
        )
    return [by_id[event.event_id] for event in events]

def _freeze_formula_fee_group(
    events: Sequence[TradeEvent],
    *,
    frozen_at_ms: int,
) -> list[TradeEvent]:
    rows = sorted(events, key=lambda item: (item.event_time_ms, item.event_id))
    if any(normalize_broker(event.contract_key.broker) != "富途" for event in rows):
        return [
            _event_with_missing_fee(event, reason="unsupported_broker_fee_schedule")
            for event in events
        ]
    first = rows[0]
    comparable = {
        option_fee_input_identity(event)
        for event in rows
    }
    if len(comparable) != 1:
        return [
            _event_with_missing_fee(event, reason="source_deal_fee_inputs_conflict")
            for event in events
        ]
    total_contracts = sum(int(event.contracts) for event in rows)
    try:
        estimate = estimate_futu_executed_option_fee(
            first.currency,
            first.price,
            contracts=total_contracts,
            multiplier=int(first.multiplier),
            is_sell=option_fee_input_identity(first)[-1] == "sell",
        )
    except (TypeError, ValueError):
        return [
            _event_with_missing_fee(event, reason="option_fee_estimate_failed")
            for event in events
        ]
    total = quantize_money(estimate.amount)
    allocated = Decimal(0)
    by_id: dict[str, TradeEvent] = {}
    for index, event in enumerate(rows):
        amount = (
            quantize_money(total - allocated)
            if index == len(rows) - 1
            else quantize_money(total * Decimal(event.contracts) / Decimal(total_contracts))
        )
        allocated = quantize_money(allocated + amount)
        by_id[event.event_id] = _event_with_estimated_fee(
            event,
            amount=amount,
            estimate=estimate,
            frozen_at_ms=frozen_at_ms,
        )
    return [by_id[event.event_id] for event in events]

def _freeze_new_event_fee(event: TradeEvent, *, frozen_at_ms: int) -> TradeEvent:
    zero_reason = zero_option_fee_lifecycle_reason(event)
    if zero_reason and event.event_type == "assignment":
        resolution = _incoming_fee_resolution(event)
        if resolution["status"] == "actual":
            return _event_with_actual_fee(
                event,
                amount=resolution["amount"],
                source=str(resolution["source"]),
                frozen_at_ms=frozen_at_ms,
            )
        if resolution["status"] == "missing":
            return _event_with_missing_fee(
                event,
                reason=str(resolution["reason"]),
                diagnostics=list(resolution.get("diagnostics") or []),
            )
        return _event_with_actual_fee(
            event,
            amount=Decimal(0),
            source="option_assignment_lifecycle",
            reason=zero_reason,
            frozen_at_ms=frozen_at_ms,
        )
    if event.event_type == "expire_close":
        resolution = _incoming_fee_resolution(event)
        if resolution["status"] == "actual":
            return _event_with_actual_fee(
                event,
                amount=resolution["amount"],
                source=str(resolution["source"]),
                frozen_at_ms=frozen_at_ms,
            )
        if resolution["status"] == "explicit_missing":
            return replace(event, fees=0.0)
        if resolution["status"] == "missing":
            return _event_with_missing_fee(
                event,
                reason=str(resolution["reason"]),
                diagnostics=list(resolution.get("diagnostics") or []),
            )
        payload = event.raw_payload or {}
        if zero_reason:
            return _event_with_actual_fee(
                event,
                amount=Decimal(0),
                source="option_expiry_lifecycle",
                reason=zero_reason,
                frozen_at_ms=frozen_at_ms,
            )
        return _event_with_missing_fee(
            event,
            reason=(
                "broker_order_fee_pending"
                if str(payload.get("order_id") or "").strip()
                else "broker_order_identity_missing"
            ),
        )
    if event.event_type not in {"open", "close"}:
        return event
    if normalize_broker(event.contract_key.broker) != "富途":
        return _event_with_missing_fee(
            event,
            reason="unsupported_broker_fee_schedule",
        )
    resolution = _incoming_fee_resolution(event)
    if resolution["status"] == "actual":
        return _event_with_actual_fee(
            event,
            amount=resolution["amount"],
            source=str(resolution["source"]),
            frozen_at_ms=frozen_at_ms,
        )
    if resolution["status"] == "explicit_missing":
        return replace(event, fees=0.0)
    if resolution["status"] == "missing":
        return _event_with_missing_fee(
            event,
            reason=str(resolution["reason"]),
            diagnostics=list(resolution.get("diagnostics") or []),
        )
    try:
        estimate = estimate_futu_executed_option_fee(
            event.currency,
            event.price,
            contracts=int(event.contracts),
            multiplier=int(event.multiplier),
            is_sell=(
                event.position_side == "short"
                if event.event_type == "open"
                else event.position_side == "long"
            ),
        )
    except (TypeError, ValueError):
        return _event_with_missing_fee(event, reason="option_fee_estimate_failed")
    return _event_with_estimated_fee(
        event,
        amount=quantize_money(estimate.amount),
        estimate=estimate,
        frozen_at_ms=frozen_at_ms,
    )

def _incoming_fee_resolution(event: TradeEvent) -> dict[str, Any]:
    payload = dict(event.raw_payload or {})
    provenance = payload.get("fee_provenance")
    basis = ""
    if provenance is not None and not isinstance(provenance, Mapping):
        return _missing_fee_resolution("actual_fee_candidate_invalid")
    if isinstance(provenance, Mapping):
        basis = str(provenance.get("basis") or "").strip().lower()
        if basis not in {"actual", "estimated", "missing"}:
            return _missing_fee_resolution("actual_fee_candidate_invalid")

    raw_candidates, raw_present, raw_problem = _raw_actual_fee_candidates(payload)
    top_amount, top_problem = _optional_fee_amount(event.fees)
    top_present = top_problem is not None or (top_amount is not None and top_amount != 0)
    explicit_actual = basis == "actual"
    incoming_actual = bool(explicit_actual or raw_present or top_present)
    if not incoming_actual:
        if basis == "missing":
            return {"status": "explicit_missing", "diagnostics": []}
        return {"status": "formula", "diagnostics": []}
    if not _trusted_actual_fee_context(event):
        unadmitted_candidates: list[tuple[int, str, Decimal, str]] = []
        if explicit_actual and isinstance(provenance, Mapping):
            amount, problem = _optional_fee_amount(provenance.get("amount"))
            if problem is None:
                if amount is None:
                    amount = top_amount or Decimal(0)
                unadmitted_candidates.append(
                    (
                        0,
                        "explicit_provenance",
                        amount,
                        str(provenance.get("source") or "opend.trade_event"),
                    )
                )
        unadmitted_candidates.extend(raw_candidates)
        if top_present and top_amount is not None:
            unadmitted_candidates.append((3, "legacy_top_level", top_amount, "legacy_top_level"))
        unadmitted_diagnostics = [
            {"source": label, "amount": format(amount, "f")}
            for _priority, label, amount, _source in sorted(
                unadmitted_candidates,
                key=lambda item: (item[1], item[2]),
            )
        ]
        return _missing_fee_resolution("actual_fee_evidence_not_admitted", unadmitted_diagnostics)
    if top_problem is not None or raw_problem is not None:
        return _missing_fee_resolution("actual_fee_candidate_invalid")
    if top_present and basis in {"estimated", "missing"}:
        return _missing_fee_resolution("actual_fee_basis_conflict")

    candidates: list[tuple[int, str, Decimal, str]] = []
    if explicit_actual:
        amount, problem = _optional_fee_amount(provenance.get("amount"))
        if problem is not None:
            return _missing_fee_resolution("actual_fee_candidate_invalid")
        if amount is None:
            amount = top_amount or Decimal(0)
        candidates.append(
            (
                0,
                "explicit_provenance",
                amount,
                str(provenance.get("source") or "opend.trade_event"),
            )
        )
    candidates.extend(raw_candidates)
    if top_present and top_amount is not None:
        candidates.append((3, "legacy_top_level", top_amount, "legacy_top_level"))
    diagnostics = [
        {"source": label, "amount": format(amount, "f")}
        for _priority, label, amount, _source in sorted(
            candidates,
            key=lambda item: (item[1], item[2]),
        )
    ]
    if not candidates:
        return _missing_fee_resolution("actual_fee_candidate_invalid", diagnostics)
    if len({amount for _priority, _label, amount, _source in candidates}) != 1:
        return _missing_fee_resolution("actual_fee_candidates_conflict", diagnostics)
    selected = min(candidates, key=lambda item: (item[0], item[1]))
    return {
        "status": "actual",
        "amount": selected[2],
        "source": selected[3],
        "diagnostics": diagnostics,
    }

def _trusted_actual_fee_context(event: TradeEvent) -> bool:
    payload = event.raw_payload or {}
    return bool(
        normalize_broker(event.contract_key.broker) == "富途"
        and event.source == "opend_push"
        and str(payload.get("source_type") or "").strip().lower()
        == "broker_trade_event"
        and str(payload.get("futu_account_id") or "").strip()
        and str(payload.get("order_id") or "").strip()
    )

def _raw_actual_fee_candidates(
    payload: Mapping[str, Any],
) -> tuple[list[tuple[int, str, Decimal, str]], bool, str | None]:
    candidates: list[tuple[int, str, Decimal, str]] = []
    present = False
    for source_name, source in _raw_fee_sources(payload):
        totals = [(key, source.get(key)) for key in _ACTUAL_FEE_TOTAL_KEYS if key in source]
        components = [
            (key, source.get(key))
            for key in _ACTUAL_FEE_COMPONENT_KEYS
            if key in source
        ]
        if totals:
            present = True
            for key, value in totals:
                amount, problem = _optional_fee_amount(value)
                if problem is not None or amount is None:
                    return [], True, "actual_fee_candidate_invalid"
                candidates.append(
                    (1, f"{source_name}.{key}", amount, f"opend.trade_event.{source_name}.{key}")
                )
        elif components:
            present = True
            amount = Decimal(0)
            for _key, value in components:
                component, problem = _optional_fee_amount(value, absolute=True)
                if problem is not None or component is None:
                    return [], True, "actual_fee_candidate_invalid"
                amount = quantize_money(amount + component)
            candidates.append(
                (2, f"{source_name}.components", amount, f"opend.trade_event.{source_name}.components")
            )
    return candidates, present, None

def _raw_fee_sources(payload: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    sources: list[tuple[str, Mapping[str, Any]]] = [("raw_payload", payload)]
    for key in _ACTUAL_FEE_RAW_SOURCE_KEYS:
        value = payload.get(key)
        if isinstance(value, Mapping) and value is not payload:
            sources.append((key, value))
    return sources

def _optional_fee_amount(
    value: Any,
    *,
    absolute: bool = False,
) -> tuple[Decimal | None, str | None]:
    if value in (None, ""):
        return None, None
    try:
        amount = quantize_money(to_decimal(value, field_name="actual fee candidate"))
    except (InvalidOperation, TypeError, ValueError):
        return None, "actual_fee_candidate_invalid"
    if not amount.is_finite():
        return None, "actual_fee_candidate_invalid"
    if absolute:
        amount = abs(amount)
    elif amount < 0:
        return None, "actual_fee_candidate_invalid"
    return amount, None

def _missing_fee_resolution(
    reason: str,
    diagnostics: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    return {
        "status": "missing",
        "reason": reason,
        "diagnostics": [dict(item) for item in diagnostics],
    }

def _group_fee_candidate_diagnostics(
    resolutions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    unique = {
        json.dumps(dict(item), ensure_ascii=False, sort_keys=True)
        for resolution in resolutions
        for item in resolution.get("diagnostics") or []
        if isinstance(item, Mapping)
    }
    return [json.loads(item) for item in sorted(unique)]

def _event_with_estimated_fee(
    event: TradeEvent,
    *,
    amount: Decimal,
    estimate: Any,
    frozen_at_ms: int,
) -> TradeEvent:
    payload = dict(event.raw_payload or {})
    payload["fee_provenance"] = {
        "basis": "estimated",
        "amount": canonical_decimal_text(amount),
        "source": "formula",
        "reason": "executed_option_fee_formula",
        "formula_version": estimate.fee_schedule_version,
        "formula_basis": estimate.fee_basis,
        "schedule_reference": estimate.fee_schedule_url,
        "frozen_at_ms": int(frozen_at_ms),
    }
    return replace(event, fees=0.0, raw_payload=payload)

def _event_with_actual_fee(
    event: TradeEvent,
    *,
    amount: Decimal,
    source: str,
    frozen_at_ms: int,
    reason: str = "broker_receipt_fee",
) -> TradeEvent:
    payload = dict(event.raw_payload or {})
    incoming = payload.get("fee_provenance")
    provenance = {
        key: incoming[key]
        for key in (
            "provider_observed_at_ms",
            "provider_batch_id",
            "fee_details_sha256",
        )
        if isinstance(incoming, Mapping) and incoming.get(key) not in (None, "")
    }
    payload["fee_provenance"] = {
        "basis": "actual",
        "amount": canonical_decimal_text(amount),
        "source": source,
        "reason": reason,
        "frozen_at_ms": int(frozen_at_ms),
        **provenance,
    }
    return replace(event, fees=float(amount), raw_payload=payload)

def _event_with_missing_fee(
    event: TradeEvent,
    *,
    reason: str,
    diagnostics: Sequence[Mapping[str, Any]] = (),
) -> TradeEvent:
    payload = dict(event.raw_payload or {})
    payload["fee_provenance"] = {
        "basis": "missing",
        "source": "writer",
        "reason": reason,
    }
    if diagnostics:
        payload["fee_provenance"]["candidate_diagnostics"] = [
            dict(item) for item in diagnostics
        ]
    return replace(event, fees=0.0, raw_payload=payload)

def _event_with_audited_settlement_fee(event: TradeEvent, existing: dict[str, Any], *, conn: Any) -> TradeEvent:
    """Retain audited stock fees on an incomplete-fee replay; preserve all other input."""
    if event.event_type not in {"assignment", "exercise"}:
        return event
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='broker_fee_enrichment_audit'").fetchone() is None:
        return event
    stored_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (event.event_id,)).fetchone()
    if stored_json is None:
        return event
    current_hash = hashlib.sha256(str(stored_json[0]).encode("utf-8")).hexdigest()
    audited_hashes = {row[0] for row in conn.execute(
        "SELECT after_event_sha256 FROM broker_fee_enrichment_audit WHERE event_kind = 'stock_settlement' "
        "AND event_id = ? AND before_basis IN ('missing', 'estimated') AND after_basis = 'actual'",
        (event.event_id,),
    )}
    # FX backfill/correction can legitimately change the complete event after fees.
    # Follow only their existing, event-bound audit edges; unaudited drift still fails.
    fx_edges = []
    if audited_hashes and current_hash not in audited_hashes:
        for table in ("cash_conversion_backfill_audit", "cash_conversion_correction_audit"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                fx_edges.extend(conn.execute(
                    f"SELECT previous_event_sha256, new_event_sha256 FROM {table} "
                    "WHERE event_kind='trade_event' AND event_id=?", (event.event_id,),
                ))
        while additions := {after for before, after in fx_edges if before in audited_hashes} - audited_hashes:
            audited_hashes.update(additions)
    if current_hash not in audited_hashes:
        return event
    raw = dict(event.raw_payload or {})
    stored_raw = existing.get("raw_payload") or {}
    for key in ("stock_settlement", "stock_settlement_source"):
        incoming, stored = raw.get(key), stored_raw.get(key)
        if not isinstance(incoming, dict) or not isinstance(stored, dict):
            continue
        provenance = incoming.get("fee_provenance") or {}
        if provenance.get("basis", "missing") not in {"missing", "estimated"}:
            continue
        if not provenance and any(to_decimal(incoming.get(k) or 0, field_name=k) != 0 for k in ("fees", "fee")):
            continue
        updated = dict(incoming)
        for field in ("fees", "fee", "fee_provenance"):
            if field in stored:
                updated[field] = stored[field]
            else:
                updated.pop(field, None)
        raw[key] = updated
    # Existing replay handling already preserves the complete frozen conversion map.
    return _event_with_existing_cash_conversions(replace(event, raw_payload=raw), existing)


def _event_with_existing_fee_evidence(event: TradeEvent, existing: dict[str, Any]) -> TradeEvent:
    existing_payload = existing.get("raw_payload")
    if not isinstance(existing_payload, dict):
        return event
    incoming_payload = dict(event.raw_payload or {})
    if "fee_provenance" in incoming_payload or quantize_money(event.fees) != 0:
        stored_provenance = existing_payload.get("fee_provenance")
        if "cash_conversions" not in incoming_payload and isinstance(
            existing_payload.get("cash_conversions"), dict
        ):
            incoming_payload["cash_conversions"] = dict(existing_payload["cash_conversions"])
            event = replace(event, raw_payload=incoming_payload)
        incoming = encode_trade_event_for_storage(event).event_json
        stored = encode_trade_event_for_storage(existing).event_json
        if incoming == stored:
            return event
        if (
            isinstance(stored_provenance, dict)
            and stored_provenance.get("basis") == "missing"
            and stored_provenance.get("reason") == "actual_fee_evidence_not_admitted"
        ):
            stored_event = _canonical_storage_event(existing)
            expected_event = _freeze_new_event_fee(event, frozen_at_ms=0)
            if _frozen_fee_evidence_matches(
                expected_event=expected_event,
                stored_event=stored_event,
                incoming_provenance=incoming_payload.get("fee_provenance"),
                incoming_raw=incoming_payload,
                stored_raw=existing_payload,
                incoming_fees=event.fees,
            ):
                rewritten_payload = dict(incoming_payload)
                rewritten_payload["fee_provenance"] = dict(stored_provenance)
                rewritten = replace(
                    event,
                    fees=float(existing.get("fees") or 0.0),
                    raw_payload=rewritten_payload,
                )
                if encode_trade_event_for_storage(rewritten).event_json == stored:
                    return rewritten
        incoming_provenance = incoming_payload.get("fee_provenance")
        if (
            isinstance(incoming_provenance, Mapping)
            and str(incoming_provenance.get("basis") or "").strip().lower() == "actual"
            and isinstance(stored_provenance, dict)
            and stored_provenance.get("basis") == "actual"
            and isinstance(stored_provenance.get("reason"), str)
            and type(stored_provenance.get("frozen_at_ms")) is int
        ):
            resolution = _incoming_fee_resolution(event)
            if resolution["status"] == "actual":
                candidate = _event_with_actual_fee(
                    event,
                    amount=resolution["amount"],
                    source=str(resolution["source"]),
                    frozen_at_ms=stored_provenance["frozen_at_ms"],
                    reason=stored_provenance["reason"],
                )
                candidate_payload = dict(candidate.raw_payload)
                candidate_provenance = dict(candidate_payload["fee_provenance"])
                # Recover omitted writer metadata without hiding explicit contradictions.
                for key in ("reason", "frozen_at_ms"):
                    if key in incoming_provenance:
                        candidate_provenance[key] = incoming_provenance[key]
                candidate_payload["fee_provenance"] = candidate_provenance
                candidate = replace(candidate, raw_payload=candidate_payload)
                if encode_trade_event_for_storage(candidate).event_json == stored:
                    return candidate
        raise ValueError(f"trade event fee evidence conflict for event_id={event.event_id}")
    if "fee_provenance" in existing_payload:
        incoming_payload["fee_provenance"] = dict(existing_payload["fee_provenance"])
    return replace(event, fees=float(existing.get("fees") or 0.0), raw_payload=incoming_payload)

def _event_with_existing_cash_conversions(event: TradeEvent, existing: dict[str, Any]) -> TradeEvent:
    existing_raw_payload = existing.get("raw_payload")
    if not isinstance(existing_raw_payload, dict):
        return event
    conversions = existing_raw_payload.get("cash_conversions")
    if not isinstance(conversions, dict):
        return event
    raw_payload = dict(event.raw_payload or {})
    raw_payload["cash_conversions"] = dict(conversions)
    return replace(event, raw_payload=raw_payload)


_HISTORICAL_COMBO_FIELD_KEYS = (
    "strategy",
    "leg_role",
    "strategy_group_id",
    "structure_mode",
    "expiry_structure",
    "pair_intent_id",
    "yield_enhancement_mode",
)
_HISTORICAL_COMBO_RESTORE_KEYS = (
    *_HISTORICAL_COMBO_FIELD_KEYS,
    *_RETIRED_COMBO_SNAPSHOT_KEYS,
)


def _historical_combo_field_matches(key: str, incoming_val: Any, existing_val: Any) -> bool:
    if key == "strategy":
        existing_group = canonical_retired_combo_strategy_group(existing_val)
        incoming_group = canonical_retired_combo_strategy_group(incoming_val)
        if existing_group is not None or incoming_group is not None:
            return existing_group == incoming_group
        return incoming_val == existing_val
    if key in {"leg_role", "structure_mode", "expiry_structure", "yield_enhancement_mode"}:
        if isinstance(incoming_val, str) and isinstance(existing_val, str):
            return incoming_val.strip().lower() == existing_val.strip().lower()
        return incoming_val == existing_val
    if isinstance(incoming_val, str) and isinstance(existing_val, str):
        return incoming_val.strip() == existing_val.strip()
    return incoming_val == existing_val


def _incoming_retired_combo_conflicts_with_existing(
    incoming_raw: Mapping[str, Any],
    existing_raw: Mapping[str, Any],
) -> bool:
    for key in _HISTORICAL_COMBO_FIELD_KEYS:
        if key in incoming_raw:
            if key not in existing_raw:
                return True
            if not _historical_combo_field_matches(key, incoming_raw[key], existing_raw[key]):
                return True
    for snap_key in _RETIRED_COMBO_SNAPSHOT_KEYS:
        if snap_key not in incoming_raw:
            continue
        incoming_snap = incoming_raw[snap_key]
        existing_snap = existing_raw.get(snap_key)
        if isinstance(incoming_snap, Mapping):
            if not isinstance(existing_snap, Mapping):
                if incoming_snap:
                    return True
            else:
                for key in _HISTORICAL_COMBO_FIELD_KEYS:
                    if key in incoming_snap:
                        if key not in existing_snap:
                            return True
                        if not _historical_combo_field_matches(
                            key,
                            incoming_snap[key],
                            existing_snap[key],
                        ):
                            return True
        elif incoming_snap != existing_snap:
            return True
    return False


def _event_with_existing_historical_combo_attribution(
    event: TradeEvent,
    existing: dict[str, Any],
    *,
    incoming_raw_input: Mapping[str, Any] | None = None,
) -> TradeEvent:
    """Preserve already-stored historical combo_yield attribution on idempotent open replay."""
    if event.event_type != "open":
        return event
    existing_raw = existing.get("raw_payload")
    if not isinstance(existing_raw, dict) or not payload_has_retired_combo_attribution(existing_raw):
        return event
    raw_input = incoming_raw_input
    if raw_input is None:
        ctx_map = _INCOMING_NORMALIZED_RAW_PAYLOADS.get()
        if ctx_map is not None:
            raw_input = ctx_map.get(event.event_id)
    if isinstance(raw_input, Mapping) and _incoming_retired_combo_conflicts_with_existing(
        raw_input,
        existing_raw,
    ):
        return event
    stripped_existing_raw = strip_retired_combo_yield_attribution(existing_raw)
    raw_payload = dict(event.raw_payload or {})
    changed_keys = [
        key
        for key in _HISTORICAL_COMBO_RESTORE_KEYS
        if key in existing_raw
        and (
            key not in stripped_existing_raw
            or stripped_existing_raw[key] != existing_raw[key]
        )
    ]
    if not changed_keys:
        return event
    for key in changed_keys:
        if key in stripped_existing_raw:
            if key not in raw_payload or raw_payload[key] != stripped_existing_raw[key]:
                return event
        elif key in raw_payload:
            return event
    for key in changed_keys:
        raw_payload[key] = copy.deepcopy(existing_raw[key])
    return replace(event, raw_payload=raw_payload)


def _event_with_existing_audited_trade_time_correction(
    event: TradeEvent,
    existing: Mapping[str, Any],
) -> TradeEvent:
    """Normalize verified controlled trade-time correction differences on historical open replay."""
    if event.event_type != "open":
        return event
    existing_raw = existing.get("raw_payload")
    if not isinstance(existing_raw, dict):
        return event
    if "trade_time_correction_provenance" not in existing_raw:
        return event
    stored_event = _canonical_storage_event(existing)
    if stored_event.event_type != "open":
        return event
    incoming_time_ms = int(event.event_time_ms)
    stored_time_ms = int(stored_event.event_time_ms)
    if incoming_time_ms == stored_time_ms:
        return event
    if not _has_valid_audited_trade_time_correction(
        stored_event,
        existing_raw,
        expected_before_ms=incoming_time_ms,
        expected_after_ms=stored_time_ms,
        outer_broker=normalize_broker(stored_event.contract_key.broker),
        outer_event_type=str(stored_event.event_type or "").strip().lower(),
        outer_contracts=_safe_finite_decimal(stored_event.contracts),
    ):
        return event
    raw_payload = dict(event.raw_payload or {})
    if "trade_time_correction_provenance" in raw_payload:
        if raw_payload["trade_time_correction_provenance"] != existing_raw["trade_time_correction_provenance"]:
            return event
    else:
        raw_payload["trade_time_correction_provenance"] = copy.deepcopy(
            existing_raw["trade_time_correction_provenance"]
        )
    if "opend_order_evidence" in existing_raw:
        if "opend_order_evidence" in raw_payload:
            if raw_payload["opend_order_evidence"] != existing_raw["opend_order_evidence"]:
                return event
        else:
            raw_payload["opend_order_evidence"] = copy.deepcopy(
                existing_raw["opend_order_evidence"]
            )
    if (
        "trade_time_ms" in raw_payload
        and "trade_time_ms" in existing_raw
        and raw_payload["trade_time_ms"] != existing_raw["trade_time_ms"]
    ):
        try:
            if (
                int(raw_payload["trade_time_ms"]) == incoming_time_ms
                and int(existing_raw["trade_time_ms"]) == stored_time_ms
            ):
                raw_payload["trade_time_ms"] = existing_raw["trade_time_ms"]
        except (TypeError, ValueError):
            return event
    if (
        "occurred_at_utc" in raw_payload
        and "occurred_at_utc" in existing_raw
        and raw_payload["occurred_at_utc"] != existing_raw["occurred_at_utc"]
    ):
        try:
            if (
                execution_instant_milliseconds(raw_payload["occurred_at_utc"]) == incoming_time_ms
                and execution_instant_milliseconds(existing_raw["occurred_at_utc"]) == stored_time_ms
            ):
                raw_payload["occurred_at_utc"] = existing_raw["occurred_at_utc"]
        except ValueError:
            return event
    return replace(event, event_time_ms=stored_time_ms, raw_payload=raw_payload)


def _safe_finite_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if dec.is_finite() else None


def _event_physical_account_ids(
    *,
    broker: Any,
    raw_payload: Mapping[str, Any] | None,
    ref_map: Mapping[str, Any] | None = None,
    event_id: Any = "",
    futu_account_id: Any = "",
    internal_accounts: Sequence[Any] = (),
    extra_raw_payload: Mapping[str, Any] | None = None,
) -> set[str]:
    """Collect the complete physical broker account ID set using the shared Futu/non-Futu rules."""
    if is_invalid_physical_account_value(futu_account_id):
        raise ValueError("trade_execution_identity_conflict")
    if raw_has_invalid_account_reference_value(raw_payload, broker=broker, ref_map=ref_map):
        raise ValueError("trade_execution_identity_conflict")
    if isinstance(extra_raw_payload, Mapping) and raw_has_invalid_account_reference_value(
        extra_raw_payload,
        broker=broker,
        ref_map=ref_map,
    ):
        raise ValueError("trade_execution_identity_conflict")
    ids: set[str] = set()
    if normalize_broker(broker) == "富途":
        ids.update(
            futu_physical_account_ids_from_raw(
                raw_payload,
                ref_map=ref_map,
                event_id=event_id,
                internal_accounts=internal_accounts,
                include_event_id=True,
            )
        )
        if isinstance(extra_raw_payload, Mapping):
            ids.update(
                futu_physical_account_ids_from_raw(
                    extra_raw_payload,
                    ref_map=ref_map,
                    event_id="",
                    internal_accounts=internal_accounts,
                    include_event_id=False,
                )
            )
    else:
        raw_map = raw_payload if isinstance(raw_payload, Mapping) else {}
        ref = ref_map if isinstance(ref_map, Mapping) else {}
        extra = extra_raw_payload if isinstance(extra_raw_payload, Mapping) else {}
        ref_maps = [
            *broker_account_ref_maps_from_raw(raw_map, ref_map=ref),
            *broker_account_ref_maps_from_raw(extra),
        ]
        for val in (
            *(item.get("external_account_id") for item in ref_maps),
            raw_map.get("external_account_id"),
            raw_map.get("futu_account_id"),
            extra.get("external_account_id"),
            extra.get("futu_account_id"),
        ):
            if val is None or val == "":
                continue
            if is_invalid_physical_account_value(val):
                raise ValueError("trade_execution_identity_conflict")
            text = str(val).strip()
            if text:
                ids.add(text)
    explicit_futu = str(futu_account_id).strip() if futu_account_id not in (None, "") else ""
    if explicit_futu:
        ids.add(explicit_futu)
    return ids


def _assert_synonymous_broker_account_refs_match(
    execution_ref: Mapping[str, Any],
    *raw_payloads: Mapping[str, Any] | None,
    declared_account_labels: Sequence[Any] = (),
) -> None:
    """Reject contradictions across top-level and nested broker_account_ref declarations."""
    exec_broker = normalize_broker(execution_ref.get("broker_id"))
    exec_physical = str(execution_ref.get("external_account_id") or "").strip()
    exec_env = str(execution_ref.get("environment") or "").strip().upper()
    exec_label = str(execution_ref.get("account_label") or "").strip().lower()
    exec_broker_account_id = str(execution_ref.get("broker_account_id") or "").strip()

    labels: set[str] = set()
    for val in (exec_label, *declared_account_labels):
        if is_invalid_physical_account_value(val):
            raise ValueError("trade_execution_identity_conflict")
        if val is not None:
            text = str(val).strip().lower()
            if text:
                labels.add(text)
    for payload in raw_payloads:
        if not isinstance(payload, Mapping):
            continue
        if has_malformed_top_level_broker_account_ref(payload):
            raise ValueError("trade_execution_identity_conflict")
        raw_nested_exec = payload.get("execution_input")
        if raw_nested_exec not in (None, {}) and not isinstance(raw_nested_exec, Mapping):
            raise ValueError("trade_execution_identity_conflict")
        if raw_has_invalid_account_reference_value(payload, broker=exec_broker):
            raise ValueError("trade_execution_identity_conflict")
        for top_broker_val in (payload.get("broker_id"), payload.get("broker")):
            top_broker = normalize_broker(top_broker_val)
            if top_broker and exec_broker and top_broker != exec_broker:
                raise ValueError("trade_execution_identity_conflict")
        for top_env_val in (payload.get("environment"), payload.get("trd_env")):
            top_env = str(top_env_val or "").strip().upper()
            if top_env and exec_env and top_env != exec_env:
                raise ValueError("trade_execution_identity_conflict")
        raw_broker_account_id = str(payload.get("broker_account_id") or "").strip()
        if raw_broker_account_id and exec_broker_account_id and raw_broker_account_id != exec_broker_account_id:
            raise ValueError("trade_execution_identity_conflict")
        for label_val in (payload.get("internal_account"), payload.get("account_label")):
            label_text = str(label_val or "").strip().lower()
            if label_text:
                labels.add(label_text)
        raw_account = str(payload.get("account") or "").strip()
        if raw_account and not is_futu_physical_account_alias(
            broker=exec_broker,
            raw_account=raw_account,
            physical_account_id=exec_physical,
        ):
            if not (exec_broker == "富途" and raw_account.isdigit()):
                labels.add(raw_account.lower())
        for ref in broker_account_ref_maps_from_raw(payload):
            raw_ext = ref.get("external_account_id")
            if is_invalid_physical_account_value(raw_ext):
                raise ValueError("trade_execution_identity_conflict")
            ext_text = str(raw_ext).strip() if raw_ext is not None else ""
            if ext_text and exec_physical and ext_text != exec_physical:
                raise ValueError("trade_execution_identity_conflict")
            ref_broker = normalize_broker(ref.get("broker_id"))
            if ref_broker and exec_broker and ref_broker != exec_broker:
                raise ValueError("trade_execution_identity_conflict")
            ref_env = str(ref.get("environment") or "").strip().upper()
            if ref_env and exec_env and ref_env != exec_env:
                raise ValueError("trade_execution_identity_conflict")
            ref_broker_account_id = str(ref.get("broker_account_id") or "").strip()
            if ref_broker_account_id and exec_broker_account_id and ref_broker_account_id != exec_broker_account_id:
                raise ValueError("trade_execution_identity_conflict")
            ref_label = str(ref.get("account_label") or "").strip().lower()
            if ref_label:
                labels.add(ref_label)
    if len(labels) > 1:
        raise ValueError("trade_execution_identity_conflict")


def _assert_outer_event_matches_execution(
    event: Any,
    execution: Mapping[str, Any],
    *,
    persisted: bool = False,
    trusted_symbol_aliases: Mapping[str, str] | None = None,
) -> None:
    """Ensure outer event economic fields agree with embedded execution_input (and split allocations)."""
    normalized = (
        normalize_persisted_execution_input(execution)
        if persisted
        else normalize_execution_input(execution)
    )
    errors = list(normalized["errors"])
    errors.extend(execution.get("errors") or [])
    if errors:
        raise ValueError(f"trade_execution_input_invalid:{','.join(dict.fromkeys(errors))}")
    raw_payload = dict(getattr(event, "raw_payload", {}) or {})
    if isinstance(event, TradeEvent):
        ck = event.contract_key
        outer_broker = normalize_broker(ck.broker)
        outer_account = str(ck.account or "").strip().lower()
        outer_symbol = canonical_contract_symbol(ck.underlying_symbol)
        outer_option_type = str(ck.option_type or "").strip().lower()
        outer_strike = _safe_finite_decimal(ck.strike)
        outer_expiration = normalize_contract_expiration(ck.expiration_ymd)
        outer_asset_type = normalize_asset_type(event.asset_type) or "option"
        outer_event_type = str(event.event_type or "").strip().lower()
        outer_time_ms = event.event_time_ms
    else:
        outer_broker = normalize_broker(getattr(event, "broker", None))
        outer_account = str(
            getattr(event, "account", None) or getattr(event, "internal_account", None) or ""
        ).strip().lower()
        outer_symbol = canonical_contract_symbol(getattr(event, "symbol", "") or "")
        outer_option_type = str(getattr(event, "option_type", "") or "").strip().lower()
        outer_strike = _safe_finite_decimal(getattr(event, "strike", None))
        outer_expiration = normalize_contract_expiration(getattr(event, "expiration_ymd", None))
        outer_asset_type = normalize_asset_type(getattr(event, "asset_type", None)) or "option"
        outer_event_type = _event_type_from_position_effect(
            normalize_position_effect(getattr(event, "position_effect", None)) or "",
            raw_payload=raw_payload,
        )
        outer_time_ms = getattr(event, "trade_time_ms", None)
        if outer_time_ms in (None, ""):
            outer_time_ms = getattr(event, "event_time_ms", None)
    outer_price = _safe_finite_decimal(getattr(event, "price", None))
    outer_contracts = _safe_finite_decimal(getattr(event, "contracts", None))
    outer_currency = normalize_currency(getattr(event, "currency", None))
    outer_side = normalize_trade_side(raw_payload.get("side") or getattr(event, "side", None))
    outer_multiplier = _safe_finite_decimal(getattr(event, "multiplier", None))
    outer_effect = (
        "close"
        if outer_event_type in {"close", "expire_close", "assignment", "exercise"}
        else outer_event_type
    )

    exec_price = _safe_finite_decimal(normalized.get("price"))
    exec_quantity = _safe_finite_decimal(normalized.get("quantity"))
    exec_currency = normalize_currency(normalized.get("currency"))
    exec_side = normalize_trade_side(normalized.get("side"))
    exec_effect = normalize_position_effect(normalized.get("position_effect"))
    instrument = normalized.get("instrument_ref") or {}
    exec_asset_type = normalize_asset_type(instrument.get("asset_type")) or "option"
    exec_symbol = canonical_contract_symbol(instrument.get("symbol") or "")
    account_ref = normalized.get("broker_account_ref") or {}
    exec_broker = normalize_broker(account_ref.get("broker_id"))
    exec_physical = str(account_ref.get("external_account_id") or "").strip()
    exec_env = str(account_ref.get("environment") or "").strip().upper()
    exec_account_label = str(account_ref.get("account_label") or "").strip().lower()
    exec_order_id = str(normalized.get("external_order_id") or "").strip()
    exec_order_ns = str(normalized.get("external_order_namespace") or "").strip()
    exec_time_ms = execution_instant_milliseconds(normalized.get("occurred_at_utc"))

    # Reconcile outer physical account, environment, ledger account, order identity, and execution time.
    _assert_synonymous_broker_account_refs_match(
        account_ref,
        raw_payload,
        declared_account_labels=(
            outer_account,
            raw_payload.get("internal_account"),
            raw_payload.get("account_label"),
        ),
    )
    incoming_physical_ids = _event_physical_account_ids(
        broker=exec_broker or outer_broker,
        raw_payload=raw_payload,
        ref_map=account_ref,
        event_id=getattr(event, "event_id", ""),
        futu_account_id=getattr(event, "futu_account_id", None),
        internal_accounts=(
            outer_account,
            raw_payload.get("internal_account"),
            raw_payload.get("account_label"),
            exec_account_label,
        ),
    )
    if len(incoming_physical_ids) > 1 or (
        exec_physical and any(pid != exec_physical for pid in incoming_physical_ids)
    ):
        raise ValueError("trade_execution_identity_conflict")

    for env_val in (
        raw_payload.get("environment"),
        raw_payload.get("trd_env"),
        *(ref.get("environment") for ref in broker_account_ref_maps_from_raw(raw_payload)),
    ):
        env_text = str(env_val or "").strip().upper()
        if env_text and exec_env and env_text != exec_env:
            raise ValueError("trade_execution_identity_conflict")

    raw_account = str(raw_payload.get("account") or "").strip()
    is_futu_alias = is_futu_physical_account_alias(
        broker=exec_broker,
        raw_account=raw_account,
        physical_account_id=exec_physical,
    )
    declared_accounts = {
        text
        for val in (
            outer_account,
            raw_payload.get("internal_account"),
            raw_payload.get("account_label"),
            None if is_futu_alias else raw_account,
            exec_account_label,
            *(ref.get("account_label") for ref in broker_account_ref_maps_from_raw(raw_payload)),
        )
        for text in [str(val or "").strip().lower()]
        if text
    }
    if len(declared_accounts) > 1:
        raise ValueError("trade_execution_identity_conflict")

    raw_order_ns = str(raw_payload.get("external_order_namespace") or "").strip()
    if raw_order_ns and raw_order_ns != exec_order_ns:
        raise ValueError("trade_execution_identity_conflict")

    raw_ext_order_id = str(raw_payload.get("external_order_id") or "").strip()
    outer_order_by_ns, outer_order_conflict = stored_order_identities_by_namespace(
        {
            "order_id": getattr(event, "order_id", None),
            "raw_payload": raw_payload,
            "execution_input": normalized,
        }
    )
    if outer_order_conflict:
        raise ValueError("trade_execution_economic_conflict")
    if exec_order_ns and any(ns != exec_order_ns and vals for ns, vals in outer_order_by_ns.items()):
        raise ValueError("trade_execution_identity_conflict")
    if exec_order_id:
        eff_exec_order_ns = exec_order_ns or "futu.order"
        if any(val != exec_order_id for val in outer_order_by_ns.get(eff_exec_order_ns, set())):
            raise ValueError("trade_execution_economic_conflict")
    else:
        non_empty_outer_order_ns = [vals for vals in outer_order_by_ns.values() if vals]
        if raw_ext_order_id or len(non_empty_outer_order_ns) > 1 or any(len(vals) > 1 for vals in non_empty_outer_order_ns):
            raise ValueError("trade_execution_economic_conflict")

    if exec_time_ms is not None:
        if outer_time_ms in (None, ""):
            raise ValueError("trade_execution_economic_conflict")
        try:
            outer_time_int = int(outer_time_ms)
        except (TypeError, ValueError):
            raise ValueError("trade_execution_economic_conflict") from None
        if outer_time_int != int(exec_time_ms):
            audited_time_correction = False
            if persisted:
                audited_time_correction = _has_valid_audited_trade_time_correction(
                    event,
                    raw_payload,
                    expected_before_ms=int(exec_time_ms),
                    expected_after_ms=outer_time_int,
                    outer_broker=outer_broker,
                    outer_event_type=outer_event_type,
                    outer_contracts=outer_contracts,
                )
            if not audited_time_correction:
                raise ValueError("trade_execution_economic_conflict")

    if outer_price is None or exec_price is None or outer_price != exec_price:
        raise ValueError("trade_execution_economic_conflict")
    if outer_contracts is None or exec_quantity is None or outer_contracts <= 0:
        raise ValueError("trade_execution_economic_conflict")

    completion = raw_payload.get("broker_deal_completion")
    if isinstance(completion, Mapping) and completion:
        if not _is_legal_split_quantity_allocation(
            raw_payload,
            expected_qty=str(exec_quantity),
            allocated_qty=str(outer_contracts),
            asset_type=exec_asset_type,
        ):
            raise ValueError("trade_execution_economic_conflict")
    elif outer_contracts != exec_quantity:
        raise ValueError("trade_execution_economic_conflict")

    effective_trusted_aliases = trusted_symbol_aliases
    if effective_trusted_aliases is None:
        ctx_aliases = _INCOMING_TRUSTED_SYMBOL_ALIASES.get()
        if isinstance(ctx_aliases, Mapping):
            event_id_key = str(getattr(event, "event_id", "") or "")
            if event_id_key and isinstance(ctx_aliases.get(event_id_key), Mapping):
                effective_trusted_aliases = ctx_aliases[event_id_key]
    if effective_trusted_aliases is None:
        scoped_aliases = _TRUSTED_CALLER_SYMBOL_ALIASES.get()
        if isinstance(scoped_aliases, Mapping) and scoped_aliases:
            effective_trusted_aliases = scoped_aliases
    if outer_asset_type != exec_asset_type:
        raise ValueError("trade_execution_economic_conflict")
    if exec_broker and outer_broker and outer_broker != exec_broker:
        raise ValueError("trade_execution_economic_conflict")
    if exec_symbol and outer_symbol != exec_symbol:
        persisted_alias_match = False
        if persisted and effective_trusted_aliases:
            inst_market = str(instrument.get("market") or "").strip().upper()
            outer_ident = resolve_symbol_identity(outer_symbol, symbol_aliases=effective_trusted_aliases)
            exec_ident = resolve_symbol_identity(exec_symbol, symbol_aliases=effective_trusted_aliases)
            if (
                outer_ident is not None
                and exec_ident is not None
                and outer_ident.canonical == exec_ident.canonical
                and (not inst_market or (outer_ident.market == inst_market and exec_ident.market == inst_market))
            ):
                persisted_alias_match = True
        if not persisted_alias_match:
            raise ValueError("trade_execution_economic_conflict")
    if exec_currency and outer_currency and outer_currency != exec_currency:
        raise ValueError("trade_execution_economic_conflict")
    if exec_side and outer_side and outer_side != exec_side:
        raise ValueError("trade_execution_economic_conflict")
    if exec_effect and outer_effect in {"open", "close"} and outer_effect != exec_effect:
        raise ValueError("trade_execution_economic_conflict")
    if exec_asset_type == "option":
        exec_option_type = str(instrument.get("option_type") or "").strip().lower()
        exec_strike = _safe_finite_decimal(instrument.get("strike"))
        exec_expiration = normalize_contract_expiration(instrument.get("expiration_ymd"))
        exec_multiplier = _safe_finite_decimal(instrument.get("multiplier"))
        if exec_option_type and outer_option_type != exec_option_type:
            raise ValueError("trade_execution_economic_conflict")
        if exec_strike is None or outer_strike is None or outer_strike != exec_strike:
            raise ValueError("trade_execution_economic_conflict")
        if exec_expiration and outer_expiration != exec_expiration:
            raise ValueError("trade_execution_economic_conflict")
        if (
            exec_multiplier is not None
            and outer_multiplier is not None
            and outer_multiplier != exec_multiplier
        ):
            raise ValueError("trade_execution_economic_conflict")
    _assert_top_level_standard_execution_matches(
        raw_payload,
        normalized,
        outer_effect=outer_effect,
        persisted=bool(persisted),
        trusted_symbol_aliases=effective_trusted_aliases,
    )


_OPEND_TRADE_TIME_CORRECTION_SCHEMA = "opend_trade_time_correction.v1"
_OPEND_ORDER_EVIDENCE_SCHEMA = "opend_order_evidence.v1"
_VALID_OPEND_EVIDENCE_CLASSIFICATIONS = frozenset(
    {"single_order", "contract_lineage", "multi_order_aggregate", "opend_price_override"}
)


def _is_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value)


def _expected_opend_trade_time_correction_id(event_id: str, before_ms: int, after_ms: int) -> str:
    digest = hashlib.sha256(
        "\x1f".join((event_id, str(before_ms), str(after_ms))).encode("utf-8")
    ).hexdigest()[:24]
    return f"opend_trade_time_correction_{digest}"


def _has_valid_audited_trade_time_correction(
    event: Any,
    raw_payload: Mapping[str, Any],
    *,
    expected_before_ms: int,
    expected_after_ms: int,
    outer_broker: str,
    outer_event_type: str,
    outer_contracts: Decimal | None,
) -> bool:
    """Verify strict controlled trade_time_correction_provenance and linked authoritative evidence."""
    time_prov = raw_payload.get("trade_time_correction_provenance")
    if not isinstance(time_prov, Mapping):
        return False
    before_ms = time_prov.get("before_trade_time_ms")
    after_ms = time_prov.get("after_trade_time_ms")
    if (
        type(before_ms) is not int
        or type(after_ms) is not int
        or before_ms != expected_before_ms
        or after_ms != expected_after_ms
        or before_ms == after_ms
    ):
        return False
    if not str(time_prov.get("reason") or "").strip():
        return False
    if type(time_prov.get("corrected_at_ms")) is not int or time_prov["corrected_at_ms"] <= 0:
        return False
    if not _is_sha256_hex(time_prov.get("expected_before_sha256")):
        return False
    schema_version = str(time_prov.get("schema_version") or "").strip()
    if schema_version == _OPEND_TRADE_TIME_CORRECTION_SCHEMA:
        if normalize_broker(outer_broker) != "富途" or outer_event_type != "open":
            return False
        if str(time_prov.get("provider") or "").strip().lower() != "opend":
            return False
        if str(time_prov.get("source") or "").strip() != "manual_trade_event_repair":
            return False
        if str(time_prov.get("evidence_schema_version") or "").strip() != _OPEND_ORDER_EVIDENCE_SCHEMA:
            return False
        event_id = str(getattr(event, "event_id", "") or "").strip()
        if not event_id or time_prov.get("correction_id") != _expected_opend_trade_time_correction_id(
            event_id, expected_before_ms, expected_after_ms
        ):
            return False
        contract_key = getattr(event, "contract_key", None)
        internal_account = str(
            getattr(contract_key, "account", "")
            or (contract_key.get("account") if isinstance(contract_key, Mapping) else "")
            or raw_payload.get("internal_account")
            or ""
        ).strip().lower()
        try:
            require_event_physical = opend_trade_time_evidence_requires_event_physical_account(
                event_source=getattr(event, "source", None),
                raw_payload=raw_payload,
            )
            evidence_time_ms, order_ids, order_identities, observed_at_ms = (
                validate_opend_trade_time_evidence_details(
                    event_id=event_id,
                    raw_payload=raw_payload,
                    expected_contracts=outer_contracts,
                    internal_account=internal_account,
                    require_event_physical_account=require_event_physical,
                )
            )
        except ValueError:
            return False
        if evidence_time_ms != expected_after_ms:
            return False
        if time_prov.get("evidence_order_ids") != order_ids:
            return False
        if "evidence_order_identities" in time_prov:
            if time_prov.get("evidence_order_identities") != order_identities:
                return False
        elif len(order_ids) != len(set(order_ids)):
            return False
        if time_prov.get("evidence_observed_at_ms") != observed_at_ms:
            return False
        return True
    return False


_ALL_INCOMING_FEE_PAYLOAD_KEYS = (
    "fee_provenance",
    *_ACTUAL_FEE_TOTAL_KEYS,
    *_ACTUAL_FEE_COMPONENT_KEYS,
    *_ACTUAL_FEE_RAW_SOURCE_KEYS,
)


def _order_identity_was_enriched_after_freeze(stored_payload: Mapping[str, Any]) -> bool:
    """Return True when audit provenance proves order_id was absent at initial fee freeze."""
    stored_order_id = str(stored_payload.get("order_id") or "").strip()
    if not stored_order_id:
        return False
    enrichments = stored_payload.get("execution_order_identity_enrichments")
    if isinstance(enrichments, Sequence) and not isinstance(enrichments, (str, bytes)):
        for entry in enrichments:
            if not isinstance(entry, Mapping):
                continue
            changes = entry.get("changes")
            if isinstance(changes, Mapping):
                order_change = changes.get("order_id")
                if (
                    isinstance(order_change, Mapping)
                    and not str(order_change.get("before") or "").strip()
                    and str(order_change.get("after") or "").strip() == stored_order_id
                ):
                    return True
    manual_prov = stored_payload.get("order_identity_provenance")
    if isinstance(manual_prov, Mapping):
        before_identity = manual_prov.get("before_identity")
        if (
            isinstance(before_identity, Mapping)
            and not str(before_identity.get("order_id") or "").strip()
        ):
            return True
    return False


def _replay_should_strip_enriched_order_context(stored_payload: Mapping[str, Any]) -> bool:
    stored_prov = stored_payload.get("fee_provenance")
    return bool(
        isinstance(stored_prov, Mapping)
        and str(stored_prov.get("basis") or "").strip().lower() == "missing"
        and str(stored_prov.get("reason") or "").strip() == "actual_fee_evidence_not_admitted"
        and _order_identity_was_enriched_after_freeze(stored_payload)
    )


def _with_incoming_fee_inputs(
    target: TradeEvent,
    source: TradeEvent,
    *,
    preserve_stored_order_context: bool,
    strip_enriched_order_context: bool = False,
) -> TradeEvent:
    """Apply source's fee inputs onto a stored leg for canonical first-write fee replay."""
    payload = dict(target.raw_payload or {})
    source_payload = source.raw_payload or {}
    for key in _ALL_INCOMING_FEE_PAYLOAD_KEYS:
        payload.pop(key, None)
    for key in _ALL_INCOMING_FEE_PAYLOAD_KEYS:
        if key in source_payload:
            payload[key] = copy.deepcopy(source_payload[key])
    if strip_enriched_order_context:
        payload.pop("order_id", None)
    elif not preserve_stored_order_context and source_payload.get("order_id") not in (None, ""):
        payload["order_id"] = source_payload["order_id"]
    return replace(target, fees=source.fees, raw_payload=payload)


def _frozen_fee_evidence_matches(
    *,
    expected_event: TradeEvent,
    stored_event: TradeEvent,
    incoming_provenance: Any,
    incoming_raw: Mapping[str, Any],
    stored_raw: Mapping[str, Any],
    incoming_fees: Any = None,
) -> bool:
    if quantize_money(expected_event.fees) != quantize_money(stored_event.fees):
        return False
    exp_prov = (expected_event.raw_payload or {}).get("fee_provenance")
    sto_prov = (stored_event.raw_payload or {}).get("fee_provenance")
    if exp_prov is None and sto_prov is None:
        return True
    if not isinstance(exp_prov, Mapping) or not isinstance(sto_prov, Mapping):
        return False
    exp_basis = str(exp_prov.get("basis") or "").strip().lower()
    sto_basis = str(sto_prov.get("basis") or "").strip().lower()
    if exp_basis != sto_basis:
        return False
    if exp_basis == "actual":
        exp_amt = _safe_finite_decimal(exp_prov.get("amount"))
        sto_amt = _safe_finite_decimal(sto_prov.get("amount"))
        if exp_amt is None or sto_amt is None or quantize_money(exp_amt) != quantize_money(sto_amt):
            return False
        if str(exp_prov.get("source") or "") != str(sto_prov.get("source") or ""):
            return False
        if isinstance(incoming_provenance, Mapping):
            for key in (
                "reason",
                "frozen_at_ms",
                "provider_observed_at_ms",
                "provider_batch_id",
                "fee_details_sha256",
            ):
                if key in incoming_provenance and incoming_provenance[key] != sto_prov.get(key):
                    return False
        return True
    if exp_basis == "missing":
        if (
            str(exp_prov.get("source") or "") != str(sto_prov.get("source") or "")
            or str(exp_prov.get("reason") or "") != str(sto_prov.get("reason") or "")
        ):
            return False
        inc_raw_cands, inc_raw_present, inc_raw_prob = _raw_actual_fee_candidates(incoming_raw)
        inc_top_amount, inc_top_prob = _optional_fee_amount(incoming_fees)
        has_extra_fee_facts = bool(
            inc_raw_present
            or inc_raw_prob is not None
            or inc_top_prob is not None
            or (inc_top_amount is not None and inc_top_amount != 0)
        )
        if (
            isinstance(incoming_provenance, Mapping)
            and str(incoming_provenance.get("basis") or "").strip().lower() == "missing"
        ):
            if dict(incoming_provenance) != dict(sto_prov):
                return False
            if not has_extra_fee_facts:
                return True
        exp_diag = exp_prov.get("candidate_diagnostics")
        sto_diag = sto_prov.get("candidate_diagnostics")
        if sto_diag is not None:
            return exp_diag == sto_diag
        incoming_explicit_actual = bool(
            exp_diag is not None
            or has_extra_fee_facts
            or (
                isinstance(incoming_provenance, Mapping)
                and str(incoming_provenance.get("basis") or "").strip().lower() == "actual"
            )
        )
        if incoming_explicit_actual:
            sto_raw_cands, sto_raw_present, sto_raw_prob = _raw_actual_fee_candidates(stored_raw)
            if not sto_raw_present or sto_raw_prob is not None:
                return False
            sto_raw_diag = [
                {"source": label, "amount": format(amount, "f")}
                for _priority, label, amount, _source in sorted(
                    sto_raw_cands,
                    key=lambda item: (item[1], item[2]),
                )
            ]
            return exp_diag == sto_raw_diag and (inc_raw_cands, inc_raw_present, inc_raw_prob) == (
                sto_raw_cands,
                sto_raw_present,
                sto_raw_prob,
            )
        return True
    if exp_basis == "estimated":
        exp_amt = _safe_finite_decimal(exp_prov.get("amount"))
        sto_amt = _safe_finite_decimal(sto_prov.get("amount"))
        if exp_amt is not None and sto_amt is not None and quantize_money(exp_amt) != quantize_money(sto_amt):
            return False
        if isinstance(incoming_provenance, Mapping):
            for key, value in incoming_provenance.items():
                if sto_prov.get(key) != value:
                    return False
        return True
    return dict(exp_prov) == dict(sto_prov)


def _assert_standard_execution_replay_fee_matches(
    incoming_event: Any,
    existing_rows: Sequence[Mapping[str, Any]],
    matching_rows: Sequence[Mapping[str, Any]],
) -> None:
    """Verify replay fee evidence by reusing the canonical first-write fee resolution and split allocation."""
    incoming_canonical = (
        incoming_event
        if isinstance(incoming_event, TradeEvent)
        else _canonical_storage_event(incoming_event)
    )
    incoming_payload = dict(incoming_canonical.raw_payload or {})
    incoming_provenance = incoming_payload.get("fee_provenance")
    _raw_candidates, raw_present, _raw_problem = _raw_actual_fee_candidates(incoming_payload)
    top_amount, top_problem = _optional_fee_amount(incoming_canonical.fees)
    top_present = top_problem is not None or (top_amount is not None and top_amount != 0)
    if "fee_provenance" not in incoming_payload and not raw_present and not top_present:
        return

    conflict_error = f"trade event fee evidence conflict for event_id={incoming_canonical.event_id}"

    # Allow exact canonical stored-row replay (e.g. replaying an already-frozen TradeEvent with no raw overrides).
    if (
        not raw_present
        and _raw_problem is None
        and top_problem is None
        and len(matching_rows) == 1
        and isinstance(incoming_provenance, Mapping)
    ):
        stored_single = matching_rows[0]
        stored_single_payload = (
            stored_single.get("raw_payload")
            if isinstance(stored_single.get("raw_payload"), Mapping)
            else {}
        )
        stored_single_prov = stored_single_payload.get("fee_provenance")
        stored_single_fees = _safe_finite_decimal(stored_single.get("fees") or 0) or Decimal(0)
        if (
            isinstance(stored_single_prov, Mapping)
            and dict(incoming_provenance) == dict(stored_single_prov)
            and quantize_money(incoming_canonical.fees) == quantize_money(stored_single_fees)
        ):
            return

    stored_group = [_canonical_storage_event(row) for row in existing_rows]
    if len(stored_group) == 1:
        stored_event = stored_group[0]
        stored_payload = stored_event.raw_payload or {}
        stored_prov = stored_payload.get("fee_provenance")
        frozen_at_ms = (
            stored_prov["frozen_at_ms"]
            if isinstance(stored_prov, Mapping) and type(stored_prov.get("frozen_at_ms")) is int
            else 0
        )
        preserve_order = not str(stored_payload.get("order_id") or "").strip()
        candidate = _with_incoming_fee_inputs(
            stored_event,
            incoming_canonical,
            preserve_stored_order_context=preserve_order,
            strip_enriched_order_context=_replay_should_strip_enriched_order_context(stored_payload),
        )
        expected_event = _freeze_new_event_fee(candidate, frozen_at_ms=frozen_at_ms)
        if not _frozen_fee_evidence_matches(
            expected_event=expected_event,
            stored_event=stored_event,
            incoming_provenance=incoming_provenance,
            incoming_raw=incoming_payload,
            stored_raw=stored_payload,
            incoming_fees=incoming_canonical.fees,
        ):
            raise ValueError(conflict_error)
        return

    first_prov = (stored_group[0].raw_payload or {}).get("fee_provenance")
    frozen_at_ms = (
        first_prov["frozen_at_ms"]
        if isinstance(first_prov, Mapping) and type(first_prov.get("frozen_at_ms")) is int
        else 0
    )
    candidate_group = [
        _with_incoming_fee_inputs(
            leg,
            incoming_canonical,
            preserve_stored_order_context=not str((leg.raw_payload or {}).get("order_id") or "").strip(),
            strip_enriched_order_context=_replay_should_strip_enriched_order_context(leg.raw_payload or {}),
        )
        for leg in stored_group
    ]
    expected_group = _freeze_source_deal_fee_group(candidate_group, frozen_at_ms=frozen_at_ms)
    for expected_leg, stored_leg in zip(expected_group, stored_group, strict=True):
        if not _frozen_fee_evidence_matches(
            expected_event=expected_leg,
            stored_event=stored_leg,
            incoming_provenance=incoming_provenance,
            incoming_raw=incoming_payload,
            stored_raw=stored_leg.raw_payload or {},
            incoming_fees=incoming_canonical.fees,
        ):
            raise ValueError(conflict_error)
    if all(
        isinstance((leg.raw_payload or {}).get("fee_provenance"), Mapping)
        and str((leg.raw_payload or {})["fee_provenance"].get("basis") or "").strip().lower() == "actual"
        for leg in expected_group
    ):
        resolution = _incoming_fee_resolution(candidate_group[0])
        if resolution["status"] != "actual":
            raise ValueError(conflict_error)
        stored_total = sum((quantize_money(leg.fees) for leg in stored_group), Decimal(0))
        if quantize_money(stored_total) != quantize_money(resolution["amount"]):
            raise ValueError(conflict_error)


def _execution_needs_order_identity_enrichment(
    rows: Sequence[Mapping[str, Any]],
    execution: Mapping[str, Any],
) -> bool:
    order_id = execution.get("external_order_id")
    namespace = execution.get("external_order_namespace")
    if not order_id or not namespace:
        return False
    for row in rows:
        raw = row.get("raw_payload") if isinstance(row.get("raw_payload"), Mapping) else {}
        stored_execution = raw.get("execution_input") if isinstance(raw.get("execution_input"), Mapping) else {}
        if not all(
            (
                raw.get("order_id"),
                stored_execution.get("external_order_id"),
                stored_execution.get("external_order_namespace"),
            )
        ):
            return True
    return False


def _verify_standard_execution_replay_rows(
    event: Any,
    existing_rows: Sequence[dict[str, Any]],
    *,
    ledger_rows: Sequence[dict[str, Any]],
    incoming_raw_input: Mapping[str, Any] | None = None,
    allow_unscoped_effect_replay: bool = False,
    allow_close_family_replay: bool = False,
) -> list[dict[str, Any]]:
    raw_payload = dict(getattr(event, "raw_payload", {}) or {})
    execution = raw_payload.get("execution_input")
    execution_id = execution_identity_from_input(execution)
    if not execution_id or not isinstance(execution, dict):
        raise ValueError("trade_execution_identity_conflict")
    if execution_source_identity_conflicts(raw_payload, execution):
        raise ValueError("trade_execution_identity_conflict")
    _assert_outer_event_matches_execution(event, execution)
    execution_ref = (
        execution.get("broker_account_ref")
        if isinstance(execution.get("broker_account_ref"), Mapping)
        else {}
    )
    incoming_contract = event.contract_key if isinstance(event, TradeEvent) else None
    incoming_broker = (
        execution_ref.get("broker_id")
        or (
            incoming_contract.broker
            if incoming_contract is not None
            else getattr(event, "broker", None)
        )
        or raw_payload.get("broker")
    )
    incoming_internal_accounts = (
        incoming_contract.account
        if incoming_contract is not None
        else getattr(event, "account", None),
        getattr(event, "internal_account", None),
        raw_payload.get("internal_account"),
        raw_payload.get("account_label"),
        execution_ref.get("account_label"),
        *(
            (
                incoming_raw_input.get("internal_account"),
                incoming_raw_input.get("account_label"),
            )
            if isinstance(incoming_raw_input, Mapping)
            else ()
        ),
    )
    _assert_synonymous_broker_account_refs_match(
        execution_ref,
        raw_payload,
        incoming_raw_input,
        declared_account_labels=incoming_internal_accounts,
    )
    incoming_physical_ids = _event_physical_account_ids(
        broker=incoming_broker,
        raw_payload=raw_payload,
        ref_map=execution_ref,
        event_id=getattr(event, "event_id", ""),
        futu_account_id=getattr(event, "futu_account_id", None),
        internal_accounts=incoming_internal_accounts,
        extra_raw_payload=incoming_raw_input,
    )
    if len(incoming_physical_ids) > 1:
        raise ValueError("trade_execution_identity_conflict")
    replay_trusted_aliases: dict[str, str] = {}
    ctx_aliases = _INCOMING_TRUSTED_SYMBOL_ALIASES.get()
    if isinstance(ctx_aliases, Mapping):
        for raw_key, raw_val in (ctx_aliases.get(event.event_id) or {}).items():
            if raw_key and raw_val:
                replay_trusted_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    if not replay_trusted_aliases:
        scoped_aliases = _TRUSTED_CALLER_SYMBOL_ALIASES.get()
        if isinstance(scoped_aliases, Mapping):
            for raw_key, raw_val in scoped_aliases.items():
                if raw_key and raw_val:
                    replay_trusted_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    group_physical_ids = set(incoming_physical_ids)
    for row in existing_rows:
        row_raw = row.get("raw_payload") if isinstance(row.get("raw_payload"), Mapping) else {}
        stored = row_raw.get("execution_input")
        if not isinstance(stored, dict):
            raise ValueError("legacy_execution_evidence_required")
        if execution_source_identity_conflicts(row_raw, stored):
            raise ValueError("trade_execution_identity_conflict")
        require_same_execution_with_aliases(
            stored,
            execution,
            symbol_aliases=replay_trusted_aliases or None,
        )
        stored_ref = stored.get("broker_account_ref") if isinstance(stored.get("broker_account_ref"), Mapping) else {}
        stored_broker = (
            stored_ref.get("broker_id")
            or row.get("broker")
            or (row.get("contract_key") or {}).get("broker")
            or row_raw.get("broker")
        )
        stored_internal_accounts = (
            row.get("account"),
            (row.get("contract_key") or {}).get("account"),
            row_raw.get("internal_account"),
            row_raw.get("account_label"),
            stored_ref.get("account_label"),
        )
        _assert_synonymous_broker_account_refs_match(
            stored_ref,
            row_raw,
            declared_account_labels=stored_internal_accounts,
        )
        row_physical_ids = _event_physical_account_ids(
            broker=stored_broker,
            raw_payload=row_raw,
            ref_map=stored_ref,
            event_id=row.get("event_id"),
            internal_accounts=stored_internal_accounts,
        )
        if len(row_physical_ids) > 1:
            raise ValueError("trade_execution_identity_conflict")
        group_physical_ids.update(row_physical_ids)
        if len(group_physical_ids) > 1:
            raise ValueError("trade_execution_identity_conflict")
    if applied_execution_association_conflicts(
        None, execution_id, execution_economic_content(execution), applied_events=existing_rows,
    ):
        raise ValueError("trade_execution_applied_association_conflict")
    if not execution_event_set_is_complete(list(existing_rows)):
        raise ValueError("trade_execution_split_incomplete")
    voided = {valid_void_target_event_id(row) for row in ledger_rows}
    if any(row["event_id"] in voided for row in existing_rows):
        raise ValueError("trade_execution_split_incomplete")
    if sum(Decimal(str(row["contracts"])) for row in existing_rows) != Decimal(execution["quantity"]):
        raise ValueError("trade_execution_split_incomplete")
    for row in existing_rows:
        stored = (row.get("raw_payload") or {}).get("execution_input")
        if isinstance(stored, dict):
            _assert_outer_event_matches_execution(
                _canonical_storage_event(row),
                stored,
                persisted=True,
                trusted_symbol_aliases=replay_trusted_aliases or None,
            )
    inc_order_by_ns, inc_order_conflict = stored_order_identities_by_namespace(
        {"order_id": getattr(event, "order_id", None), "raw_payload": raw_payload}
    )
    if inc_order_conflict:
        raise ValueError("trade_execution_economic_conflict")
    inc_exec_order_ns = str(execution.get("external_order_namespace") or "").strip()
    for row in existing_rows:
        stored_order_by_ns, stored_order_conflict = stored_order_identities_by_namespace(row)
        if stored_order_conflict:
            raise ValueError("trade_execution_economic_conflict")
        for ns, inc_ids in inc_order_by_ns.items():
            stored_ids = stored_order_by_ns.get(ns, set())
            if stored_ids and stored_ids != inc_ids:
                raise ValueError("trade_execution_economic_conflict")
        if inc_exec_order_ns and any(
            ns != inc_exec_order_ns and vals for ns, vals in stored_order_by_ns.items()
        ):
            raise ValueError("trade_execution_economic_conflict")
    target = str(
        getattr(event, "target_lot_id", None)
        or raw_payload.get("target_lot_id")
        or raw_payload.get("record_id")
        or ""
    )
    event_type = (
        event.event_type
        if isinstance(event, TradeEvent)
        else _event_type_from_position_effect(event.position_effect, raw_payload=raw_payload)
    )
    incoming_comp = raw_payload.get("broker_deal_completion")
    child = bool(incoming_comp)
    exec_inst = execution.get("instrument_ref") if isinstance(execution.get("instrument_ref"), Mapping) else {}
    exec_asset_type = normalize_asset_type(exec_inst.get("asset_type")) or "option"
    if child:
        if not _is_legal_split_quantity_allocation(
            raw_payload,
            expected_qty=str(execution["quantity"]),
            allocated_qty=str(event.contracts),
            asset_type=exec_asset_type,
        ):
            raise ValueError("trade_execution_economic_conflict")
        inc_split_count = incoming_comp.get("split_count") if isinstance(incoming_comp, Mapping) else None
        if inc_split_count is not None and inc_split_count != len(existing_rows):
            raise ValueError("trade_execution_economic_conflict")

    def _completion_matches(left: Any, right: Any) -> bool:
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            return False
        if _safe_finite_decimal(left.get("expected_contracts")) != _safe_finite_decimal(right.get("expected_contracts")):
            return False
        if _safe_finite_decimal(left.get("allocated_contracts")) != _safe_finite_decimal(right.get("allocated_contracts")):
            return False
        for key in ("split_count", "split_index"):
            if left.get(key) is not None and right.get(key) is not None and left.get(key) != right.get(key):
                return False
        left_deal = str(left.get("source_deal_id") or "").strip()
        right_deal = str(right.get("source_deal_id") or "").strip()
        if left_deal and right_deal and left_deal != right_deal:
            return False
        return True

    def _row_matches_incoming_completion(row: Mapping[str, Any]) -> bool:
        row_eid = str(row.get("event_id") or "")
        id_matches = row_eid == str(event.event_id) or (
            event_type == "close" and row_eid.startswith(f"{event.event_id}:")
        )
        if not id_matches:
            return False
        row_raw = row.get("raw_payload") if isinstance(row.get("raw_payload"), Mapping) else {}
        stored_comp = row_raw.get("broker_deal_completion")
        if isinstance(stored_comp, Mapping) and stored_comp:
            return _completion_matches(incoming_comp, stored_comp)
        # Historical split close compatibility: allow matching stored close_target_resolution allocations,
        # but never let matching event_id substitute for split proof on an unsplit stored row.
        stored_res = row_raw.get("close_target_resolution")
        if isinstance(stored_res, Mapping) and stored_res:
            inc_sc = incoming_comp.get("split_count") if isinstance(incoming_comp, Mapping) else None
            inc_si = incoming_comp.get("split_index") if isinstance(incoming_comp, Mapping) else None
            if inc_sc is not None and inc_sc != len(existing_rows):
                return False
            if inc_si is not None and (type(inc_si) is not int or inc_si <= 0 or inc_si > len(existing_rows)):
                return False
            if Decimal(str(row["contracts"])) != Decimal(str(event.contracts)):
                return False
            if len(existing_rows) > 1 and not target and row_eid != str(event.event_id):
                return False
            return True
        return False

    if allow_unscoped_effect_replay and not child and not target:
        matching = list(existing_rows)
    else:
        allowed_event_types = (
            {"close", "expire_close", "assignment", "exercise"}
            if allow_close_family_replay and not child and not target and event_type == "close"
            else {event_type}
        )
        matching = [
            row
            for row in existing_rows
            if row.get("event_type") in allowed_event_types
            and (not target or str(row.get("target_lot_id") or "") == target)
            and (not child or _row_matches_incoming_completion(row))
        ]
        if not child and not target and len(matching) != len(existing_rows):
            raise ValueError("trade_execution_target_conflict")
    if not matching:
        raise ValueError("trade_execution_economic_conflict" if child else "trade_execution_target_conflict")
    if child:
        stored_comp = (matching[0].get("raw_payload") or {}).get("broker_deal_completion")
        if (
            len(matching) != 1
            or Decimal(str(matching[0]["contracts"])) != Decimal(str(event.contracts))
            or (
                isinstance(stored_comp, Mapping)
                and not _completion_matches(incoming_comp, stored_comp)
            )
        ):
            raise ValueError("trade_execution_economic_conflict")
    raw_input = incoming_raw_input
    if raw_input is None:
        ctx_map = _INCOMING_NORMALIZED_RAW_PAYLOADS.get()
        if ctx_map is not None:
            raw_input = ctx_map.get(event.event_id)
    for row in matching:
        row_raw = row.get("raw_payload")
        if (
            row.get("event_type") == "open"
            and isinstance(row_raw, Mapping)
            and payload_has_retired_combo_attribution(row_raw)
            and isinstance(raw_input, Mapping)
            and _incoming_retired_combo_conflicts_with_existing(raw_input, row_raw)
        ):
            raise ValueError(f"trade event conflict for event_id={event.event_id}")
    _assert_standard_execution_replay_fee_matches(event, existing_rows, matching)
    return matching


def verify_normalized_execution_replay(
    deal: Any,
    existing_rows: Sequence[Mapping[str, Any]],
    *,
    ledger_rows: Sequence[Mapping[str, Any]] | None = None,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Read-only replay verification shared by intake preview/confirm before deduplicating as ledger_recorded."""
    rows = [dict(row) for row in existing_rows]
    if not rows:
        return []
    all_ledger_rows = [dict(row) for row in (ledger_rows if ledger_rows is not None else rows)]
    raw_input = dict(getattr(deal, "raw_payload", {}) or {})
    incoming_effect = normalize_position_effect(getattr(deal, "position_effect", None)) or ""
    if incoming_effect:
        probe_deal = deal
    elif is_dataclass(deal):
        probe_deal = replace(deal, position_effect="open")
    else:
        probe_deal = SimpleNamespace(**{**vars(deal), "position_effect": "open"})
    if not hasattr(probe_deal, "order_id"):
        exec_payload = getattr(probe_deal, "execution_input", None)
        ext_order_id = (
            str(exec_payload.get("external_order_id") or "").strip()
            if isinstance(exec_payload, Mapping)
            else ""
        )
        if ext_order_id and not str(raw_input.get("order_id") or "").strip():
            probe_deal = SimpleNamespace(**{**vars(probe_deal), "order_id": ext_order_id})
    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    incoming_event = _trade_event_from_normalized_deal(probe_deal, symbol_aliases=trusted_aliases or None)

    standard_rows = [
        row
        for row in rows
        if execution_identity_from_input((row.get("raw_payload") or {}).get("execution_input"))
    ]
    if standard_rows:
        if len(standard_rows) != len(rows):
            raise ValueError("legacy_execution_evidence_required")
        alias_token = _INCOMING_TRUSTED_SYMBOL_ALIASES.set(
            {incoming_event.event_id: trusted_aliases} if trusted_aliases else {}
        )
        try:
            _verify_standard_execution_replay_rows(
                incoming_event,
                rows,
                ledger_rows=all_ledger_rows,
                incoming_raw_input=raw_input,
                allow_unscoped_effect_replay=not bool(incoming_effect),
                allow_close_family_replay=True,
            )
        finally:
            _INCOMING_TRUSTED_SYMBOL_ALIASES.reset(alias_token)
        return rows

    voided = {valid_void_target_event_id(row) for row in all_ledger_rows}
    if any(str(row.get("event_id") or "") in voided for row in rows):
        raise ValueError("trade_execution_split_incomplete")
    if not execution_event_set_is_complete(rows):
        raise ValueError("trade_execution_split_incomplete")
    incoming_time_ms = getattr(deal, "trade_time_ms", None)
    if incoming_time_ms not in (None, ""):
        expected_time_int = int(incoming_time_ms)
        for row in rows:
            stored_event = _canonical_storage_event(row)
            stored_time_int = int(stored_event.event_time_ms)
            if stored_time_int != expected_time_int:
                if not _has_valid_audited_trade_time_correction(
                    stored_event,
                    stored_event.raw_payload or {},
                    expected_before_ms=expected_time_int,
                    expected_after_ms=stored_time_int,
                    outer_broker=normalize_broker(stored_event.contract_key.broker),
                    outer_event_type=str(stored_event.event_type or "").strip().lower(),
                    outer_contracts=_safe_finite_decimal(stored_event.contracts),
                ):
                    raise ValueError("trade_execution_economic_conflict")
    _assert_standard_execution_replay_fee_matches(incoming_event, rows, rows)
    return rows


def verify_existing_normalized_open_replay(
    deal: Any,
    existing: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> TradeEvent:
    """Verify that a broker open replay matches the stored trade event."""
    existing_dict = dict(existing)
    raw_input = dict(getattr(deal, "raw_payload", {}) or {})
    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    incoming_event = _canonical_storage_event(
        _trade_event_from_normalized_deal(deal, symbol_aliases=trusted_aliases or None)
    )
    if broker_execution_identity(deal):
        alias_token = _INCOMING_TRUSTED_SYMBOL_ALIASES.set(
            {incoming_event.event_id: trusted_aliases} if trusted_aliases else {}
        )
        try:
            matching = _verify_standard_execution_replay_rows(
                incoming_event,
                [existing_dict],
                ledger_rows=[existing_dict],
                incoming_raw_input=raw_input,
            )
        finally:
            _INCOMING_TRUSTED_SYMBOL_ALIASES.reset(alias_token)
        return _canonical_storage_event(matching[0])
    incoming_event = _event_with_existing_historical_combo_attribution(
        incoming_event,
        existing_dict,
        incoming_raw_input=raw_input,
    )
    incoming_event = _event_with_existing_audited_trade_time_correction(
        incoming_event,
        existing_dict,
    )
    incoming_event = _event_with_existing_fee_evidence(incoming_event, existing_dict)
    incoming_event = _event_with_existing_cash_conversions(incoming_event, existing_dict)
    existing_encoded = encode_trade_event_for_storage(existing_dict)
    incoming_encoded = encode_trade_event_for_storage(incoming_event)
    if existing_encoded.event_json != incoming_encoded.event_json:
        raise ValueError(f"trade event conflict for event_id={incoming_event.event_id}")
    assert existing_encoded.event is not None
    return existing_encoded.event


def _verify_existing_normalized_open_replay_in_repo(
    repo: Any,
    deal: Any,
    *,
    event_id: str,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[TradeEvent, bool] | None:
    """Verify an existing open replay against repository state without mutating storage."""
    raw_input = dict(getattr(deal, "raw_payload", {}) or {})
    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    incoming_event = _canonical_storage_event(
        _trade_event_from_normalized_deal(deal, symbol_aliases=trusted_aliases or None)
    )
    candidate = getattr(repo, "primary_repo", repo)
    execution_id = broker_execution_identity(deal)
    if execution_id:
        ledger_rows = list(candidate.list_trade_events())
        existing_rows = [
            row
            for row in ledger_rows
            if execution_identity_from_input((row.get("raw_payload") or {}).get("execution_input")) == execution_id
            or str(row.get("event_id") or "") == str(incoming_event.event_id)
        ]
        if not existing_rows:
            return None
        alias_token = _INCOMING_TRUSTED_SYMBOL_ALIASES.set(
            {incoming_event.event_id: trusted_aliases} if trusted_aliases else {}
        )
        try:
            matching = _verify_standard_execution_replay_rows(
                incoming_event,
                existing_rows,
                ledger_rows=ledger_rows,
                incoming_raw_input=raw_input,
            )
        finally:
            _INCOMING_TRUSTED_SYMBOL_ALIASES.reset(alias_token)
        execution = (incoming_event.raw_payload or {}).get("execution_input") or {}
        needs_enrichment = _execution_needs_order_identity_enrichment(existing_rows, execution)
        return _canonical_storage_event(matching[0]), needs_enrichment
    if not str(event_id or "").strip():
        return None
    getter = getattr(candidate, "get_trade_events_by_ids", None)
    rows = (
        getter((event_id,))
        if callable(getter)
        else [
            item
            for item in candidate.list_trade_events()
            if str(item.get("event_id") or "").strip() == str(event_id).strip()
        ]
    )
    if not rows:
        return None
    row = dict(rows[0]) if isinstance(rows[0], Mapping) else None
    if row is None:
        return None
    if (
        (row.get("raw_payload") or {}).get("broker_deal_completion")
        or (incoming_event.raw_payload or {}).get("broker_deal_completion")
    ):
        ledger_rows = list(candidate.list_trade_events())
        _verify_stored_legacy_completion_group(
            [incoming_event],
            existing_by_id={str(row.get("event_id") or ""): row},
            ledger_rows=ledger_rows,
        )
    return verify_existing_normalized_open_replay(deal, row, symbol_aliases=trusted_aliases or None), False

def _normal_close_notification_intent(
    events: Sequence[TradeEvent],
) -> dict[str, Any] | None:
    rows = list(events)
    if not rows or any(item.event_type != "close" for item in rows):
        return None
    first = rows[0]
    raw = dict(first.raw_payload or {})
    if raw.get("_trade_intake_delivery_purpose") == "historical":
        return None
    source_deal_id = str(raw.get("source_deal_id") or "").strip()
    futu_account_id = str(raw.get("futu_account_id") or "").strip()
    account = str(first.contract_key.account or "").strip().lower()
    if not source_deal_id or not futu_account_id or not account:
        return None
    broker_deal_key = futu_compatibility_source_key(
        account=account,
        futu_account_id=futu_account_id,
        source_deal_id=source_deal_id,
        execution_input=raw.get("execution_input"),
    )
    case_id = f"close:{broker_deal_key}"
    ordered = sorted(
        rows,
        key=lambda item: (
            str(item.target_lot_id or ""),
            str(item.event_id or ""),
        ),
    )
    payload = {
        "schema_version": "broker_close_notification.v1",
        "case_id": case_id,
        "transition_type": "resolution_confirmed",
        "close_reason": "trade_close",
        "resolution_revision": 1,
        "broker_deal_key": broker_deal_key,
        "account": account,
        "market": ((raw.get("execution_input") or {}).get("instrument_ref") or {}).get("market"),
        "futu_account_id": futu_account_id,
        "symbol": first.contract_key.underlying_symbol,
        "option_type": first.contract_key.option_type,
        "position_side": first.position_side,
        "strike": canonical_decimal_text(first.contract_key.strike),
        "expiration_ymd": first.contract_key.expiration_ymd,
        "execution_time_ms": int(first.event_time_ms or 0),
        "currency": first.currency,
        "total_contracts": sum(int(item.contracts) for item in ordered),
        "events": [
            {
                "event_id": item.event_id,
                "target_lot_id": item.target_lot_id,
                "contracts": int(item.contracts),
            }
            for item in ordered
        ],
    }
    state_fingerprint = canonical_state_fingerprint(
        {
            "schema_version": "broker_close_split_state.v1",
            "broker_deal_key": broker_deal_key,
            "account": account,
            "futu_account_id": futu_account_id,
            "contract": {
                "symbol": first.contract_key.underlying_symbol,
                "option_type": first.contract_key.option_type,
                "position_side": first.position_side,
                "strike": canonical_decimal_text(
                    first.contract_key.strike
                ),
                "expiration_ymd": first.contract_key.expiration_ymd,
            },
            "execution_time_ms": int(first.event_time_ms or 0),
            "events": payload["events"],
            "total_contracts": payload["total_contracts"],
        }
    )
    payload["state_fingerprint"] = state_fingerprint
    return build_notification_intent(
        case_id=case_id,
        transition_type="resolution_confirmed",
        resolution_revision=1,
        delivery_revision=0,
        transition_key=f"{case_id}:resolution_confirmed",
        state_fingerprint=state_fingerprint,
        payload=payload,
    )

def persist_trade_event(
    repo: Any,
    deal: Any,
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> LedgerWriteResult:
    raw_input = dict(getattr(deal, "raw_payload", {}) or {})
    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    event = _trade_event_from_normalized_deal(deal, symbol_aliases=trusted_aliases or None)
    admission_token = _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.set(True)
    raw_token = _INCOMING_NORMALIZED_RAW_PAYLOADS.set({event.event_id: raw_input})
    alias_token = _INCOMING_TRUSTED_SYMBOL_ALIASES.set(
        {event.event_id: trusted_aliases} if trusted_aliases else {}
    )
    try:
        return persist_trade_event_object(repo, event)
    finally:
        _INCOMING_TRUSTED_SYMBOL_ALIASES.reset(alias_token)
        _INCOMING_NORMALIZED_RAW_PAYLOADS.reset(raw_token)
        _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.reset(admission_token)

def persist_normalized_trade_events_atomically(
    repo: Any,
    deals: Sequence[Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[LedgerWriteResult]:
    """Persist explicitly targeted broker-event splits in one transaction."""

    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    raw_inputs = [dict(getattr(deal, "raw_payload", {}) or {}) for deal in deals]
    events = [_trade_event_from_normalized_deal(deal, symbol_aliases=trusted_aliases or None) for deal in deals]
    raw_by_event_id = {
        event.event_id: raw_input
        for event, raw_input in zip(events, raw_inputs, strict=True)
    }
    aliases_by_event_id = (
        {event.event_id: trusted_aliases for event in events}
        if trusted_aliases
        else {}
    )
    admission_token = _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.set(True)
    raw_token = _INCOMING_NORMALIZED_RAW_PAYLOADS.set(raw_by_event_id)
    alias_token = _INCOMING_TRUSTED_SYMBOL_ALIASES.set(aliases_by_event_id)
    try:
        return persist_trade_event_objects_atomically(repo, events)
    finally:
        _INCOMING_TRUSTED_SYMBOL_ALIASES.reset(alias_token)
        _INCOMING_NORMALIZED_RAW_PAYLOADS.reset(raw_token)
        _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.reset(admission_token)

def persist_trade_event_objects_atomically(
    repo: Any,
    events: Sequence[Any],
    *,
    lifecycle_case_update: dict[str, Any] | None = None,
    lifecycle_allocations: Sequence[dict[str, Any]] | None = None,
    wheel_start_enabled: bool = False,
) -> list[LedgerWriteResult]:
    """Persist explicitly targeted canonical events in one transaction."""

    from src.application.ledger.wheel_trade_companions import (
        append_wheel_trade_companions,
        capture_wheel_trade_companion_context,
    )

    events = list(events)
    case_update = dict(lifecycle_case_update or {})
    allocation_rows = [dict(item or {}) for item in (lifecycle_allocations or [])]
    if not events:
        raise ValueError("atomic trade persistence requires at least one event")

    def _run(sqlite_repo: Any, conn: Any | None) -> list[LedgerWriteResult]:
        if conn is None:
            raise TypeError("atomic trade persistence requires SQLite transaction authority")
        storage_events: list[TradeEvent] = []
        for event in events:
            expanded = [
                _canonical_storage_event(item)
                for item in _events_for_storage(sqlite_repo, event, conn=conn)
            ]
            if len(expanded) != 1:
                raise ValueError(
                    "atomic trade persistence requires explicitly targeted events"
                )
            storage_events.append(expanded[0])

        event_ids = [event.event_id for event in storage_events]
        if len(set(event_ids)) != len(event_ids):
            raise ValueError("atomic trade persistence contains duplicate event_id")

        existing_by_id = _trade_events_by_id(
            sqlite_repo,
            event_ids,
            conn=conn,
        )
        _assert_execution_allocation_groups_complete(
            storage_events,
            existing_by_id=existing_by_id,
            allow_existing_single_child_replay=True,
            repo=sqlite_repo,
            conn=conn,
        )
        if _ENFORCE_RETIRED_COMBO_ADJUST_ADMISSION.get():
            affected_strategy_lots = _new_strategy_touching_adjust_lot_ids(
                storage_events,
                existing_by_id=existing_by_id,
            )
            if affected_strategy_lots:
                _reject_new_retired_combo_adjust_events(
                    storage_events,
                    existing_by_id=existing_by_id,
                    existing_trade_events=sqlite_repo.list_trade_events(conn=conn),
                    precomputed_affected_lot_ids=affected_strategy_lots,
                )
        storage_events = [
            _event_with_audited_settlement_fee(event, existing_by_id[event.event_id], conn=conn)
            if event.event_id in existing_by_id else event
            for event in storage_events
        ]
        settlement_events = [
            event
            for event in storage_events
            if event.event_type in {"assignment", "exercise"}
            and isinstance((event.raw_payload or {}).get("stock_settlement"), dict)
            and bool((event.raw_payload or {}).get("stock_settlement"))
        ]
        if settlement_events and len(settlement_events) == len(storage_events):
            incoming_settlement_source = validate_stock_settlement_allocation_group(
                settlement_events
            )
            existing_settlement_source = validate_stock_settlement_allocation_group(
                [
                    TradeEvent.from_dict(existing_by_id[event.event_id])
                    if event.event_id in existing_by_id
                    else event
                    for event in settlement_events
                ]
            )
            if existing_settlement_source != incoming_settlement_source:
                raise ValueError("stock settlement allocation replay source conflicts")
        storage_events = [
            _event_with_existing_historical_combo_attribution(
                event,
                existing_by_id[event.event_id],
            )
            if event.event_id in existing_by_id
            else event
            for event in storage_events
        ]
        storage_events = [
            _event_with_existing_audited_trade_time_correction(
                event,
                existing_by_id[event.event_id],
            )
            if event.event_id in existing_by_id
            else event
            for event in storage_events
        ]
        observed_at_ms = utc_now_ms()
        storage_events = _prepare_fee_evidence_for_storage(
            storage_events,
            existing_by_id=existing_by_id,
            frozen_at_ms=observed_at_ms,
        )
        fx_payload = load_cash_fx_payload(sqlite_repo, conn=conn)
        storage_events = [
            _event_with_existing_cash_conversions(event, existing_by_id[event.event_id])
            if event.event_id in existing_by_id
            else attach_trade_event_cash_conversions(
                event,
                fx_payload=fx_payload,
                observed_at_ms=observed_at_ms,
            )
            for event in storage_events
        ]
        wheel_context = capture_wheel_trade_companion_context(
            sqlite_repo,
            conn=conn,
            events=storage_events,
            wheel_start_enabled=wheel_start_enabled,
        )
        prior_case_fact: dict[str, Any] | None = None
        if case_update:
            case_id_value = str(case_update.get("case_id") or "").strip()
            existing_case = sqlite_repo.get_trade_lifecycle_case(
                case_id_value,
                conn=conn,
            )
            decision_fence, prior_case_fact = (
                _begin_lifecycle_decision_projection(
                    sqlite_repo,
                    conn=conn,
                    lifecycle_case=existing_case or case_update,
                    allow_missing_fact=existing_case is None,
                    global_event_owner=True,
                )
            )
        else:
            decision_fence = capture_trade_event_decision_projection_fence(
                sqlite_repo,
                conn=conn,
            )
        runtime = run_position_projection_in_transaction(
            sqlite_repo,
            storage_events,
            conn=conn,
            mode=_projection_mode_for_events(
                storage_events,
                force_full=bool(case_update or allocation_rows),
            ),
        )
        if settlement_events and len(settlement_events) == len(storage_events):
            stored_by_id = _trade_events_by_id(
                sqlite_repo,
                [event.event_id for event in settlement_events],
                conn=conn,
            )
            stored_settlement_source = validate_stock_settlement_allocation_group(
                [
                    TradeEvent.from_dict(stored_by_id[event.event_id])
                    for event in settlement_events
                ]
            )
            if stored_settlement_source != incoming_settlement_source:
                raise ValueError("stored stock settlement allocation source conflicts")
        created_flags = runtime.created_flags
        wheel_companions, wheel_companion_review_reasons = append_wheel_trade_companions(
            sqlite_repo,
            conn=conn,
            events=storage_events,
            created_flags=created_flags,
            context=wheel_context,
            recorded_at_ms=observed_at_ms,
        )
        notification_intent = _normal_close_notification_intent(
            storage_events
        )
        outbox_created = False
        notification_history_unseeded = False
        if notification_intent is not None:
            if any(created_flags) and not all(created_flags):
                raise ValueError(
                    "broker close split replay is only partially present"
                )
            if all(created_flags):
                outbox_created = (
                    sqlite_repo.insert_trade_lifecycle_notification_once(
                        notification_intent,
                        conn=conn,
                    )
                )
            elif not any(created_flags):
                existing_transition = (
                    sqlite_repo.get_trade_lifecycle_notification_by_transition(
                        transition_key=str(
                            notification_intent["transition_key"]
                        ),
                        delivery_revision=0,
                        conn=conn,
                    )
                )
                notification_history_unseeded = (
                    existing_transition is None
                )
        if case_update:
            upsert_case = getattr(sqlite_repo, "upsert_trade_lifecycle_case", None)
            if not callable(upsert_case):
                raise TypeError("repository cannot persist lifecycle case state")
            upsert_case(case_update, conn=conn)
        allocation_created: list[bool] = []
        if allocation_rows:
            bind_evidence = getattr(
                sqlite_repo,
                "bind_trade_lifecycle_evidence_case_once",
                None,
            )
            insert_allocation = getattr(
                sqlite_repo,
                "insert_trade_lifecycle_allocation",
                None,
            )
            if not callable(bind_evidence) or not callable(insert_allocation):
                raise TypeError("repository cannot persist lifecycle allocations")
            for case_id, evidence_id in sorted(
                {
                    (
                        str(row.get("case_id") or "").strip(),
                        str(row.get("evidence_id") or "").strip(),
                    )
                    for row in allocation_rows
                }
            ):
                bind_evidence(
                    evidence_id=evidence_id,
                    case_id=case_id,
                    conn=conn,
                )
            for row in allocation_rows:
                allocation_created.append(
                    bool(insert_allocation(row, conn=conn))
                )
            sqlite_repo.assert_foreign_keys_clean(conn=conn)
        event_mutations = tuple(
            zip(storage_events, created_flags, strict=True)
        )
        if case_update:
            decision_projection = (
                _defer_lifecycle_decision_projection(decision_fence)
                if any(
                    created
                    and event.event_type == "void"
                    for event, created in event_mutations
                )
                else _finish_lifecycle_decision_projection(
                    sqlite_repo,
                    conn=conn,
                    fence=decision_fence,
                    prior_fact=prior_case_fact,
                    case_id=str(case_update.get("case_id") or ""),
                    resolution=_lifecycle_resolution_after_allocations(
                        prior_case_fact,
                        allocations=allocation_rows,
                        created_flags=allocation_created,
                    ),
                    trade_event_mutations=event_mutations,
                )
            )
        else:
            decision_projection = _finish_trade_event_decision_projection(
                sqlite_repo,
                conn=conn,
                fence=decision_fence,
                events=storage_events,
                created_flags=created_flags,
            )
        diagnostics = projection_diagnostics_summary(runtime.diagnostics)
        return [
            LedgerWriteResult.from_payload(
                {
                    "event_id": event.event_id,
                    "record_id": (
                        str(
                            (event.raw_payload or {}).get("record_id")
                            or (event.raw_payload or {}).get("target_lot_id")
                            or event.target_lot_id
                            or ""
                        ).strip()
                        or None
                    ),
                    "created": bool(created),
                    "position_lot_count": int(runtime.position_lot_count),
                    "decision_projection": decision_projection,
                    **diagnostics,
                    **(
                        {"wheel_event_id": wheel_companions[event.event_id]}
                        if event.event_id in wheel_companions
                        else {}
                    ),
                    **(
                        {
                            "wheel_manual_review_reason": (
                                wheel_companion_review_reasons[event.event_id]
                            )
                        }
                        if event.event_id in wheel_companion_review_reasons
                        else {}
                    ),
                    **(
                        {
                            "notification_outbox_id": notification_intent[
                                "outbox_id"
                            ],
                            "notification_outbox_created": outbox_created,
                            "notification_history_unseeded": (
                                notification_history_unseeded
                            ),
                        }
                        if notification_intent is not None
                        else {}
                    ),
                }
            )
            for event, created in zip(storage_events, created_flags, strict=True)
        ]

    return with_sqlite_repo_transaction(
        repo,
        _run,
        require_projection_publication=True,
    )

def _enrich_execution_order_identity(
    repo: Any, rows: list[dict[str, Any]], execution: dict[str, Any], *, conn: Any,
    assigned_stock: bool = False,
    finalize_decision_projection: bool = True,
    trusted_symbol_aliases: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    order_id = execution.get("external_order_id")
    namespace = execution.get("external_order_namespace")
    if not order_id or not namespace:
        return rows
    effective_aliases = trusted_symbol_aliases
    if effective_aliases is None:
        scoped_aliases = _TRUSTED_CALLER_SYMBOL_ALIASES.get()
        if isinstance(scoped_aliases, Mapping) and scoped_aliases:
            effective_aliases = scoped_aliases
    execution_id = execution_identity_from_input(execution)
    content = execution_economic_content(execution)
    if content["errors"] or applied_execution_association_conflicts(
        None, execution_id, content, applied_events=rows,
    ):
        raise ValueError("trade_execution_applied_association_conflict")
    table, id_column = ("assigned_stock_events", "stock_event_id") if assigned_stock else ("trade_events", "event_id")
    plans = []
    now = utc_now_ms()
    for row in rows:
        raw = row if assigned_stock else row.get("raw_payload") or {}
        stored_execution = raw.get("execution_input") or {}
        require_same_execution_with_aliases(
            stored_execution,
            execution,
            symbol_aliases=effective_aliases or None,
        )
        if all((raw.get("order_id"), stored_execution.get("external_order_id"),
                stored_execution.get("external_order_namespace"))):
            continue
        physical = str((execution.get("broker_account_ref") or {}).get("external_account_id") or "")
        if str(raw.get("futu_account_id") or "") != physical:
            raise ValueError("trade_execution_order_binding_account_mismatch")
        event_id = str(row[id_column])
        stored = conn.execute(f"SELECT event_json FROM {table} WHERE {id_column} = ?", (event_id,)).fetchone()
        if stored is None:
            raise ValueError("trade_execution_order_binding_event_missing")
        before_json = str(stored["event_json"])
        after = json.loads(before_json)
        after_order_by_ns, after_order_conflict = stored_order_identities_by_namespace(after)
        target_order_ns = str(namespace).strip()
        target_order_id = str(order_id).strip()
        if (
            after_order_conflict
            or any(val != target_order_id for val in after_order_by_ns.get(target_order_ns, set()))
            or any(ns != target_order_ns and vals for ns, vals in after_order_by_ns.items())
        ):
            raise ValueError("trade_execution_applied_association_conflict")
        after_raw = after if assigned_stock else after["raw_payload"]
        after_execution = after_raw["execution_input"]
        changes = {}
        for fields, name, value, prefix in (
            (after_raw, "order_id", order_id, ""),
            (after_raw, "external_order_namespace", namespace, ""),
            (after_execution, "external_order_id", order_id, "execution_input."),
            (after_execution, "external_order_namespace", namespace, "execution_input."),
        ):
            if not fields.get(name):
                changes[prefix + name] = {"before": fields.get(name), "after": value}
                fields[name] = value
        if assigned_stock and after_raw.get("sale_allocations"):
            from domain.domain.assigned_stock import assigned_stock_sale_allocations
            for allocation in after_raw["sale_allocations"]:
                require_same_execution_with_aliases(
                    allocation["execution_input"],
                    execution,
                    symbol_aliases=effective_aliases or None,
                )
                allocation["order_id"] = after_raw["order_id"]
                allocation["external_order_namespace"] = namespace
                allocation["execution_input"]["external_order_id"] = order_id
                allocation["execution_input"]["external_order_namespace"] = namespace
            assigned_stock_sale_allocations(after_raw)
        provenance = list(after_raw.get("execution_order_identity_enrichments") or [])
        provenance.append({
            "source": "normalized_execution_input", "execution_id": execution_id,
            "changes": changes, "bound_at_ms": now,
            "evidence_refs": list(execution.get("evidence_refs") or []),
        })
        after_raw["execution_order_identity_enrichments"] = provenance
        plans.append((event_id, before_json, json.dumps(after, ensure_ascii=False, sort_keys=True)))
    if not plans:
        return rows
    before_fingerprint = position_lots_fingerprint(repo.list_position_lots(conn=conn))
    fence = (
        capture_trade_event_decision_projection_fence(repo, conn=conn)
        if finalize_decision_projection
        else None
    )
    cas = (repo.compare_and_swap_assigned_stock_order_identity_json if assigned_stock
           else repo.compare_and_swap_trade_event_order_identity_json)
    for event_id, before_json, after_json in plans:
        if not cas(event_id=event_id, expected_event_json=before_json, replacement_event_json=after_json,
                   updated_at_ms=now, conn=conn):
            raise ValueError("trade_execution_order_binding_cas_conflict")
        readback = conn.execute(f"SELECT event_json FROM {table} WHERE {id_column} = ?", (event_id,)).fetchone()
        if readback is None or readback["event_json"] != after_json:
            raise ValueError("trade_execution_order_binding_readback_failed")
    if not assigned_stock:
        runtime = run_position_projection_in_transaction(repo, (), conn=conn, mode="forced_full")
        publication = runtime.publication
        if publication.added or publication.changed or publication.removed:
            raise ValueError("trade_execution_order_binding_changed_position_lots")
    if position_lots_fingerprint(repo.list_position_lots(conn=conn)) != before_fingerprint:
        raise ValueError("trade_execution_order_binding_changed_position_lots")
    if fence is not None:
        finalize_current_decision_projection(repo, fence=fence, updated_at_ms=now, conn=conn)
    by_id = {event_id: json.loads(after_json) for event_id, _before_json, after_json in plans}
    return [
        (by_id[row[id_column]] if assigned_stock else trade_event_application_payload(by_id[row[id_column]]))
        if row[id_column] in by_id else row
        for row in rows
    ]


def reconcile_normalized_execution_order_identity(
    repo: Any,
    deal: Any,
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Enrich a complete applied execution from compatible, explicit source order facts."""
    trusted_aliases = _resolve_trusted_symbol_aliases(symbol_aliases=symbol_aliases, config=config)
    execution = dict(getattr(deal, "execution_input", {}) or {})
    execution_id = execution_identity_from_input(execution)
    if not execution_id:
        return []

    def _run(sqlite_repo: Any, conn: Any) -> list[dict[str, Any]]:
        if conn is None:
            raise TypeError("execution order enrichment requires SQLite transaction authority")
        if (execution.get("instrument_ref") or {}).get("asset_type") == "stock":
            rows = [row for row in sqlite_repo.list_assigned_stock_events(conn=conn)
                    if execution_identity_from_input(row.get("execution_input")) == execution_id]
            if not rows:
                return []
            if len(rows) != 1 or Decimal(str(rows[0].get("shares"))) != Decimal(execution["quantity"]):
                raise ValueError("trade_execution_split_incomplete")
            return _enrich_execution_order_identity(
                sqlite_repo,
                rows,
                execution,
                conn=conn,
                assigned_stock=True,
                trusted_symbol_aliases=trusted_aliases or None,
            )
        ledger_rows = sqlite_repo.list_trade_events(conn=conn)
        voided = {valid_void_target_event_id(row) for row in ledger_rows}
        rows = [row for row in ledger_rows
                if row["event_id"] not in voided
                and execution_identity_from_input((row.get("raw_payload") or {}).get("execution_input")) == execution_id]
        if not rows:
            return []
        for row in rows:
            stored = (row.get("raw_payload") or {}).get("execution_input")
            if execution_source_identity_conflicts(row.get("raw_payload") or {}, stored):
                raise ValueError("trade_execution_identity_conflict")
            require_same_execution_with_aliases(
                stored,
                execution,
                symbol_aliases=trusted_aliases or None,
            )
        if applied_execution_association_conflicts(
            None, execution_id, execution_economic_content(execution), applied_events=rows,
        ):
            raise ValueError("trade_execution_applied_association_conflict")
        if (not execution_event_set_is_complete(rows)
                or sum(Decimal(str(row["contracts"])) for row in rows) != Decimal(execution["quantity"])):
            raise ValueError("trade_execution_split_incomplete")
        reconcile_trusted_aliases = trusted_aliases or None
        for row in rows:
            stored = (row.get("raw_payload") or {}).get("execution_input")
            if isinstance(stored, dict):
                _assert_outer_event_matches_execution(
                    _canonical_storage_event(row),
                    stored,
                    persisted=True,
                    trusted_symbol_aliases=reconcile_trusted_aliases,
                )
        incoming_effect = normalize_position_effect(getattr(deal, "position_effect", None)) or ""
        probe_deal = deal if incoming_effect else replace(deal, position_effect="open")
        _assert_standard_execution_replay_fee_matches(
            _trade_event_from_normalized_deal(probe_deal, symbol_aliases=reconcile_trusted_aliases),
            rows,
            rows,
        )
        return _enrich_execution_order_identity(
            sqlite_repo,
            rows,
            execution,
            conn=conn,
            trusted_symbol_aliases=reconcile_trusted_aliases,
        )

    return with_sqlite_repo_transaction(repo, _run, require_projection_publication=True)


def _events_for_storage(
    repo: Any,
    event: Any,
    *,
    conn: Any | None = None,
) -> list[Any]:
    raw_payload = dict(getattr(event, "raw_payload", {}) or {})
    execution = raw_payload.get("execution_input")
    execution_id = execution_identity_from_input(execution)
    if execution_id:
        if execution_source_identity_conflicts(raw_payload, execution):
            raise ValueError("trade_execution_identity_conflict")
        incoming_raw_map = _INCOMING_NORMALIZED_RAW_PAYLOADS.get()
        incoming_raw_input = (
            incoming_raw_map.get(str(event.event_id))
            if isinstance(incoming_raw_map, Mapping)
            else None
        )
        # ponytail: scan existing event metadata; index this lookup if intake volume warrants it.
        ledger_rows = repo.list_trade_events(conn=conn)
        existing = [
            row for row in ledger_rows
            if execution_identity_from_input((row.get("raw_payload") or {}).get("execution_input")) == execution_id
            or str(row.get("event_id") or "") == str(event.event_id)
        ]
        if existing:
            matching = _verify_standard_execution_replay_rows(
                event,
                existing,
                ledger_rows=ledger_rows,
                incoming_raw_input=incoming_raw_input,
            )
            storage_trusted_aliases: Mapping[str, str] | None = None
            ctx_aliases = _INCOMING_TRUSTED_SYMBOL_ALIASES.get()
            if isinstance(ctx_aliases, Mapping) and isinstance(ctx_aliases.get(str(event.event_id)), Mapping):
                storage_trusted_aliases = ctx_aliases.get(str(event.event_id))
            if not storage_trusted_aliases:
                scoped_aliases = _TRUSTED_CALLER_SYMBOL_ALIASES.get()
                if isinstance(scoped_aliases, Mapping) and scoped_aliases:
                    storage_trusted_aliases = scoped_aliases
            enriched = _enrich_execution_order_identity(
                repo,
                existing,
                execution,
                conn=conn,
                trusted_symbol_aliases=storage_trusted_aliases or None,
            )
            enriched_by_id = {str(row.get("event_id") or ""): row for row in enriched}
            return [
                _canonical_storage_event(enriched_by_id.get(str(row.get("event_id") or ""), row))
                for row in matching
            ]
        if isinstance(execution, Mapping) and (
            execution.get("schema_version") == "trade_execution.v1"
            or "price" in execution
            or "quantity" in execution
        ):
            _assert_outer_event_matches_execution(event, execution)
            if isinstance(incoming_raw_input, Mapping):
                execution_ref = (
                    execution.get("broker_account_ref")
                    if isinstance(execution.get("broker_account_ref"), Mapping)
                    else {}
                )
                _assert_synonymous_broker_account_refs_match(
                    execution_ref,
                    raw_payload,
                    incoming_raw_input,
                )
    if isinstance(event, TradeEvent):
        # Canonical ledger events carry contract identity directly; only an
        # untargeted close still needs FIFO target resolution.
        if bool(getattr(event, "is_close", False)) and not getattr(event, "target_lot_id", None):
            return _canonical_close_events_for_storage(repo, event, conn=conn)
        return [event]
    # Legacy flat event objects expose ``position_effect`` instead of ``event_type``.
    if str(getattr(event, "position_effect", "") or "").strip().lower() != "close":
        return [event]
    payload = dict(event.raw_payload or {})
    if str(payload.get("record_id") or payload.get("target_lot_id") or "").strip():
        return [event]
    selector = LotCloseSelector.from_values(
        broker=event.broker,
        account=event.account,
        symbol=event.symbol,
        option_type=event.option_type,
        position_side=_close_position_side(event),
        strike=event.strike,
        expiration_ymd=event.expiration_ymd,
        contracts_to_close=event.contracts,
    )
    try:
        resolution = resolve_fifo_close_targets(
            repo,
            selector,
            source="stored_trade_close",
            conn=conn,
        )
    except LotCloseResolutionError as exc:
        raise ValueError(f"close trade event target resolution failed: {exc.code}") from exc
    out: list[TradeEvent] = []
    resolution_payload = resolution.to_dict()
    for index, match in enumerate(resolution.matches):
        event_id = event.event_id if index == 0 else f"{event.event_id}:target:{match.lot_id}"
        match_payload = {
            **payload,
            "fee_order_group_id": event.event_id,
            "record_id": match.lot_id,
            "target_lot_id": match.lot_id,
            "close_target_resolution": resolution_payload,
        }
        if execution_id:
            match_payload["broker_deal_completion"] = broker_deal_completion_payload(
                source_deal_id=str(payload.get("source_deal_id") or "").strip(),
                expected_contracts=int(event.contracts),
                split_count=len(resolution.matches),
                split_index=index + 1,
                allocated_contracts=int(match.contracts_to_close),
            )
        source_event_id = getattr(match.candidate, "source_event_id", None)
        if source_event_id not in (None, ""):
            match_payload["close_target_source_event_id"] = source_event_id
        out.append(
            replace(
                event,
                event_id=event_id,
                contracts=int(match.contracts_to_close),
                raw_payload=match_payload,
            )
        )
    return out

def _close_position_side(event: Any) -> str:
    trade_side = normalize_trade_side(event.side)
    if trade_side == "buy":
        return "short"
    if trade_side == "sell":
        return "long"
    return str(event.side or "").strip().lower()

def _canonical_close_events_for_storage(
    repo: Any,
    event: TradeEvent,
    *,
    conn: Any | None = None,
) -> list[TradeEvent]:
    selector = LotCloseSelector.from_values(
        broker=event.contract_key.broker,
        account=event.contract_key.account,
        symbol=event.contract_key.underlying_symbol,
        option_type=event.contract_key.option_type,
        position_side=event.position_side,
        strike=event.contract_key.strike,
        expiration_ymd=event.contract_key.expiration_ymd,
        contracts_to_close=event.contracts,
    )
    existing = _existing_legacy_close_events_for_storage(repo, event, selector=selector, conn=conn)
    if existing is not None:
        return existing
    try:
        resolution = resolve_fifo_close_targets(
            repo,
            selector,
            source="stored_canonical_trade_close",
            conn=conn,
        )
    except LotCloseResolutionError as exc:
        raise ValueError(f"close trade event target resolution failed: {exc.code}") from exc
    return _canonical_close_events_from_resolution(event, resolution.to_dict())


def _existing_legacy_close_events_for_storage(
    repo: Any,
    event: TradeEvent,
    *,
    selector: LotCloseSelector,
    conn: Any | None = None,
) -> list[TradeEvent] | None:
    """Rebuild a complete direct-writer history, including allocations later voided."""
    raw = dict(event.raw_payload or {})
    if (event.asset_type != "option" or event.event_type != "close" or event.source != "opend_push"
            or event.target_lot_id or raw.get("execution_input") or raw.get("broker_deal_completion")):
        return None
    root_id = event.event_id
    if not root_id:
        return None
    rows = [row for row in repo.list_trade_events(conn=conn)
            if row.get("event_id") == root_id
            or (row.get("raw_payload") or {}).get("fee_order_group_id") == root_id
            or root_id in structured_deal_keys_from_ledger_event(row)]
    if not rows:
        return None
    conflict = f"trade event conflict for event_id={root_id}"
    if (futu_compatibility_source_key(
            account=event.contract_key.account, futu_account_id=raw.get("futu_account_id"),
            source_deal_id=raw.get("source_deal_id")) != root_id
            or root_id not in structured_deal_keys_from_ledger_event(event.to_dict())):
        raise ValueError(conflict)
    stored = [_canonical_storage_event(row) for row in rows]
    by_id = {item.event_id: item for item in stored}
    if len(by_id) != len(stored) or root_id not in by_id:
        raise ValueError(conflict)
    for item in stored:
        payload = item.raw_payload
        if (payload.get("execution_input") or payload.get("broker_deal_completion")
                or payload.get("fee_order_group_id") != root_id
                or root_id not in structured_deal_keys_from_ledger_event(item.to_dict())):
            raise ValueError(conflict)
    resolution = by_id[root_id].raw_payload.get("close_target_resolution")
    if (not isinstance(resolution, dict) or resolution.get("status") != "resolved"
            or resolution.get("source") != "stored_canonical_trade_close"
            or resolution.get("strategy") != "strict_exact_fifo"
            or json.dumps(resolution.get("selector"), sort_keys=True) != json.dumps(selector.to_dict(), sort_keys=True)):
        raise ValueError(conflict)
    if any(json.dumps(item.raw_payload.get("close_target_resolution"), sort_keys=True)
           != json.dumps(resolution, sort_keys=True) for item in stored):
        raise ValueError(conflict)
    record_ids = resolution.get("record_ids")
    targets = resolution.get("targets")
    if (not isinstance(record_ids, list) or not record_ids
            or any(not isinstance(value, str) or not value for value in record_ids)
            or not isinstance(targets, list) or len(targets) != len(record_ids)
            or type(resolution.get("target_count")) is not int or resolution["target_count"] != len(targets)
            or type(resolution.get("contracts_to_close")) is not int
            or resolution["contracts_to_close"] <= 0 or resolution["contracts_to_close"] != event.contracts):
        raise ValueError(conflict)
    for lot_id, target in zip(record_ids, targets):
        if (not isinstance(target, dict) or target.get("record_id") != lot_id
                or target.get("matched_by") != "strict_exact_fifo"
                or type(target.get("contracts_to_close")) is not int or target["contracts_to_close"] <= 0
                or not isinstance(target.get("candidate"), dict)
                or target["candidate"].get("record_id") != lot_id):
            raise ValueError(conflict)
    if not ledger_close_allocation_set_is_complete([item.to_dict() for item in stored]):
        raise ValueError(conflict)
    # Keep incoming facts for the existing whole-event comparison after allocation.
    rebuilt = _canonical_close_events_from_resolution(event, resolution)
    if {item.event_id for item in rebuilt} != set(by_id):
        raise ValueError(conflict)
    for candidate, target in zip(rebuilt, targets):
        saved = by_id[candidate.event_id]
        source_event_id = target["candidate"].get("source_event_id")
        if (saved.target_lot_id != candidate.target_lot_id or saved.contracts != candidate.contracts
                or saved.raw_payload.get("record_id") != candidate.target_lot_id
                or saved.raw_payload.get("target_lot_id") != candidate.target_lot_id
                or (source_event_id not in (None, "")
                    and saved.raw_payload.get("close_target_source_event_id") != source_event_id)):
            raise ValueError(conflict)
    provenance = raw.get("fee_provenance")
    stored_provenances = [by_id[item.event_id].raw_payload.get("fee_provenance") for item in rebuilt]
    if (len(rebuilt) > 1 and isinstance(provenance, Mapping)
            and str(provenance.get("basis") or "").strip().lower() == "actual"
            and all(isinstance(value, dict) and value.get("basis") == "actual"
                    and isinstance(value.get("reason"), str) and type(value.get("frozen_at_ms")) is int
                    for value in stored_provenances)):
        fee = _incoming_fee_resolution(event)
        if fee["status"] != "actual":
            raise ValueError(f"trade event fee evidence conflict for event_id={root_id}")
        rebuilt = _allocate_actual_fee_group(
            rebuilt, total=fee["amount"], source=str(fee["source"]),
            frozen_at_ms=stored_provenances[0]["frozen_at_ms"],
        )
        for index, candidate in enumerate(rebuilt):
            payload = dict(candidate.raw_payload)
            candidate_provenance = dict(payload["fee_provenance"])
            for key in ("reason", "frozen_at_ms"):
                candidate_provenance[key] = provenance[key] if key in provenance else stored_provenances[index][key]
            payload["fee_provenance"] = candidate_provenance
            rebuilt[index] = replace(candidate, raw_payload=payload)
    return rebuilt


def _canonical_close_events_from_resolution(
    event: TradeEvent, resolution_payload: dict[str, Any],
) -> list[TradeEvent]:
    out: list[TradeEvent] = []
    targets = resolution_payload["targets"]
    for index, target in enumerate(targets):
        lot_id = target["record_id"]
        quantity = target["contracts_to_close"]
        event_id = event.event_id if index == 0 else f"{event.event_id}:target:{lot_id}"
        raw_payload = {
            **dict(event.raw_payload or {}),
            "fee_order_group_id": event.event_id,
            "record_id": lot_id,
            "target_lot_id": lot_id,
            "close_target_resolution": resolution_payload,
        }
        if execution_identity_from_input(raw_payload.get("execution_input")):
            raw_payload["broker_deal_completion"] = broker_deal_completion_payload(
                source_deal_id=str(raw_payload.get("source_deal_id") or "").strip(),
                expected_contracts=int(event.contracts),
                split_count=len(targets),
                split_index=index + 1,
                allocated_contracts=int(quantity),
            )
        source_event_id = (target.get("candidate") or {}).get("source_event_id")
        if source_event_id not in (None, ""):
            raw_payload["close_target_source_event_id"] = source_event_id
        out.append(
            replace(
                event,
                event_id=event_id,
                contracts=int(quantity),
                target_lot_id=lot_id,
                raw_payload=raw_payload,
            )
        )
    return out

def _has_top_level_standard_execution_declaration(raw_payload: Mapping[str, Any]) -> bool:
    if not isinstance(raw_payload.get("execution_input"), Mapping):
        return False
    schema_version = str(raw_payload.get("schema_version") or "").strip()
    return schema_version == "trade_execution.v1" or schema_version.startswith("trade_execution.")


def _assert_top_level_economic_aliases_match(
    raw_payload: Mapping[str, Any],
    normalized_execution: Mapping[str, Any],
) -> None:
    parsed_prices: set[str] = set()
    for price_key in _FUTU_ECONOMIC_ALIASES["price"]:
        raw_price = raw_payload.get(price_key)
        if raw_price in (None, ""):
            continue
        try:
            norm_price = canonical_decimal(str(raw_price) if isinstance(raw_price, float) else raw_price)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_price is not None:
            parsed_prices.add(norm_price)
    if len(parsed_prices) > 1:
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_prices) == 1:
        norm_price = next(iter(parsed_prices))
        if normalized_execution.get("price") is not None and norm_price != normalized_execution.get("price"):
            raise ValueError("trade_execution_economic_conflict")

    parsed_quantities: set[str] = set()
    for qty_key in _FUTU_ECONOMIC_ALIASES["quantity"]:
        raw_qty = raw_payload.get(qty_key)
        if raw_qty in (None, ""):
            continue
        try:
            norm_qty = canonical_decimal(str(raw_qty) if isinstance(raw_qty, float) else raw_qty)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_qty is not None:
            parsed_quantities.add(norm_qty)
    if len(parsed_quantities) > 1:
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_quantities) == 1:
        norm_qty = next(iter(parsed_quantities))
        if (
            normalized_execution.get("quantity") is not None
            and norm_qty != normalized_execution.get("quantity")
            and not _is_legal_split_quantity_allocation(
                raw_payload,
                expected_qty=normalized_execution.get("quantity"),
                allocated_qty=norm_qty,
            )
        ):
            raise ValueError("trade_execution_economic_conflict")


def _assert_partial_instrument_ref_matches(
    top_inst: Any,
    nested_inst: Mapping[str, Any],
    *,
    trusted_symbol_aliases: Mapping[str, str] | None = None,
) -> None:
    if top_inst in (None, {}):
        return
    if not isinstance(top_inst, Mapping):
        raise ValueError("trade_execution_economic_conflict")
    raw_asset_type = top_inst.get("asset_type")
    if raw_asset_type not in (None, ""):
        if isinstance(raw_asset_type, bool) or not isinstance(raw_asset_type, str):
            raise ValueError("trade_execution_economic_conflict")
        norm_asset_type = raw_asset_type.strip().lower()
        if norm_asset_type not in {"stock", "option"} or (
            nested_inst.get("asset_type") and norm_asset_type != nested_inst.get("asset_type")
        ):
            raise ValueError("trade_execution_economic_conflict")
    raw_sym = top_inst.get("symbol")
    if raw_sym not in (None, ""):
        if isinstance(raw_sym, bool) or not isinstance(raw_sym, str):
            raise ValueError("trade_execution_economic_conflict")
        aliases = trusted_symbol_aliases or None
        norm_sym = (
            canonical_symbol(raw_sym, symbol_aliases=aliases)
            or canonical_contract_symbol(raw_sym)
            or raw_sym.strip().upper()
        )
        nested_raw_sym = nested_inst.get("symbol")
        if nested_raw_sym:
            nested_norm_sym = (
                canonical_symbol(nested_raw_sym, symbol_aliases=aliases)
                or canonical_contract_symbol(nested_raw_sym)
                or str(nested_raw_sym).strip().upper()
            )
            if norm_sym != nested_norm_sym:
                raise ValueError("trade_execution_economic_conflict")
    raw_market = top_inst.get("market")
    if raw_market not in (None, ""):
        if isinstance(raw_market, bool) or not isinstance(raw_market, str):
            raise ValueError("trade_execution_economic_conflict")
        norm_val = raw_market.strip().upper()
        if nested_inst.get("market") and norm_val != nested_inst.get("market"):
            raise ValueError("trade_execution_economic_conflict")
    raw_ccy = top_inst.get("currency")
    if raw_ccy not in (None, ""):
        try:
            norm_ccy = normalize_currency(raw_ccy)
        except Exception:
            raise ValueError("trade_execution_economic_conflict") from None
        if nested_inst.get("currency") and norm_ccy != nested_inst.get("currency"):
            raise ValueError("trade_execution_economic_conflict")
    raw_opt_type = top_inst.get("option_type")
    if raw_opt_type not in (None, ""):
        if isinstance(raw_opt_type, bool) or not isinstance(raw_opt_type, str):
            raise ValueError("trade_execution_economic_conflict")
        opt_lower = raw_opt_type.strip().lower()
        norm_opt_type = {"p": "put", "c": "call"}.get(opt_lower, opt_lower)
        if (
            norm_opt_type not in {"put", "call"}
            or nested_inst.get("asset_type") == "stock"
            or (nested_inst.get("option_type") and norm_opt_type != nested_inst.get("option_type"))
        ):
            raise ValueError("trade_execution_economic_conflict")
    raw_strike = top_inst.get("strike")
    if raw_strike not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            raise ValueError("trade_execution_economic_conflict")
        try:
            norm_strike = canonical_decimal(str(raw_strike) if isinstance(raw_strike, float) else raw_strike)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_strike is None or Decimal(norm_strike) <= 0 or (
            nested_inst.get("strike") is not None and norm_strike != nested_inst.get("strike")
        ):
            raise ValueError("trade_execution_economic_conflict")
    raw_exp = top_inst.get("expiration_ymd")
    if raw_exp not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            raise ValueError("trade_execution_economic_conflict")
        norm_exp = normalize_contract_expiration(raw_exp)
        if not norm_exp or (nested_inst.get("expiration_ymd") and norm_exp != nested_inst.get("expiration_ymd")):
            raise ValueError("trade_execution_economic_conflict")
    raw_mult = top_inst.get("multiplier")
    if raw_mult not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            raise ValueError("trade_execution_economic_conflict")
        try:
            norm_mult = canonical_decimal(str(raw_mult) if isinstance(raw_mult, float) else raw_mult)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if (
            norm_mult is None
            or Decimal(norm_mult) <= 0
            or Decimal(norm_mult) != Decimal(norm_mult).to_integral_value()
            or (nested_inst.get("multiplier") is not None and norm_mult != nested_inst.get("multiplier"))
        ):
            raise ValueError("trade_execution_economic_conflict")
    if "deliverable" in top_inst and top_inst.get("deliverable") is not None:
        if nested_inst.get("asset_type") == "stock":
            raise ValueError("trade_execution_economic_conflict")
        top_deliv = top_inst.get("deliverable")
        if not isinstance(top_deliv, Mapping):
            raise ValueError("trade_execution_economic_conflict")
        norm_deliv = dict(top_deliv)
        for num_key in ("quantity", "amount", "multiplier", "ratio"):
            if num_key in norm_deliv and norm_deliv[num_key] not in (None, ""):
                try:
                    raw_num = norm_deliv[num_key]
                    norm_deliv[num_key] = canonical_decimal(str(raw_num) if isinstance(raw_num, float) else raw_num)
                except ValueError:
                    raise ValueError("trade_execution_economic_conflict") from None
        if norm_deliv != nested_inst.get("deliverable"):
            raise ValueError("trade_execution_economic_conflict")


def _is_legal_split_quantity_allocation(
    raw_payload: Mapping[str, Any],
    *,
    expected_qty: str | None,
    allocated_qty: str | None,
    asset_type: str = "option",
) -> bool:
    if not expected_qty or not allocated_qty:
        return False
    completion = raw_payload.get("broker_deal_completion")
    if not isinstance(completion, Mapping) or not completion:
        return False
    exp_dec = _safe_finite_decimal(expected_qty)
    alloc_dec = _safe_finite_decimal(allocated_qty)
    comp_exp = _safe_finite_decimal(completion.get("expected_contracts"))
    comp_alloc = _safe_finite_decimal(completion.get("allocated_contracts"))
    if not (
        exp_dec is not None
        and alloc_dec is not None
        and comp_exp == exp_dec
        and comp_alloc == alloc_dec
        and alloc_dec > 0
        and alloc_dec <= exp_dec
    ):
        return False
    is_option = str(asset_type or "option").strip().lower() == "option"
    if is_option and alloc_dec != alloc_dec.to_integral_value():
        return False
    split_count = completion.get("split_count")
    if split_count is not None:
        if type(split_count) is not int or split_count <= 0:
            return False
    split_index = completion.get("split_index")
    if split_index is not None:
        if type(split_index) is not int or split_index <= 0:
            return False
        if split_count is not None and split_index > split_count:
            return False
    if split_count is not None:
        if split_count == 1:
            if alloc_dec != exp_dec:
                return False
        else:
            if alloc_dec >= exp_dec:
                return False
            if is_option and (exp_dec - alloc_dec) < Decimal(split_count - 1):
                return False
    elif split_index is not None and split_index > 1:
        if alloc_dec >= exp_dec:
            return False
    return True


_FLAT_OPTION_CODE_KEYS = (
    "code",
    "stock_code",
    "option_code",
    "contract_code",
    "option_contract_code",
)
_FLAT_SYMBOL_KEYS = (
    "symbol",
    "underlying",
    "underlier",
    "underlying_symbol",
    "owner_symbol",
    "owner_stock_code",
    "owner_stock_code_full",
    "underlying_stock_code",
    "owner_code",
    "underlying_code",
)
_FLAT_OPTION_TYPE_KEYS = ("option_type", "right", "put_call", "call_or_put")
_FLAT_STRIKE_KEYS = ("strike", "strike_price")
_FLAT_EXPIRATION_KEYS = ("expiration_ymd", "expiration", "expiry", "expiry_date")
_FLAT_MULTIPLIER_KEYS_OPTION = ("multiplier", "contract_multiplier", "lot_size")
_FLAT_MULTIPLIER_KEYS_STOCK = ("multiplier", "contract_multiplier")
_FLAT_CURRENCY_KEYS = ("currency", "currency_code", "ccy")
_FLAT_ASSET_TYPE_KEYS = ("asset_type", "security_type", "stock_type", "sec_type")
_FLAT_DEAL_NAMESPACE_KEYS = (
    "external_id_namespace",
    "execution_id_namespace",
    "deal_id_namespace",
    "external_execution_namespace",
)
_FLAT_ORDER_NAMESPACE_KEYS = ("external_order_namespace", "order_id_namespace")


def _assert_flat_contract_fields_match(
    raw_payload: Mapping[str, Any],
    normalized_execution: Mapping[str, Any],
    *,
    trusted_symbol_aliases: Mapping[str, str] | None = None,
    persisted: bool = False,
) -> None:
    """Reconcile all explicit flat contract fields against each other and execution_input.instrument_ref."""
    effective_aliases: dict[str, str] = {}
    if persisted:
        stored_aliases = raw_payload.get("_normalized_symbol_aliases")
        if isinstance(stored_aliases, Mapping):
            for raw_key, raw_val in stored_aliases.items():
                if raw_key not in (None, "") and raw_val not in (None, ""):
                    effective_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    if isinstance(trusted_symbol_aliases, Mapping):
        for raw_key, raw_val in trusted_symbol_aliases.items():
            if raw_key not in (None, "") and raw_val not in (None, ""):
                effective_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    aliases_arg = effective_aliases or None

    nested_inst = (
        normalized_execution.get("instrument_ref")
        if isinstance(normalized_execution.get("instrument_ref"), Mapping)
        else {}
    )
    nested_asset_type = str(nested_inst.get("asset_type") or "").strip().lower()
    nested_raw_symbol = str(nested_inst.get("symbol") or "").strip().upper()
    nested_symbol = (
        canonical_symbol(nested_raw_symbol, symbol_aliases=aliases_arg)
        or canonical_contract_symbol(nested_raw_symbol)
        or nested_raw_symbol
    )
    nested_market = str(nested_inst.get("market") or "").strip().upper()
    nested_option_type = str(nested_inst.get("option_type") or "").strip().lower()
    nested_strike = nested_inst.get("strike")
    nested_expiration = normalize_contract_expiration(nested_inst.get("expiration_ymd"))
    nested_multiplier = nested_inst.get("multiplier")
    nested_source_code = str(nested_inst.get("source_code") or "").strip().upper()
    nested_currencies = {
        normalize_currency(ccy)
        for ccy in (nested_inst.get("currency"), normalized_execution.get("currency"))
        if ccy not in (None, "")
    }

    parsed_asset_types: set[str] = set()
    parsed_symbols: set[str] = set()
    parsed_markets: set[str] = set()
    parsed_option_types: set[str] = set()
    parsed_strikes: set[str] = set()
    parsed_expirations: set[str] = set()
    parsed_multipliers: set[str] = set()
    parsed_currencies: set[str] = set()

    def _consume_option_code(raw_code: str, opt_info: Mapping[str, Any]) -> None:
        parsed_asset_types.add("option")
        ident = resolve_symbol_identity(raw_code, symbol_aliases=aliases_arg)
        sym = (
            ident.canonical
            if ident is not None
            else canonical_symbol(opt_info.get("option_code_root"), symbol_aliases=aliases_arg)
        )
        if not sym:
            raise ValueError("trade_execution_economic_conflict")
        parsed_symbols.add(sym)
        if opt_info.get("option_code_market"):
            parsed_markets.add(str(opt_info["option_code_market"]).strip().upper())
        if opt_info.get("option_type"):
            parsed_option_types.add(str(opt_info["option_type"]).strip().lower())
        if opt_info.get("strike"):
            parsed_strikes.add(str(opt_info["strike"]))
        if opt_info.get("expiration_ymd"):
            parsed_expirations.add(str(opt_info["expiration_ymd"]))

    for at_key in _FLAT_ASSET_TYPE_KEYS:
        raw_val = raw_payload.get(at_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            raise ValueError("trade_execution_economic_conflict")
        kind = raw_val.strip().lower().rsplit(".", 1)[-1]
        allowed = (
            {"stock": "stock", "etf": "stock", "equity": "stock", "option": "option"}
            if at_key == "asset_type"
            else {"stock": "stock", "etf": "stock", "equity": "stock", "option": "option", "drvt": "option"}
        )
        norm_at = allowed.get(kind)
        if norm_at is None:
            raise ValueError("trade_execution_economic_conflict")
        parsed_asset_types.add(norm_at)

    for code_key in _FLAT_OPTION_CODE_KEYS:
        raw_val = raw_payload.get(code_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            raise ValueError("trade_execution_economic_conflict")
        opt_info = _parse_futu_option_code(raw_val)
        if opt_info:
            _consume_option_code(raw_val, opt_info)
        elif code_key in {"option_code", "contract_code", "option_contract_code"}:
            upper = raw_val.strip().upper()
            if not (nested_source_code and upper == nested_source_code):
                raise ValueError("trade_execution_economic_conflict")
        else:
            upper = raw_val.strip().upper()
            ident = resolve_symbol_identity(raw_val, symbol_aliases=aliases_arg)
            if ident is not None:
                parsed_symbols.add(ident.canonical)
                if upper.startswith(("US.", "HK.", "SH.", "SZ.")) or upper.endswith((".HK", ".US")):
                    parsed_markets.add(ident.market)
            elif not (upper and upper in {nested_source_code, nested_raw_symbol}):
                raise ValueError("trade_execution_economic_conflict")

    for sym_key in _FLAT_SYMBOL_KEYS:
        raw_val = raw_payload.get(sym_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            raise ValueError("trade_execution_economic_conflict")
        opt_info = _parse_futu_option_code(raw_val)
        if opt_info:
            _consume_option_code(raw_val, opt_info)
            continue
        upper = raw_val.strip().upper()
        ident = resolve_symbol_identity(raw_val, symbol_aliases=aliases_arg)
        if ident is not None:
            parsed_symbols.add(ident.canonical)
            if upper.startswith(("US.", "HK.", "SH.", "SZ.")) or upper.endswith((".HK", ".US")):
                parsed_markets.add(ident.market)
        elif nested_raw_symbol and upper == nested_raw_symbol:
            parsed_symbols.add(nested_symbol)
        else:
            raise ValueError("trade_execution_economic_conflict")

    for opt_key in _FLAT_OPTION_TYPE_KEYS:
        raw_val = raw_payload.get(opt_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            raise ValueError("trade_execution_economic_conflict")
        candidate = raw_val.strip().rsplit(".", 1)[-1]
        try:
            norm_opt = normalize_option_type(candidate, strict=True)
        except Exception:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_opt not in {"put", "call"}:
            raise ValueError("trade_execution_economic_conflict")
        parsed_option_types.add(norm_opt)

    for strike_key in _FLAT_STRIKE_KEYS:
        raw_val = raw_payload.get(strike_key)
        if raw_val in (None, ""):
            continue
        try:
            norm_strike = canonical_decimal(str(raw_val) if isinstance(raw_val, float) else raw_val)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_strike is None or Decimal(norm_strike) <= 0:
            raise ValueError("trade_execution_economic_conflict")
        parsed_strikes.add(norm_strike)

    for exp_key in _FLAT_EXPIRATION_KEYS:
        raw_val = raw_payload.get(exp_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool):
            raise ValueError("trade_execution_economic_conflict")
        norm_exp = normalize_contract_expiration(raw_val)
        if not norm_exp:
            raise ValueError("trade_execution_economic_conflict")
        parsed_expirations.add(norm_exp)

    raw_market = raw_payload.get("market")
    if raw_market not in (None, ""):
        if isinstance(raw_market, bool) or not isinstance(raw_market, str):
            raise ValueError("trade_execution_economic_conflict")
        norm_market = raw_market.strip().upper()
        if norm_market:
            parsed_markets.add(norm_market)

    mult_keys = _FLAT_MULTIPLIER_KEYS_STOCK if nested_asset_type == "stock" else _FLAT_MULTIPLIER_KEYS_OPTION
    for mult_key in mult_keys:
        raw_val = raw_payload.get(mult_key)
        if raw_val in (None, ""):
            continue
        try:
            norm_mult = canonical_decimal(str(raw_val) if isinstance(raw_val, float) else raw_val)
        except ValueError:
            raise ValueError("trade_execution_economic_conflict") from None
        if norm_mult is None or Decimal(norm_mult) <= 0 or Decimal(norm_mult) != Decimal(norm_mult).to_integral_value():
            raise ValueError("trade_execution_economic_conflict")
        parsed_multipliers.add(norm_mult)

    for ccy_key in _FLAT_CURRENCY_KEYS:
        raw_val = raw_payload.get(ccy_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            raise ValueError("trade_execution_economic_conflict")
        try:
            norm_ccy = normalize_currency(raw_val)
        except Exception:
            raise ValueError("trade_execution_economic_conflict") from None
        if not norm_ccy:
            raise ValueError("trade_execution_economic_conflict")
        parsed_currencies.add(norm_ccy)

    if len(parsed_asset_types) > 1 or (
        parsed_asset_types and nested_asset_type and next(iter(parsed_asset_types)) != nested_asset_type
    ):
        raise ValueError("trade_execution_economic_conflict")
    if nested_asset_type == "stock" and (
        parsed_option_types or parsed_strikes or parsed_expirations or parsed_multipliers
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_symbols) > 1 or (
        parsed_symbols and nested_symbol and next(iter(parsed_symbols)) != nested_symbol
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_markets) > 1 or (
        parsed_markets and nested_market and next(iter(parsed_markets)) != nested_market
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_option_types) > 1 or (
        parsed_option_types and nested_option_type and next(iter(parsed_option_types)) != nested_option_type
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_strikes) > 1 or (
        parsed_strikes and nested_strike is not None and next(iter(parsed_strikes)) != nested_strike
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_expirations) > 1 or (
        parsed_expirations and nested_expiration and next(iter(parsed_expirations)) != nested_expiration
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_multipliers) > 1 or (
        parsed_multipliers and nested_multiplier is not None and next(iter(parsed_multipliers)) != nested_multiplier
    ):
        raise ValueError("trade_execution_economic_conflict")
    if len(parsed_currencies) > 1 or (
        parsed_currencies and nested_currencies and not parsed_currencies.issubset(nested_currencies)
    ):
        raise ValueError("trade_execution_economic_conflict")


def _assert_top_level_namespace_aliases_match(
    raw_payload: Mapping[str, Any],
    normalized_execution: Mapping[str, Any],
    *,
    require_same_deal_namespace: bool = False,
) -> None:
    nested_deal_ns = str(normalized_execution.get("external_id_namespace") or "").strip()
    top_deal_ns: set[str] = set()
    for ns_key in _FLAT_DEAL_NAMESPACE_KEYS:
        raw_ns = raw_payload.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            raise ValueError("trade_execution_identity_conflict")
        norm_ns = raw_ns.strip()
        if norm_ns:
            top_deal_ns.add(norm_ns)
    if len(top_deal_ns) > 1 or (
        require_same_deal_namespace
        and len(top_deal_ns) == 1
        and nested_deal_ns
        and next(iter(top_deal_ns)) != nested_deal_ns
    ):
        raise ValueError("trade_execution_identity_conflict")

    nested_order_ns = str(normalized_execution.get("external_order_namespace") or "").strip()
    top_order_ns: set[str] = set()
    for ns_key in _FLAT_ORDER_NAMESPACE_KEYS:
        raw_ns = raw_payload.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            raise ValueError("trade_execution_economic_conflict")
        norm_ns = raw_ns.strip()
        if norm_ns:
            top_order_ns.add(norm_ns)
    if len(top_order_ns) > 1 or (len(top_order_ns) == 1 and next(iter(top_order_ns)) != nested_order_ns):
        raise ValueError("trade_execution_economic_conflict")


def _assert_top_level_standard_execution_matches(
    raw_payload: Mapping[str, Any],
    normalized_execution: Mapping[str, Any],
    *,
    outer_effect: str = "",
    persisted: bool = False,
    trusted_symbol_aliases: Mapping[str, str] | None = None,
) -> None:
    """Reject economic or identity contradictions when top-level raw_payload also carries a standard declaration."""
    if not isinstance(raw_payload, Mapping) or not isinstance(raw_payload.get("execution_input"), Mapping):
        return
    effective_aliases: dict[str, str] = {}
    if persisted:
        stored_aliases = raw_payload.get("_normalized_symbol_aliases")
        if isinstance(stored_aliases, Mapping):
            for raw_key, raw_val in stored_aliases.items():
                if raw_key not in (None, "") and raw_val not in (None, ""):
                    effective_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    if isinstance(trusted_symbol_aliases, Mapping):
        for raw_key, raw_val in trusted_symbol_aliases.items():
            if raw_key not in (None, "") and raw_val not in (None, ""):
                effective_aliases[str(raw_key).strip().upper()] = str(raw_val).strip().upper()
    aliases_arg = effective_aliases or None

    has_full_top_standard = _has_top_level_standard_execution_declaration(raw_payload)
    _assert_top_level_namespace_aliases_match(
        raw_payload,
        normalized_execution,
        require_same_deal_namespace=has_full_top_standard,
    )
    _assert_flat_contract_fields_match(
        raw_payload,
        normalized_execution,
        trusted_symbol_aliases=aliases_arg,
        persisted=persisted,
    )
    if not has_full_top_standard:
        # Partial or plain outer wrapper: check only explicitly supplied top-level fields.
        if "instrument_ref" in raw_payload:
            _assert_partial_instrument_ref_matches(
                raw_payload.get("instrument_ref"),
                normalized_execution.get("instrument_ref")
                if isinstance(normalized_execution.get("instrument_ref"), Mapping)
                else {},
                trusted_symbol_aliases=aliases_arg,
            )
        nested_order_id = str(normalized_execution.get("external_order_id") or "").strip()
        raw_ext_order = raw_payload.get("external_order_id")
        if isinstance(raw_ext_order, bool):
            raise ValueError("trade_execution_economic_conflict")
        top_ext_order = str(raw_ext_order or "").strip()
        if top_ext_order and top_ext_order != nested_order_id:
            raise ValueError("trade_execution_economic_conflict")
        raw_top_effect_val = raw_payload.get("position_effect")
        if raw_top_effect_val not in (None, ""):
            raw_top_effect = normalize_position_effect(raw_top_effect_val)
            if raw_top_effect is None:
                raise ValueError("trade_execution_economic_conflict")
            if raw_top_effect in {"open", "close"}:
                if outer_effect in {"open", "close"} and outer_effect != raw_top_effect:
                    raise ValueError("trade_execution_economic_conflict")
                exec_effect = normalize_position_effect(normalized_execution.get("position_effect"))
                if exec_effect in {"open", "close"} and exec_effect != raw_top_effect:
                    raise ValueError("trade_execution_economic_conflict")
        _assert_top_level_economic_aliases_match(raw_payload, normalized_execution)
        parsed_sides: set[str] = set()
        for side_key in ("side", "trd_side", "trade_side"):
            raw_side = raw_payload.get(side_key)
            if raw_side in (None, ""):
                continue
            if isinstance(raw_side, bool):
                raise ValueError("trade_execution_economic_conflict")
            norm_side = normalize_trade_side(raw_side)
            if norm_side is None:
                raise ValueError("trade_execution_economic_conflict")
            parsed_sides.add(norm_side)
        if len(parsed_sides) > 1 or (
            len(parsed_sides) == 1
            and normalized_execution.get("side")
            and next(iter(parsed_sides)) != normalized_execution.get("side")
        ):
            raise ValueError("trade_execution_economic_conflict")
        raw_occurred = raw_payload.get("occurred_at_utc")
        if raw_occurred not in (None, ""):
            try:
                norm_occurred = canonical_utc_instant(raw_occurred)
            except ValueError:
                raise ValueError("trade_execution_economic_conflict") from None
            if (
                normalized_execution.get("occurred_at_utc")
                and norm_occurred != normalized_execution.get("occurred_at_utc")
            ):
                time_prov = raw_payload.get("trade_time_correction_provenance")
                top_ms = execution_instant_milliseconds(norm_occurred)
                if not (
                    persisted
                    and isinstance(time_prov, Mapping)
                    and type(time_prov.get("after_trade_time_ms")) is int
                    and top_ms == time_prov.get("after_trade_time_ms")
                ):
                    raise ValueError("trade_execution_economic_conflict")
        raw_unit = raw_payload.get("quantity_unit")
        if raw_unit not in (None, ""):
            if isinstance(raw_unit, bool) or not isinstance(raw_unit, str):
                raise ValueError("trade_execution_economic_conflict")
            if (
                normalized_execution.get("quantity_unit")
                and raw_unit.strip().lower() != str(normalized_execution.get("quantity_unit")).strip().lower()
            ):
                raise ValueError("trade_execution_economic_conflict")
        raw_dtype = raw_payload.get("data_type")
        if raw_dtype not in (None, ""):
            if isinstance(raw_dtype, bool) or not isinstance(raw_dtype, str):
                raise ValueError("trade_execution_economic_conflict")
            if (
                normalized_execution.get("data_type")
                and raw_dtype.strip().lower() != str(normalized_execution.get("data_type")).strip().lower()
            ):
                raise ValueError("trade_execution_economic_conflict")
        return

    top_payload = {key: value for key, value in raw_payload.items() if key != "execution_input"}
    if persisted:
        # Controlled late order enrichment updates order_id + external_order_namespace + execution_input,
        # leaving pre-enrichment top-level external_order_id as None.
        if (
            top_payload.get("external_order_id") in (None, "")
            and _order_identity_was_enriched_after_freeze(raw_payload)
            and raw_payload.get("order_id") not in (None, "")
        ):
            top_payload["external_order_id"] = str(raw_payload["order_id"]).strip()
    top_norm = (
        normalize_execution_input(top_payload, source_payload=raw_payload)
        if top_payload.get("schema_version") not in (None, "")
        else normalize_persisted_execution_input(top_payload, source_payload=raw_payload)
    )
    if top_norm["errors"]:
        raise ValueError(
            f"trade_execution_input_invalid:{','.join(dict.fromkeys(top_norm['errors']))}"
        )
    if execution_identity_from_input(top_norm) != execution_identity_from_input(normalized_execution):
        raise ValueError("trade_execution_identity_conflict")
    top_content = execution_economic_content(top_norm)
    nested_content = execution_economic_content(normalized_execution)
    top_econ = dict(top_content["economic"])
    nested_econ = dict(nested_content["economic"])
    is_legal_split = False
    nested_inst_for_split = (
        normalized_execution.get("instrument_ref")
        if isinstance(normalized_execution.get("instrument_ref"), Mapping)
        else {}
    )
    split_asset_type = normalize_asset_type(nested_inst_for_split.get("asset_type")) or "option"
    if top_econ.get("quantity") != nested_econ.get("quantity"):
        if _is_legal_split_quantity_allocation(
            raw_payload,
            expected_qty=nested_econ.get("quantity"),
            allocated_qty=top_econ.get("quantity"),
            asset_type=split_asset_type,
        ):
            is_legal_split = True
            top_econ.pop("quantity", None)
            nested_econ.pop("quantity", None)
        else:
            raise ValueError("trade_execution_economic_conflict")
    if persisted and top_econ.get("occurred_at_utc") != nested_econ.get("occurred_at_utc"):
        time_prov = raw_payload.get("trade_time_correction_provenance")
        top_ms = execution_instant_milliseconds(top_econ.get("occurred_at_utc"))
        if (
            isinstance(time_prov, Mapping)
            and type(time_prov.get("after_trade_time_ms")) is int
            and top_ms == time_prov.get("after_trade_time_ms")
        ):
            top_econ.pop("occurred_at_utc", None)
            nested_econ.pop("occurred_at_utc", None)
    if aliases_arg and top_econ != nested_econ:
        top_inst_econ = dict(top_econ.get("instrument") or {})
        nested_inst_econ = dict(nested_econ.get("instrument") or {})
        top_sym = top_inst_econ.get("symbol")
        nested_sym = nested_inst_econ.get("symbol")
        if top_sym and nested_sym and top_sym != nested_sym:
            top_res = canonical_symbol(top_sym, symbol_aliases=aliases_arg)
            nested_res = canonical_symbol(nested_sym, symbol_aliases=aliases_arg)
            if top_res and top_res == nested_res:
                top_inst_econ["symbol"] = top_res
                nested_inst_econ["symbol"] = nested_res
                top_econ["instrument"] = top_inst_econ
                nested_econ["instrument"] = nested_inst_econ
    if top_econ != nested_econ:
        raise ValueError("trade_execution_economic_conflict")
    # Missing -> present association enrichment (late order binding / inbox claim enrichment) is allowed;
    # conflicting values or erasing an explicitly declared top-level order ID / position_effect is forbidden.
    top_assoc = top_content["associations"]
    nested_assoc = nested_content["associations"]
    for assoc_key in ("external_order_namespace", "external_order_id", "position_effect"):
        top_val = top_assoc.get(assoc_key)
        nested_val = nested_assoc.get(assoc_key)
        if top_val is not None and top_val != nested_val:
            if (
                assoc_key == "position_effect"
                and nested_val is None
                and top_val in {"open", "close"}
                and is_legal_split
            ):
                continue
            raise ValueError("trade_execution_economic_conflict")
    if (
        top_norm.get("quantity_unit") != normalized_execution.get("quantity_unit")
        or top_norm.get("data_type") != normalized_execution.get("data_type")
    ):
        raise ValueError("trade_execution_economic_conflict")
    _assert_top_level_economic_aliases_match(raw_payload, normalized_execution)
    top_effect = normalize_position_effect(top_norm.get("position_effect"))
    if top_effect in {"open", "close"} and outer_effect in {"open", "close"} and outer_effect != top_effect:
        raise ValueError("trade_execution_economic_conflict")


def _assert_raw_nested_execution_matches_dto(
    raw_nested_exec: Mapping[str, Any],
    normalized_dto_execution: Mapping[str, Any],
    *,
    outer_effect: str = "",
    trusted_symbol_aliases: Mapping[str, str] | None = None,
) -> None:
    """Reject economic or order-identity contradictions between raw_payload['execution_input'] and deal.execution_input."""
    nested_explicit_errors = list(raw_nested_exec.get("errors") or [])
    if nested_explicit_errors:
        raise ValueError(
            f"trade_execution_input_invalid:{','.join(dict.fromkeys(nested_explicit_errors))}"
        )
    nested_norm = (
        normalize_persisted_execution_input(raw_nested_exec)
        if raw_nested_exec.get("schema_version") in (None, "")
        else normalize_execution_input(raw_nested_exec)
    )
    if nested_norm["errors"]:
        raise ValueError(
            f"trade_execution_input_invalid:{','.join(dict.fromkeys(nested_norm['errors']))}"
        )
    nested_compare = copy.deepcopy(nested_norm)
    nested_inst = nested_compare.get("instrument_ref")
    dto_inst = normalized_dto_execution.get("instrument_ref")
    if isinstance(nested_inst, dict) and isinstance(dto_inst, Mapping):
        nested_sym = str(nested_inst.get("symbol") or "").strip().upper()
        dto_sym = str(dto_inst.get("symbol") or "").strip().upper()
        if nested_sym and dto_sym and nested_sym != dto_sym:
            resolved_nested = canonical_symbol(nested_sym, symbol_aliases=trusted_symbol_aliases or None)
            if resolved_nested and resolved_nested == dto_sym:
                nested_inst["symbol"] = dto_sym
    require_same_execution(nested_compare, dict(normalized_dto_execution))
    _assert_top_level_namespace_aliases_match(
        raw_nested_exec,
        normalized_dto_execution,
        require_same_deal_namespace=True,
    )
    _assert_flat_contract_fields_match(
        raw_nested_exec,
        normalized_dto_execution,
        trusted_symbol_aliases=trusted_symbol_aliases,
    )
    _assert_top_level_economic_aliases_match(raw_nested_exec, normalized_dto_execution)
    parsed_nested_sides: set[str] = set()
    for side_key in ("side", "trd_side", "trade_side"):
        raw_side = raw_nested_exec.get(side_key)
        if raw_side in (None, ""):
            continue
        if isinstance(raw_side, bool):
            raise ValueError("trade_execution_economic_conflict")
        norm_side = normalize_trade_side(raw_side)
        if norm_side is None:
            raise ValueError("trade_execution_economic_conflict")
        parsed_nested_sides.add(norm_side)
    if len(parsed_nested_sides) > 1 or (
        len(parsed_nested_sides) == 1
        and normalized_dto_execution.get("side")
        and next(iter(parsed_nested_sides)) != normalized_dto_execution.get("side")
    ):
        raise ValueError("trade_execution_economic_conflict")
    # Explicit source position_effect cannot be flipped or erased via an intermediate None DTO.
    nested_effect = normalize_position_effect(nested_norm.get("position_effect"))
    dto_effect = normalize_position_effect(normalized_dto_execution.get("position_effect"))
    if nested_effect in {"open", "close"}:
        if outer_effect in {"open", "close"} and outer_effect != nested_effect:
            raise ValueError("trade_execution_economic_conflict")
        if dto_effect != nested_effect:
            raise ValueError("trade_execution_economic_conflict")
    # Controlled late order enrichment allows missing->present order binding, never erasing an existing order ID.
    nested_order_id = str(nested_norm.get("external_order_id") or "").strip()
    nested_order_ns = str(nested_norm.get("external_order_namespace") or "").strip()
    dto_order_id = str(normalized_dto_execution.get("external_order_id") or "").strip()
    dto_order_ns = str(normalized_dto_execution.get("external_order_namespace") or "").strip()
    if nested_order_id and not dto_order_id:
        raise ValueError("trade_execution_economic_conflict")
    if nested_order_ns and not dto_order_ns:
        raise ValueError("trade_execution_economic_conflict")
    nested_order_by_ns, nested_order_conflict = stored_order_identities_by_namespace(raw_nested_exec)
    if nested_order_conflict:
        raise ValueError("trade_execution_economic_conflict")
    if dto_order_ns and any(ns != dto_order_ns and vals for ns, vals in nested_order_by_ns.items()):
        raise ValueError("trade_execution_economic_conflict")
    if dto_order_id:
        eff_dto_ns = dto_order_ns or "futu.order"
        if any(val != dto_order_id for val in nested_order_by_ns.get(eff_dto_ns, set())):
            raise ValueError("trade_execution_economic_conflict")


def _trade_event_from_normalized_deal(
    deal: Any,
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> TradeEvent:
    trade_side = normalize_trade_side(getattr(deal, "side", None)) or ""
    position_effect = normalize_position_effect(getattr(deal, "position_effect", None)) or ""
    raw_input = dict(getattr(deal, "raw_payload", {}) or {})
    raw_payload = (
        strip_retired_combo_yield_attribution(raw_input)
        if position_effect == "open"
        else strip_retired_strategy_metadata(raw_input)
    )
    # Never trust caller-supplied _normalized_symbol_aliases or mutable DTO diagnostics;
    # verify symbol aliases strictly against trusted runtime config at the write boundary.
    raw_payload.pop("_normalized_symbol_aliases", None)
    trusted_symbol_aliases = _resolve_trusted_symbol_aliases(
        symbol_aliases=symbol_aliases,
        config=config,
    )
    raw_payload.pop("fields", None)
    event_type = _event_type_from_position_effect(position_effect, raw_payload=raw_payload)
    outer_effect = (
        "close"
        if event_type in {"close", "expire_close", "assignment", "exercise"}
        else event_type
    )
    execution_id = broker_execution_identity(deal)
    standard_input = raw_payload.get("schema_version") == "trade_execution.v1" or any(
        key in raw_payload for key in ("instrument_ref", "broker_account_ref", "execution_input")
    )
    canonical_execution_for_storage: dict[str, Any] | None = None
    if standard_input or execution_id:
        execution = getattr(deal, "execution_input", None) or raw_payload.get("execution_input") or raw_payload
        if execution_source_identity_conflicts(raw_payload, execution):
            raise ValueError("trade_execution_identity_conflict")
        raw_nested_exec = raw_input.get("execution_input")
        if raw_nested_exec not in (None, {}) and not isinstance(raw_nested_exec, Mapping):
            raise ValueError("trade_execution_identity_conflict")
        if isinstance(raw_nested_exec, Mapping) and raw_nested_exec is not execution:
            if execution_source_identity_conflicts(raw_nested_exec, execution):
                raise ValueError("trade_execution_identity_conflict")
            nested_exec_id = execution_identity_from_input(raw_nested_exec)
            if nested_exec_id and execution_id and nested_exec_id != execution_id:
                raise ValueError("trade_execution_identity_conflict")
        if is_invalid_physical_account_value(getattr(deal, "futu_account_id", None)):
            raise ValueError("trade_execution_identity_conflict")
        # Revalidate source economics before any write; split DTO quantities are allocations.
        normalized_execution = normalize_execution_input(execution)
        errors = list(normalized_execution["errors"])
        errors.extend(execution.get("errors") or [])
        if errors:
            raise ValueError(f"trade_execution_input_invalid:{','.join(dict.fromkeys(errors))}")
        if trusted_symbol_aliases and isinstance(normalized_execution.get("instrument_ref"), dict):
            norm_sym = str(normalized_execution["instrument_ref"].get("symbol") or "").strip().upper()
            canon_sym = canonical_symbol(norm_sym, symbol_aliases=trusted_symbol_aliases)
            if norm_sym and canon_sym and canon_sym != norm_sym:
                normalized_execution["instrument_ref"]["symbol"] = canon_sym
        canonical_execution_for_storage = copy.deepcopy(dict(execution))
        if (
            isinstance(canonical_execution_for_storage.get("instrument_ref"), dict)
            and isinstance(normalized_execution.get("instrument_ref"), Mapping)
            and normalized_execution["instrument_ref"].get("symbol")
        ):
            canonical_execution_for_storage["instrument_ref"]["symbol"] = normalized_execution["instrument_ref"]["symbol"]
        execution_ref = (
            execution.get("broker_account_ref")
            if isinstance(execution, Mapping) and isinstance(execution.get("broker_account_ref"), Mapping)
            else {}
        )
        exec_broker = normalize_broker(
            execution_ref.get("broker_id")
            or getattr(deal, "broker", None)
            or raw_payload.get("broker")
        )
        exec_physical = str(execution_ref.get("external_account_id") or "").strip()
        declared_labels = (
            getattr(deal, "internal_account", None),
            raw_payload.get("internal_account"),
            raw_payload.get("account_label"),
            raw_input.get("internal_account"),
            raw_input.get("account_label"),
            execution_ref.get("account_label"),
        )
        _assert_synonymous_broker_account_refs_match(
            execution_ref,
            raw_input,
            raw_payload,
            raw_nested_exec if isinstance(raw_nested_exec, Mapping) else None,
            declared_account_labels=declared_labels,
        )
        incoming_physical_ids = _event_physical_account_ids(
            broker=exec_broker,
            raw_payload=raw_payload,
            ref_map=execution_ref,
            event_id="",
            futu_account_id=getattr(deal, "futu_account_id", None),
            internal_accounts=declared_labels,
            extra_raw_payload=raw_input,
        )
        if isinstance(raw_nested_exec, Mapping) and raw_nested_exec is not execution:
            incoming_physical_ids.update(
                _event_physical_account_ids(
                    broker=exec_broker,
                    raw_payload=raw_nested_exec,
                    ref_map=execution_ref,
                    event_id="",
                    internal_accounts=declared_labels,
                )
            )
        if len(incoming_physical_ids) > 1 or (
            exec_physical and any(pid != exec_physical for pid in incoming_physical_ids)
        ):
            raise ValueError("trade_execution_identity_conflict")
        if isinstance(raw_nested_exec, Mapping) and raw_nested_exec and raw_nested_exec is not execution:
            _assert_raw_nested_execution_matches_dto(
                raw_nested_exec,
                normalized_execution,
                outer_effect=outer_effect,
                trusted_symbol_aliases=trusted_symbol_aliases or None,
            )
        _assert_top_level_standard_execution_matches(
            raw_input,
            normalized_execution,
            outer_effect=outer_effect,
            trusted_symbol_aliases=trusted_symbol_aliases or None,
        )
    canonical_underlying = canonical_contract_symbol(
        getattr(deal, "symbol", ""),
        symbol_aliases=trusted_symbol_aliases or None,
    )
    persisted_aliases = _persisted_symbol_aliases_from_raw_input(
        raw_input,
        canonical_target=canonical_underlying,
        trusted_symbol_aliases=trusted_symbol_aliases,
    )
    if persisted_aliases:
        raw_payload["_normalized_symbol_aliases"] = persisted_aliases
    source_deal_id = str(getattr(deal, "deal_id", "") or "").strip()
    event_id = broker_external_event_key(deal)
    raw_payload.setdefault("source_type", "broker_trade_event")
    raw_payload.setdefault("source", "api")
    if source_deal_id:
        raw_payload.setdefault("source_deal_id", source_deal_id)
    futu_account_id = str(getattr(deal, "futu_account_id", "") or "").strip()
    existing_raw_physical = str(raw_payload.get("futu_account_id") or "").strip()
    if (standard_input or execution_id) and futu_account_id and existing_raw_physical and futu_account_id != existing_raw_physical:
        raise ValueError("trade_execution_identity_conflict")
    if futu_account_id:
        raw_payload.setdefault("futu_account_id", futu_account_id)
    if event_id:
        raw_payload.setdefault("external_event_key", event_id)
    if execution_id:
        raw_payload["execution_id"] = execution_id
        raw_payload["execution_input"] = (
            canonical_execution_for_storage
            if canonical_execution_for_storage is not None
            else dict(deal.execution_input)
        )
    raw_payload.setdefault("side", trade_side)
    order_id = str(getattr(deal, "order_id", "") or "").strip()
    existing_raw_order = str(raw_payload.get("order_id") or "").strip()
    if (standard_input or execution_id) and order_id and existing_raw_order and order_id != existing_raw_order:
        raise ValueError("trade_execution_economic_conflict")
    if order_id:
        raw_payload.setdefault("order_id", order_id)
    multiplier_source = str(getattr(deal, "multiplier_source", "") or "").strip()
    if multiplier_source:
        raw_payload.setdefault("multiplier_source", multiplier_source)
        diagnostics = getattr(deal, "normalization_diagnostics", {}) or {}
        multiplier_diagnostics = diagnostics.get("multiplier_resolution")
        if isinstance(multiplier_diagnostics, Mapping):
            multiplier_evidence = multiplier_diagnostics.get(
                "multiplier_evidence"
            )
            if isinstance(multiplier_evidence, Mapping):
                raw_payload.setdefault(
                    "multiplier_evidence",
                    dict(multiplier_evidence),
                )
            evidence_hash = str(
                multiplier_diagnostics.get("multiplier_evidence_hash") or ""
            ).strip()
            if evidence_hash:
                raw_payload.setdefault("multiplier_evidence_hash", evidence_hash)
    event_time_ms = _required_broker_trade_time_ms(deal)
    asset_type = "option"
    quantity_unit = None
    _execution_payload = (
        canonical_execution_for_storage
        if canonical_execution_for_storage is not None
        else (getattr(deal, "execution_input", None) or raw_payload.get("execution_input"))
    )
    if isinstance(_execution_payload, Mapping):
        _instrument_ref = _execution_payload.get("instrument_ref")
        if isinstance(_instrument_ref, Mapping):
            asset_type = normalize_asset_type(_instrument_ref.get("asset_type")) or "option"
        quantity_unit = normalize_quantity_unit(_execution_payload.get("quantity_unit"))
    contract_key = ContractKey.from_values(
        broker=getattr(deal, "broker", None) or "富途",
        account=getattr(deal, "internal_account", None) or "",
        underlying_symbol=canonical_underlying,
        option_type=getattr(deal, "option_type", None) or "",
        strike=getattr(deal, "strike", None),
        expiration_ymd=normalize_contract_expiration(getattr(deal, "expiration_ymd", None)),
        asset_type=asset_type,
    )
    raw_contracts = getattr(deal, "contracts", None)
    if asset_type == "stock" and isinstance(_execution_payload, Mapping):
        raw_contracts = _execution_payload.get("quantity")
    event = TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=event_time_ms,
        contract_key=contract_key,
        contracts=raw_contracts,
        price=float(getattr(deal, "price", 0.0) or 0.0),
        currency=normalize_currency(getattr(deal, "currency", None)),
        source="opend_push",
        multiplier=getattr(deal, "multiplier", None),
        fees=0.0,
        target_lot_id=str(raw_payload.get("target_lot_id") or raw_payload.get("record_id") or "").strip() or None,
        raw_payload=raw_payload,
        asset_type=asset_type,
        quantity_unit=quantity_unit,
    )
    if execution_id and isinstance(raw_payload.get("execution_input"), Mapping):
        _assert_outer_event_matches_execution(
            event,
            raw_payload["execution_input"],
            trusted_symbol_aliases=trusted_symbol_aliases or None,
        )
    return event

def _event_type_from_position_effect(position_effect: str, *, raw_payload: dict[str, Any] | None = None) -> str:
    if position_effect == "open":
        return "open"
    if position_effect == "close":
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        close_type = str(payload.get("close_type") or payload.get("broker_close_type") or "").strip().lower()
        if close_type in {"expire_auto_close", "expire_close", "expiration_close", "expiration_zero_close"}:
            return "expire_close"
        return "close"
    if position_effect in {"adjust", "void"}:
        return position_effect
    return position_effect

def _required_broker_trade_time_ms(deal: Any) -> int:
    raw = getattr(deal, "trade_time_ms", None)
    if raw in (None, ""):
        value = 0
    else:
        try:
            value = int(raw)
        except Exception:
            value = 0
    if value <= 0:
        deal_id = str(getattr(deal, "deal_id", "") or "").strip()
        suffix = f" deal_id={deal_id}" if deal_id else ""
        raise ValueError(f"broker trade event requires positive trade_time_ms; refusing event_time_ms=0{suffix}")
    return value
