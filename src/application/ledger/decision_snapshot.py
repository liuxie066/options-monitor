from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from domain.domain.ledger.economics import opening_lot_net_delivery_price
from domain.domain.decision_state_fingerprint import (
    CURRENT_DECISION_READ_SCHEMA as CURRENT_DECISION_READ_SCHEMA,
    DECISION_STATE_FINGERPRINT_SCHEMA,
    DECISION_STATE_SNAPSHOT_SCHEMA,
    build_decision_state_fingerprint,
    canonical_sha256,
)
from src.application.ledger.projection_verify import compare_projection_lots
from src.application.ledger.combo_membership import (
    resolve_account_combo_memberships,
    validate_combo_group_membership,
)
from src.application.ledger.lifecycle_overlay import (
    resolve_account_lifecycle_overlay,
    resolve_lifecycle_account_rows,
    validate_account_lifecycle_resolution,
)
from src.application.ledger.void_repair import (
    lifecycle_effective_void_target_event_ids,
)
from src.application.ledger.publisher import project_stored_trade_events_to_position_lots
from src.application.ledger.repository_core import with_sqlite_repo_writer_lock
from src.application.ledger.read_model import canonicalize_position_lot_fields


CURRENT_DECISION_SHADOW_SCHEMA = "current_decision_shadow.v1"
CURRENT_DECISION_POSITION_FIELDS = frozenset(
    {
        "account",
        "broker",
        "cash_secured_amount",
        "close_reason",
        "close_type",
        "contracts",
        "contracts_closed",
        "contracts_open",
        "currency",
        "expiration",
        "expiration_ymd",
        "last_action_at",
        "leg_role",
        "multiplier",
        "opened_at",
        "option_type",
        # §7.1: ``position_id`` is retired in favour of ``position_key``.
        "position_key",
        "premium",
        "side",
        "source_event_id",
        "status",
        "strategy",
        "strategy_group_id",
        "strategy_snapshot",
        "strike",
        "symbol",
        "underlying_share_locked",
        "yield_enhancement_mode",
    }
)
CURRENT_DECISION_LIFECYCLE_FIELDS = frozenset(
    {
        "actionable",
        "close_reason",
        "closure_fact",
        "lifecycle_case_id",
        "lifecycle_case_ids",
        "lifecycle_evidence_status",
        "lifecycle_generation_token",
        "lifecycle_reason_codes",
        "lifecycle_state",
        "observation_start_ms",
        "pending_until_ms",
        "reason_state",
        "remaining_contracts_by_lot",
        "reserved_contracts_by_lot",
        "resolved_contracts_by_lot",
        "resolved_contracts_by_terminal_type",
        "schema_version",
        "target_contracts_by_lot",
        "timing_policy_hash",
    }
)
CURRENT_DECISION_COMBO_FIELDS = frozenset(
    {
        "account",
        "active_member_bindings",
        "assigned_stock_lot_ids",
        "expected_roles",
        "group_id",
        "identity_hash",
        "original_contracts",
        "reason_codes",
        "status",
        "strategy",
        "symbol",
    }
)


POSITION_FACT_SNAPSHOT_CONTRACT = "position_fact_snapshot.v1"
_SNAPSHOT_FINGERPRINT_METADATA_FIELDS = frozenset(
    {
        "actionable",
        "decision_state_fingerprint",
        "error",
        "fingerprint_schema_version",
        "projection_comparison",
        "projection_diagnostics",
        "reason_codes",
        "snapshot_status",
        "source_observed_at",
        "current_decision_read",
        "current_decision_shadow",
    }
)


def decision_state_snapshot(
    repo: Any,
    *,
    account: str,
    portfolio_scope_id: str,
    source_observed_at: str | None = None,
    current_decision_now_ms: int | None = None,
) -> dict[str, Any]:
    observed_at_override = (
        str(source_observed_at) if source_observed_at is not None else None
    )
    observed_at = observed_at_override or datetime.now(timezone.utc).isoformat()
    candidate = getattr(repo, "primary_repo", repo)
    read_rows = getattr(candidate, "read_decision_state_rows", None)
    if not callable(read_rows):
        return _unavailable_snapshot(
            observed_at=observed_at,
            reason_code="coherent_ledger_snapshot_unavailable",
        )
    try:
        with with_sqlite_repo_writer_lock(candidate):
            rows = read_rows(account=account)
            rows["_account_trade_source_constraints"] = _read_account_trade_source_constraints(
                candidate, account=account, rows=rows
            )
            # A ledger observation is complete only after the coherent read
            # transaction has returned. Injected timestamps support replay.
            observed_at = (
                observed_at_override or datetime.now(timezone.utc).isoformat()
            )
            now_ms = (
                int(current_decision_now_ms)
                if current_decision_now_ms is not None
                else int(datetime.now(timezone.utc).timestamp() * 1000)
            )
            from src.application.ledger.current_decision_projection import (
                read_current_decision_projection,
            )

            try:
                current_projection = read_current_decision_projection(
                    candidate, account=account, now_ms=now_ms,
                )
            except Exception as exc:
                current_projection = {
                    "status": "data_unavailable",
                    "reason": f"current_projection_read_failed:{type(exc).__name__}",
                }
        return decision_state_snapshot_from_rows(
            rows,
            account=account,
            portfolio_scope_id=portfolio_scope_id,
            source_observed_at=observed_at,
            current_projection=current_projection,
            current_decision_now_ms=now_ms,
        )
    except Exception as exc:
        return _unavailable_snapshot(
            observed_at=observed_at,
            reason_code="coherent_ledger_snapshot_failed",
            error=exc,
        )


def _read_account_trade_source_constraints(
    repo: Any, *, account: str, rows: Mapping[str, Any],
) -> dict[str, Any]:
    from src.application.trades.source_constraints import read_account_trade_source_constraints
    from src.application.trades.inbox_authority import resolve_execution_inbox_path

    candidate = getattr(repo, "primary_repo", repo)
    ledger_path = getattr(candidate, "db_path", None)
    if ledger_path is None:
        raise ValueError("trade source Inbox requires a ledger path")
    ledger = Path(ledger_path)
    inbox_path = resolve_execution_inbox_path(
        candidate, ledger.with_name(ledger.name + ".trade_intake_inbox.sqlite3")
    )
    return read_account_trade_source_constraints(
        inbox_path, account=account, trade_events=rows["trade_events"]
    )


def decision_state_snapshot_from_locked_rows(
    repo: Any,
    rows: Mapping[str, Any],
    *,
    account: str,
    portfolio_scope_id: str,
    source_observed_at: str,
    current_decision_now_ms: int | None = None,
) -> dict[str, Any]:
    """Use a caller-held ledger writer lock to bind its rows to Inbox evidence."""
    frozen = dict(rows)
    frozen["_account_trade_source_constraints"] = _read_account_trade_source_constraints(
        repo, account=account, rows=frozen
    )
    return decision_state_snapshot_from_rows(
        frozen,
        account=account,
        portfolio_scope_id=portfolio_scope_id,
        source_observed_at=source_observed_at,
        current_decision_now_ms=current_decision_now_ms,
    )


class _DecisionSnapshot(dict):
    """Serializable facts with a private, observation-local canonical reduction."""


class _GlobalSnapshotProjection:
    """Private reductions of one frozen observation; no account results retained."""

    def __init__(self, events: list[Any], stored_lots: list[Any]) -> None:
        self.events = events
        self.stored_lots = stored_lots
        self.projection = project_stored_trade_events_to_position_lots(events)
        self.projected_lots = [item.to_dict() for item in self.projection.lots]
        economic_projection = self.projection.ledger_projection
        effective_opens = {event.event_id: event for event in economic_projection.effective_open_events}
        self.opening_prices_by_account: dict[str, list[dict[str, Any]]] = {}
        for lot in economic_projection.lots:
            if lot.asset_type == "option" and lot.position_side == "short" and lot.contracts_open > 0:
                self.opening_prices_by_account.setdefault(lot.contract_key.account, []).append(
                    opening_lot_net_delivery_price(lot, effective_opens.get(lot.open_event_id))
                )
        self.comparison = compare_projection_lots(
            projected_lots=self.projected_lots,
            current_lots=stored_lots,
            diagnostics=self.projection.diagnostics,
        )
        self.error_count = sum(count for status, count in self.comparison["summary"].items() if status != "matched")
        self._fingerprints: tuple[str, str, str] | None = None
        self._roll_history_index = None

    def roll_history_index(self):
        from src.application.ledger.short_put_roll_history import RollHistoryIndex

        if self._roll_history_index is None:
            self._roll_history_index = RollHistoryIndex(self.projection, self.events)
        return self._roll_history_index

    def fingerprints(self) -> tuple[str, str, str]:
        # Account source/lifecycle/Combo validation must precede hashing. Only a
        # complete successful triple is retained; errors remain per account.
        if self._fingerprints is None:
            self._fingerprints = (
                canonical_sha256(self.events),
                canonical_sha256(self.stored_lots),
                canonical_sha256(self.projected_lots),
            )
        return self._fingerprints


def _global_snapshot_projection(rows: Mapping[str, Any]) -> _GlobalSnapshotProjection:
    return _GlobalSnapshotProjection(list(rows["trade_events"]), list(rows["stored_position_lots"]))


def decision_state_snapshots_from_rows_many(
    rows_by_account: Mapping[str, Mapping[str, Any]],
    *,
    portfolio_scope_ids: Mapping[str, str],
    source_observed_at: str,
    current_projections: Mapping[str, Mapping[str, Any]] | None = None,
    current_decision_now_ms: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Share global reductions only for identical ordered frozen row objects.

    Repository batch reads shallow-copy their global row lists. Independently
    copied or changed rows conservatively recompute; nothing survives this call.
    """
    baseline: _GlobalSnapshotProjection | None = None

    def global_for_rows(rows: Mapping[str, Any]) -> _GlobalSnapshotProjection:
        nonlocal baseline
        events = list(rows["trade_events"])
        stored_lots = list(rows["stored_position_lots"])
        if (baseline is not None
                and len(events) == len(baseline.events)
                and len(stored_lots) == len(baseline.stored_lots)
                and all(left is right for left, right in zip(events, baseline.events))
                and all(left is right for left, right in zip(stored_lots, baseline.stored_lots))):
            return baseline
        result = _GlobalSnapshotProjection(events, stored_lots)
        if baseline is None:
            baseline = result
        return result

    return {
        account: _decision_state_snapshot_from_rows(
            rows, account=account, portfolio_scope_id=portfolio_scope_ids[account],
            source_observed_at=source_observed_at,
            current_projection=(current_projections or {}).get(account),
            current_decision_now_ms=current_decision_now_ms,
            global_for_rows=global_for_rows, isolate_projection=True,
        )
        for account, rows in rows_by_account.items()
    }


def decision_state_snapshot_from_rows(
    rows: Mapping[str, Any],
    *,
    account: str,
    portfolio_scope_id: str,
    source_observed_at: str,
    current_projection: Mapping[str, Any] | None = None,
    current_decision_now_ms: int | None = None,
) -> dict[str, Any]:
    """Build one account snapshot from an already-frozen ledger read."""

    return _decision_state_snapshot_from_rows(
        rows, account=account, portfolio_scope_id=portfolio_scope_id,
        source_observed_at=source_observed_at, current_projection=current_projection,
        current_decision_now_ms=current_decision_now_ms,
        global_for_rows=_global_snapshot_projection, isolate_projection=False,
    )


def _decision_state_snapshot_from_rows(
    rows: Mapping[str, Any], *, account: str, portfolio_scope_id: str,
    source_observed_at: str, current_projection: Mapping[str, Any] | None,
    current_decision_now_ms: int | None,
    global_for_rows: Callable[[Mapping[str, Any]], _GlobalSnapshotProjection],
    isolate_projection: bool,
) -> dict[str, Any]:
    observed_at = str(source_observed_at or "").strip()
    if not observed_at:
        raise ValueError("source_observed_at is required")
    try:
        shared = global_for_rows(rows)
        # Legacy snapshots each own their list, while raw row objects retain
        # their existing aliases to the frozen input.
        events = list(shared.events) if isolate_projection else shared.events
        projection = shared.projection
        projected_lots = deepcopy(shared.projected_lots) if isolate_projection else shared.projected_lots
        comparison = deepcopy(shared.comparison) if isolate_projection else shared.comparison
        error_count = shared.error_count
        account_value = str(account or "").strip().lower()
        source_constraints = rows.get("_account_trade_source_constraints")
        if not isinstance(source_constraints, Mapping):
            raise ValueError("trade source constraints were not frozen")
        source_reasons = list(source_constraints.get("reason_codes") or [])
        account_terminal_event_ids = {
            str(item.get("canonical_terminal_event_id") or "").strip()
            for item in rows["account_lifecycle_allocations"]
            if str(item.get("canonical_terminal_event_id") or "").strip()
        }
        effective_void_event_ids = sorted(
            target
            for target in lifecycle_effective_void_target_event_ids(events)
            if target in account_terminal_event_ids
        )
        reprojected_account_lots = [
            row
            for row in projected_lots
            if str((row.get("fields") or {}).get("account") or "").strip().lower() == account_value
        ]
        lifecycle_resolution = resolve_lifecycle_account_rows(rows)
        combo_memberships = resolve_account_combo_memberships(
            account=account_value,
            trade_events=events,
            projected_position_lots=projected_lots,
            identities=rows["account_combo_identities"],
        )
        global_fingerprints = shared.fingerprints()
        fingerprint_payload = {
            "schema_version": DECISION_STATE_SNAPSHOT_SCHEMA,
            "position_fact_contract_version": (
                POSITION_FACT_SNAPSHOT_CONTRACT
            ),
            "normalized_account": account_value,
            "portfolio_scope_id": str(portfolio_scope_id or "").strip(),
            "event_fingerprint": global_fingerprints[0],
            "trade_events": events,
            "account_trade_source_constraints": dict(source_constraints),
            "stored_position_lots_fingerprint": global_fingerprints[1],
            "reprojected_position_lots_fingerprint": global_fingerprints[2],
            "account_position_lots": rows["account_position_lots"],
            "account_opening_net_prices": deepcopy(sorted(
                shared.opening_prices_by_account.get(account_value, []), key=lambda item: item["lot_id"],
            )),
            "account_reprojected_position_lots": reprojected_account_lots,
            "account_lifecycle_cases": rows["account_lifecycle_cases"],
            "account_lifecycle_evidence": rows["account_lifecycle_evidence"],
            "account_lifecycle_evidence_received_at_ms_by_id": rows[
                "account_lifecycle_evidence_received_at_ms_by_id"
            ],
            "account_lifecycle_allocations": rows["account_lifecycle_allocations"],
            "account_lifecycle_source_consumptions": rows[
                "account_lifecycle_source_consumptions"
            ],
            "account_lifecycle_timing_policies": rows[
                "account_lifecycle_timing_policies"
            ],
            "account_lifecycle_resolution": lifecycle_resolution,
            "effective_void_event_ids": effective_void_event_ids,
            "account_assigned_stock_events": rows["account_assigned_stock_events"],
            "account_combo_identities": rows["account_combo_identities"],
            "account_combo_group_memberships": combo_memberships,
        }
        fingerprint = decision_state_snapshot_fingerprint(
            fingerprint_payload
        )
        trusted = error_count == 0 and source_constraints.get("status") == "trusted"
        reason_codes = ([] if error_count == 0 else ["same_snapshot_projection_mismatch"])
        reason_codes.extend(source_reasons)
        snapshot = _DecisionSnapshot({
            **fingerprint_payload,
            "fingerprint_schema_version": DECISION_STATE_FINGERPRINT_SCHEMA,
            "snapshot_status": (
                "trusted" if trusted else
                "source_untrusted" if source_constraints.get("status") != "trusted"
                else "projection_untrusted"
            ),
            "actionable": trusted,
            "reason_codes": sorted(set(reason_codes)),
            "decision_state_fingerprint": fingerprint,
            "source_observed_at": observed_at,
            "projection_comparison": comparison,
            "projection_diagnostics": [item.to_dict() for item in projection.diagnostics],
        })
        snapshot.roll_history_source = shared
        if isolate_projection:
            snapshot["projection_diagnostics"] = deepcopy(snapshot["projection_diagnostics"])
        snapshot["current_decision_shadow"] = _build_current_decision_shadow(
            snapshot,
            source_rows=rows,
            current_projection=current_projection,
            current_decision_now_ms=current_decision_now_ms,
        )
        # Retain the exact Phase 3B read already supplied to this projection.
        # This is observation metadata, not part of the legacy business
        # fingerprint, and must never trigger another repository read.
        snapshot["current_decision_read"] = dict(current_projection or {})
        return snapshot
    except Exception as exc:
        return _unavailable_snapshot(
            observed_at=observed_at,
            reason_code="coherent_ledger_snapshot_failed",
            error=exc,
        )


def read_decision_state_rows_many(
    repo: Any,
    *,
    accounts: list[str] | tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Expose the repository's one-transaction multi-account read."""

    candidate = getattr(repo, "primary_repo", repo)
    read_rows = getattr(candidate, "read_decision_state_rows_many", None)
    if not callable(read_rows):
        raise TypeError("coherent multi-account ledger snapshot is unavailable")
    with with_sqlite_repo_writer_lock(candidate):
        rows = read_rows(accounts=accounts)
        if not isinstance(rows, dict):
            raise TypeError("coherent multi-account ledger snapshot is invalid")
        for account, payload in rows.items():
            payload["_account_trade_source_constraints"] = _read_account_trade_source_constraints(
                candidate, account=account, rows=payload
            )
    return {
        str(account or "").strip().lower(): dict(payload)
        for account, payload in rows.items()
        if str(account or "").strip() and isinstance(payload, Mapping)
    }


def _unavailable_snapshot(
    *,
    observed_at: str,
    reason_code: str,
    error: Exception | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": DECISION_STATE_SNAPSHOT_SCHEMA,
        "fingerprint_schema_version": DECISION_STATE_FINGERPRINT_SCHEMA,
        "snapshot_status": "snapshot_unavailable",
        "actionable": False,
        "reason_codes": [str(reason_code)],
        "decision_state_fingerprint": None,
        "source_observed_at": str(observed_at),
    }
    if error is not None:
        payload["error"] = str(error)
    return payload


def validate_position_fact_snapshot_contract(
    payload: Mapping[str, Any],
) -> tuple[str, ...]:
    """Validate the lifecycle/combo capability required by action readers."""

    snapshot = dict(payload or {})
    reasons: set[str] = set()
    if snapshot.get("schema_version") != DECISION_STATE_SNAPSHOT_SCHEMA:
        reasons.add("position_fact_snapshot_schema_invalid")
    if (
        snapshot.get("fingerprint_schema_version")
        != DECISION_STATE_FINGERPRINT_SCHEMA
    ):
        reasons.add("position_fact_fingerprint_schema_invalid")
    if (
        snapshot.get("position_fact_contract_version")
        != POSITION_FACT_SNAPSHOT_CONTRACT
    ):
        reasons.add("position_fact_contract_version_invalid")
    account = str(snapshot.get("normalized_account") or "").strip().lower()
    if not account:
        reasons.add("position_fact_account_missing")

    lifecycle_rows: dict[str, list[Mapping[str, Any]]] = {}
    lifecycle_rows_valid = True
    for field in (
        "account_position_lots",
        "account_lifecycle_cases",
        "account_lifecycle_evidence",
        "account_lifecycle_allocations",
        "account_lifecycle_source_consumptions",
        "account_lifecycle_timing_policies",
        "account_combo_identities",
    ):
        rows = snapshot.get(field)
        if not isinstance(rows, list) or any(
            not isinstance(item, Mapping) for item in rows
        ):
            reasons.add(f"position_fact_{field}_invalid")
            lifecycle_rows_valid = False
        elif field != "account_combo_identities":
            lifecycle_rows[field] = rows

    evidence_received_at = snapshot.get(
        "account_lifecycle_evidence_received_at_ms_by_id"
    )
    receive_times_valid = isinstance(evidence_received_at, Mapping)
    if receive_times_valid:
        receive_times_valid = all(
            isinstance(evidence_id, str)
            and bool(evidence_id)
            and isinstance(received_at_ms, int)
            and not isinstance(received_at_ms, bool)
            and received_at_ms > 0
            for evidence_id, received_at_ms in evidence_received_at.items()
        )
    evidence_rows = lifecycle_rows.get("account_lifecycle_evidence")
    if receive_times_valid and evidence_rows is not None:
        evidence_ids = [
            str(item.get("evidence_id") or "").strip()
            for item in evidence_rows
        ]
        receive_times_valid = (
            all(evidence_ids)
            and len(evidence_ids) == len(set(evidence_ids))
            and set(evidence_received_at) == set(evidence_ids)
        ) or (not evidence_ids and not evidence_received_at)
    if not receive_times_valid:
        reasons.add("position_fact_lifecycle_evidence_receive_times_invalid")

    lifecycle_resolution = snapshot.get("account_lifecycle_resolution")
    lifecycle_resolution_valid = isinstance(lifecycle_resolution, Mapping)
    if not lifecycle_resolution_valid:
        reasons.add("position_fact_lifecycle_resolution_missing")
    else:
        resolution_reasons = validate_account_lifecycle_resolution(
            lifecycle_resolution
        )
        reasons.update(resolution_reasons)
        lifecycle_resolution_valid = not resolution_reasons
        if str(lifecycle_resolution.get("account") or "").strip().lower() != account:
            reasons.add("position_fact_lifecycle_account_mismatch")
            lifecycle_resolution_valid = False

    void_event_ids = snapshot.get("effective_void_event_ids")
    if (
        not isinstance(void_event_ids, list)
        or any(
            not isinstance(item, str) or not item
            for item in void_event_ids
        )
        or void_event_ids != sorted(set(void_event_ids))
    ):
        reasons.add("position_fact_void_event_ids_invalid")
        void_event_ids_valid = False
    else:
        void_event_ids_valid = True

    if (
        account
        and lifecycle_rows_valid
        and receive_times_valid
        and lifecycle_resolution_valid
        and void_event_ids_valid
    ):
        frozen_evidence = []
        for raw in lifecycle_rows["account_lifecycle_evidence"]:
            item = dict(raw)
            item["_ledger_created_at_ms"] = evidence_received_at[
                str(item.get("evidence_id") or "").strip()
            ]
            frozen_evidence.append(item)
        try:
            expected_resolution = resolve_account_lifecycle_overlay(
                account=account,
                cases=lifecycle_rows["account_lifecycle_cases"],
                evidence=frozen_evidence,
                allocations=lifecycle_rows["account_lifecycle_allocations"],
                source_claims=lifecycle_rows[
                    "account_lifecycle_source_consumptions"
                ],
                timing_policies=lifecycle_rows[
                    "account_lifecycle_timing_policies"
                ],
                position_lots=lifecycle_rows["account_position_lots"],
                effective_void_event_ids=void_event_ids,
                _include_generation_token_hashes=False,
            )
        except (TypeError, ValueError):
            reasons.add("position_fact_lifecycle_resolution_inputs_invalid")
        else:
            if _lifecycle_resolution_fact_view(
                lifecycle_resolution
            ) != _lifecycle_resolution_fact_view(expected_resolution):
                reasons.add(
                    "position_fact_lifecycle_resolution_facts_mismatch"
                )

    memberships = snapshot.get("account_combo_group_memberships")
    if not isinstance(memberships, list) or any(
        not isinstance(item, Mapping) for item in memberships
    ):
        reasons.add("position_fact_combo_memberships_invalid")
    else:
        group_ids = [
            str(item.get("group_id") or "").strip()
            for item in memberships
        ]
        if (
            any(not group_id for group_id in group_ids)
            or group_ids != sorted(set(group_ids))
        ):
            reasons.add("position_fact_combo_membership_order_invalid")
        if any(
            validate_combo_group_membership(item).status != "valid"
            for item in memberships
        ):
            reasons.add("position_fact_combo_membership_invalid")
    supplied_fingerprint = str(
        snapshot.get("decision_state_fingerprint") or ""
    ).strip().lower()
    if supplied_fingerprint != decision_state_snapshot_fingerprint(
        snapshot
    ):
        reasons.add("position_fact_decision_fingerprint_mismatch")
    return tuple(sorted(reasons))


def decision_state_snapshot_fingerprint(
    payload: Mapping[str, Any],
) -> str:
    business_payload = {
        key: value
        for key, value in dict(payload or {}).items()
        if key not in _SNAPSHOT_FINGERPRINT_METADATA_FIELDS
    }
    return build_decision_state_fingerprint(business_payload)


def _lifecycle_resolution_fact_view(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Project the lifecycle decision fields derivable from frozen position facts."""

    return {
        "schema_version": payload.get("schema_version"),
        "account": payload.get("account"),
        "case_resolutions": payload.get("case_resolutions"),
        "contested_components": payload.get("contested_components"),
        "arbitration_hash": payload.get("arbitration_hash"),
        "generation_token_bindings": [
            {
                "schema_version": item.get("schema_version"),
                "case_id": item.get("case_id"),
                "dependency_case_ids": item.get("dependency_case_ids"),
                "target_lot_ids": item.get("target_lot_ids"),
            }
            for item in payload.get("generation_tokens") or []
            if isinstance(item, Mapping)
        ],
    }


def _build_current_decision_shadow(
    snapshot: Mapping[str, Any],
    *,
    source_rows: Mapping[str, Any],
    current_projection: Mapping[str, Any] | None,
    current_decision_now_ms: int | None,
) -> dict[str, Any]:
    current = dict(current_projection or {})
    if current.get("status") != "trusted":
        return {
            "schema_version": CURRENT_DECISION_SHADOW_SCHEMA,
            "status": "not_available",
            "reason": str(current.get("reason") or "current_projection_not_supplied"),
            "mismatch_count": 0,
            "mismatch_samples": [],
            "sections": [],
        }
    try:
        now_ms = int(current_decision_now_ms or 0)
        if now_ms < 1:
            raise ValueError("current_decision_now_ms is required")
        account = str(snapshot.get("normalized_account") or "").strip().lower()
        payload = current.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError("trusted current projection payload is missing")
        current_quality = dict(current.get("lifecycle_quality") or {})

        from src.application.ledger.current_decision_projection import (
            _oracle_lifecycle_case_facts,
            _oracle_assigned_stock_report,
            arbitrate_lifecycle_case_facts,
            build_current_combo_facts,
            compact_assigned_stock_view,
            lifecycle_views_by_lot,
        )
        from src.application.quality.lifecycle_checks import (
            build_lifecycle_datasets,
            build_lifecycle_quality_migration_summary,
        )

        legacy_assigned = compact_assigned_stock_view(
            _oracle_assigned_stock_report(
                snapshot,
                account=account,
                now_ms=now_ms,
            ),
            account=account,
            current_position_lots=list(snapshot.get("account_position_lots") or []),
            as_of_ms=now_ms,
        )
        legacy_lifecycle, models_by_case = lifecycle_views_by_lot(
            arbitrate_lifecycle_case_facts(
                account=account,
                case_facts=_oracle_lifecycle_case_facts(
                    source_rows,
                    now_ms=now_ms,
                ),
            ),
            current_position_lots=list(snapshot.get("account_position_lots") or []),
            now_ms=now_ms,
        )
        legacy_combo = build_current_combo_facts(
            account=account,
            current_position_lots=list(snapshot.get("account_position_lots") or []),
            identities=list(snapshot.get("account_combo_identities") or []),
            assigned_stock=legacy_assigned,
        )
        sections = [
            _compare_fact_maps(
                "position_lots",
                _position_consumer_view(snapshot.get("account_position_lots") or []),
                _position_consumer_view(current.get("position_lots") or []),
            ),
            _compare_fact_maps(
                "lifecycle",
                _field_map(legacy_lifecycle, CURRENT_DECISION_LIFECYCLE_FIELDS),
                _field_map(
                    current.get("lifecycle_by_lot") or {},
                    CURRENT_DECISION_LIFECYCLE_FIELDS,
                ),
            ),
            _compare_fact_maps(
                "combo",
                _combo_consumer_view(legacy_combo),
                _combo_consumer_view(payload.get("combo") or {}),
            ),
            _compare_fact_maps(
                "assigned_stock",
                _assigned_consumer_view(legacy_assigned),
                _assigned_consumer_view(payload.get("assigned_stock") or {}),
            ),
        ]
        cases = [
            dict(item)
            for item in snapshot.get("account_lifecycle_cases") or []
            if isinstance(item, Mapping)
        ]
        markets = {
            str(item.get("market") or "").strip().upper()
            for item in cases
            if str(item.get("market") or "").strip()
        } | {
            str(item.get("market") or "").strip().upper()
            for item in current_quality.get("aggregate_by_market") or []
            if isinstance(item, Mapping)
            and str(item.get("market") or "").strip()
        }
        instant = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        observed_at = instant.isoformat()
        for market in sorted(markets):
            legacy_quality = build_lifecycle_datasets(
                cases=cases,
                evidence_rows=[
                    dict(item)
                    for item in snapshot.get("account_lifecycle_evidence") or []
                    if isinstance(item, Mapping)
                ],
                account=account,
                market=market,
                observed_at_utc=observed_at,
                now=instant,
                trading_days=[],
                first_deep_by_case={},
                timing_policies_by_case={
                    str(item.get("case_id") or "").strip(): dict(item)
                    for item in snapshot.get(
                        "account_lifecycle_timing_policies"
                    )
                    or []
                    if isinstance(item, Mapping)
                    and str(item.get("case_id") or "").strip()
                },
                read_models_by_case=models_by_case,
            )
            _summary, quality_comparison = (
                build_lifecycle_quality_migration_summary(
                    legacy_datasets=legacy_quality,
                    current_quality=current_quality,
                    account=account,
                    market=market,
                    observed_at_utc=observed_at,
                    now_ms=now_ms,
                    case_status_by_id={
                        str(item.get("case_id") or "").strip(): str(
                            item.get("status") or ""
                        ).strip().lower()
                        for item in cases
                    },
                    read_models_by_case=models_by_case,
                )
            )
            quality_comparison["section"] = f"quality:{market.lower()}"
            quality_comparison["legacy_count"] = quality_comparison.pop(
                "legacy_case_count"
            )
            quality_comparison["current_count"] = quality_comparison.pop(
                "current_case_count"
            )
            sections.append(quality_comparison)
        samples = [
            {"section": section["section"], **sample}
            for section in sections
            for sample in section["mismatch_samples"]
        ][:10]
        mismatch_count = sum(int(item["mismatch_count"]) for item in sections)
        return {
            "schema_version": CURRENT_DECISION_SHADOW_SCHEMA,
            "status": "matched" if mismatch_count == 0 else "mismatch",
            "reason": None if mismatch_count == 0 else "consumer_fact_mismatch",
            "mismatch_count": mismatch_count,
            "mismatch_samples": samples,
            "sections": sections,
        }
    except Exception as exc:
        return {
            "schema_version": CURRENT_DECISION_SHADOW_SCHEMA,
            "status": "error",
            "reason": f"shadow_comparison_failed:{type(exc).__name__}",
            "mismatch_count": 1,
            "mismatch_samples": [],
            "sections": [],
        }


def _position_consumer_view(rows: Sequence[Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for raw in rows:
        if not isinstance(raw, Mapping):
            raise ValueError("position lot must be an object")
        lot_id = str(raw.get("record_id") or "").strip()
        fields = raw.get("fields")
        if not lot_id or not isinstance(fields, Mapping) or lot_id in out:
            raise ValueError("position lot identity is invalid")
        # Stored lots use the nested write-side vocabulary; compare the same
        # canonical facts that the position read model publishes to consumers.
        consumer_fields = canonicalize_position_lot_fields(dict(fields))
        out[lot_id] = {
            field: consumer_fields.get(field)
            for field in sorted(CURRENT_DECISION_POSITION_FIELDS)
        }
    return dict(sorted(out.items()))


def _field_map(
    rows: Mapping[str, Any],
    fields: frozenset[str],
) -> dict[str, dict[str, Any]]:
    return {
        str(key): {
            field: value.get(field)
            for field in sorted(fields)
        }
        for key, value in sorted(rows.items())
        if isinstance(value, Mapping)
    }


def _combo_consumer_view(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("group_id")): {
            field: item.get(field)
            for field in sorted(CURRENT_DECISION_COMBO_FIELDS)
        }
        for item in payload.get("current_groups") or []
        if isinstance(item, Mapping) and str(item.get("group_id") or "").strip()
    }


def _assigned_consumer_view(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "lots": list(payload.get("lots") or []),
        "covered_call_allocations": list(
            payload.get("covered_call_allocations") or []
        ),
        "review_facts": list(payload.get("review_facts") or []),
        "sale_facts": {
            "count": payload.get("applied_sale_fact_count"),
            "chain_sha256": payload.get("applied_sale_fact_chain_sha256"),
        },
    }


def _compare_fact_maps(
    section: str,
    legacy: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, Any]:
    keys = sorted(set(legacy) | set(current))
    mismatches = [
        key
        for key in keys
        if key not in legacy
        or key not in current
        or canonical_sha256(legacy[key]) != canonical_sha256(current[key])
    ]
    return {
        "section": section,
        "legacy_count": len(legacy),
        "current_count": len(current),
        "legacy_sha256": canonical_sha256(dict(legacy)),
        "current_sha256": canonical_sha256(dict(current)),
        "mismatch_count": len(mismatches),
        "mismatch_samples": [
            {
                "key": key,
                "legacy_sha256": (
                    canonical_sha256(legacy[key]) if key in legacy else None
                ),
                "current_sha256": (
                    canonical_sha256(current[key]) if key in current else None
                ),
            }
            for key in mismatches[:10]
        ],
    }


__all__ = [
    "CURRENT_DECISION_COMBO_FIELDS",
    "CURRENT_DECISION_LIFECYCLE_FIELDS",
    "CURRENT_DECISION_POSITION_FIELDS",
    "CURRENT_DECISION_SHADOW_SCHEMA",
    "POSITION_FACT_SNAPSHOT_CONTRACT",
    "decision_state_snapshot",
    "decision_state_snapshot_from_rows",
    "decision_state_snapshot_from_locked_rows",
    "decision_state_snapshot_fingerprint",
    "read_decision_state_rows_many",
    "validate_position_fact_snapshot_contract",
]

def read_position_query_ledger(
    *, base: Path, accounts: list[str], cfg: dict[str, Any] | None = None,
    data_config: str | Path | None = None, config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> tuple[Any, dict[str, dict[str, Any]]]:
    """Read canonical occupancy evidence; missing/untrusted is never an empty store."""
    from src.application.ledger.queries import resolve_position_ledger_sqlite_path

    path = resolve_position_ledger_sqlite_path(
        base=base, cfg=cfg, data_config=data_config,
        config_path=config_path, runtime_root=runtime_root,
    )
    return _read_position_query_snapshot(path, accounts=accounts)


def _read_position_query_snapshot(
    sqlite_path: str | Path, *, accounts: list[str],
) -> tuple[Any, dict[str, dict[str, Any]]]:
    """Freeze verified position and decision facts without a writer/bootstrap path."""
    from datetime import datetime, timezone
    from domain.domain.portfolio_scope import portfolio_scope_id
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.repository_core import assert_final_lot_identity_shape

    from src.application.ledger.read_only_evidence import (
        open_trade_reconciliation_evidence_repo, verify_trade_receipt_projection,
        _lot_account, _OptionExecutionPreviewRepository,
    )

    reader = open_trade_reconciliation_evidence_repo(sqlite_path)
    with closing(reader._connect()) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN")
        assert_final_lot_identity_shape(conn)
        evidence = reader.read_trade_receipt_evidence(conn=conn)
        repo = SQLiteOptionPositionsRepository(reader.db_path, initialize=False)
        # Preserve the canonical row codec, derived columns and ordering after strict JSON validation.
        evidence["position_lots"] = repo.list_position_lots(conn=conn)
        verify_trade_receipt_projection(evidence)
        account_values = sorted(set(accounts) if accounts else {
            _lot_account(row.get("fields")) for row in evidence["position_lots"]
        })
        snapshots = {}
        observed_at = datetime.now(timezone.utc).isoformat()
        for account in account_values:
            if not account:
                continue
            rows = repo._read_account_decision_state_rows(
                account=account, conn=conn,
                shared_trade_events=evidence["trade_events"],
                shared_position_lots=evidence["position_lots"],
            )
            rows["_account_trade_source_constraints"] = _read_account_trade_source_constraints(
                repo, account=account, rows=rows,
            )
            snapshot = decision_state_snapshot_from_rows(
                rows, account=account, portfolio_scope_id=portfolio_scope_id(account),
                source_observed_at=observed_at,
            )
            if snapshot.get("snapshot_status") != "trusted":
                raise ValueError("position query decision evidence unavailable: " + ",".join(snapshot.get("reason_codes") or []))
            snapshots[account] = snapshot
    return _OptionExecutionPreviewRepository(reader.db_path, evidence), snapshots
