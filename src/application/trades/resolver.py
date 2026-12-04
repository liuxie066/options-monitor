from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from domain.domain.trade_contract_identity import contract_key, require_option_multiplier
from domain.domain.trade_execution import execution_event_action

from src.application.ledger.api import (
    allocate_broker_option_execution,
    BrokerTradeOperation,
    CloseTargetResolution,
    execution_identity_from_input,
    LotCloseMatch as CloseMatch,
    LotCloseResolutionError,
    list_close_lot_candidates,
    record_normalized_trade_event,
    resolve_broker_trade_close_targets,
    summarize_broker_trade_close_candidates,
)
from src.application.trades.deal_identity import active_ledger_events, broker_deal_key, completed_ledger_execution_events
from src.application.trades.normalizer import NormalizedTradeDeal
from src.application.trades.lifecycle import (
    LifecycleTradeResolution,
    lifecycle_deal_economic_hash,
    resolve_lifecycle_trade_deal,
)
from src.application.trades.state import lookup_deal_state_entry
from src.application.trades.workflows import (
    BrokerAssignedStockSaleMatchError,
    apply_trade_close_with,
    apply_trade_open_with,
    execute_broker_assigned_stock_sale,
    preview_trade_close,
    preview_trade_open,
    recorded_trade_operations,
)


class OptionPositionsRepoLike(Protocol):
    def list_position_lots(self) -> list[dict[str, Any]]: ...
    def get_record_fields(self, lot_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class IntakeResolution:
    status: str
    action: str | None
    reason: str
    deal_id: str | None
    account: str | None
    operations: list[BrokerTradeOperation]
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "action": self.action,
            "reason": self.reason,
            "deal_id": self.deal_id,
            "account": self.account,
            "operations": [item.to_payload() for item in self.operations],
            "diagnostics": dict(self.diagnostics),
        }


@dataclass(frozen=True)
class _PositionEffectInference:
    deal: NormalizedTradeDeal | None
    reason: str
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _failure(
    *,
    status: str,
    action: str | None,
    reason: str,
    deal: NormalizedTradeDeal,
    operations: list[BrokerTradeOperation] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> IntakeResolution:
    return IntakeResolution(
        status=status,
        action=action,
        reason=reason,
        deal_id=deal.deal_id,
        account=deal.internal_account,
        operations=list(operations or []),
        diagnostics=dict(diagnostics or {}),
    )


def _from_lifecycle_resolution(deal: NormalizedTradeDeal, result: LifecycleTradeResolution) -> IntakeResolution:
    return IntakeResolution(
        status=result.status,
        action=result.action,
        reason=result.reason,
        deal_id=deal.deal_id,
        account=deal.internal_account,
        operations=list(result.operations),
        diagnostics={
            **dict(result.diagnostics),
            "notification_authority": "lifecycle_outbox",
        },
    )


def _assigned_stock_sale_operation(out: dict[str, Any]) -> BrokerTradeOperation:
    sale_event = dict(out.get("sale_event") or {})
    lot_id = str(sale_event.get("target_stock_lot_id") or "").strip() or None
    stock_event_id = str(sale_event.get("stock_event_id") or "").strip() or None
    raw_result = out.get("result") if isinstance(out.get("result"), dict) else None
    result = None
    if raw_result is not None:
        result = {
            "event_id": stock_event_id,
            "record_id": lot_id,
            **dict(raw_result),
        }
    return BrokerTradeOperation(
        action="assigned_stock_sale",
        lot_id=lot_id,
        fields=sale_event,
        matched_by="assigned_stock_lot",
        event_id=stock_event_id,
        result=result,
        details={
            "write_model": out.get("write_model"),
            "mode": out.get("mode"),
        },
    )


def _resolve_broker_assigned_stock_sale(
    deal: NormalizedTradeDeal,
    *,
    repo: OptionPositionsRepoLike,
    apply_changes: bool,
) -> IntakeResolution | None:
    if str(deal.side or "").strip().lower() != "sell":
        return None
    try:
        out = execute_broker_assigned_stock_sale(repo, deal, dry_run=not apply_changes)
    except BrokerAssignedStockSaleMatchError as exc:
        if exc.code in {"no_match", "unsupported_deal"}:
            return None
        reason_by_code = {
            "missing_required_fields": "assigned_stock_sale_missing_required_fields",
            "no_safe_match": "assigned_stock_sale_no_safe_match",
            "ambiguous_match": "ambiguous_assigned_stock_sale",
            "physical_account_unverified": "assigned_stock_sale_physical_account_unverified",
        }
        reason = reason_by_code.get(exc.code, f"assigned_stock_sale_{exc.code}")
        return _failure(
            status="unresolved",
            action="assigned_stock_sale",
            reason=reason,
            deal=deal,
            diagnostics=dict(exc.diagnostics),
        )
    except ValueError as exc:
        return _failure(
            status="failed",
            action="assigned_stock_sale",
            reason="assigned_stock_sale_failed",
            deal=deal,
            diagnostics={"error": str(exc)},
        )

    status = "applied" if apply_changes else "dry_run"
    reason = "applied_assigned_stock_sale" if apply_changes else "preview_assigned_stock_sale"
    operation = _assigned_stock_sale_operation(out)
    diagnostics = {
        "assigned_stock_sale": {
            "mode": out.get("mode"),
            "write_model": out.get("write_model"),
            "sale_event": out.get("sale_event"),
            "stock_lot_before": out.get("stock_lot_before"),
            "stock_lot_after": out.get("stock_lot_after"),
            "match": out.get("match"),
            "review_rows": out.get("review_rows"),
            "result": out.get("result"),
            "idempotent_duplicate": out.get("idempotent_duplicate"),
        }
    }
    return IntakeResolution(
        status=status,
        action="assigned_stock_sale",
        reason=reason,
        deal_id=deal.deal_id,
        account=deal.internal_account,
        operations=[operation],
        diagnostics=diagnostics,
    )


def _missing_account_mapping_diagnostics(deal: NormalizedTradeDeal) -> dict[str, Any]:
    return {
        "futu_account_id": deal.futu_account_id,
        "visible_account_fields": dict(deal.visible_account_fields or {}),
        "account_mapping_keys": list(deal.account_mapping_keys or []),
    }


def _missing_required_fields_diagnostics(deal: NormalizedTradeDeal, missing: list[str]) -> dict[str, Any]:
    normalization = dict(getattr(deal, "normalization_diagnostics", {}) or {})
    multiplier_resolution = dict(normalization.get("multiplier_resolution") or {})
    symbol_info = dict(normalization.get("symbol") or {})
    retryable = set(missing) == {"multiplier"} and not multiplier_resolution.get("errors")
    return {
        "retryable": retryable,
        "missing_fields": list(missing),
        "canonical_symbol": deal.symbol,
        "raw_symbol_fields": dict(symbol_info.get("raw_fields") or {}),
        "multiplier_resolution": multiplier_resolution,
        "futu_account_id": deal.futu_account_id,
        "visible_account_fields": dict(deal.visible_account_fields or {}),
    }


def _invalid_required_fields_diagnostics(invalid: list[str]) -> dict[str, Any]:
    return {
        "retryable": False,
        "invalid_fields": list(invalid),
    }


def _required_open_missing(deal: NormalizedTradeDeal) -> list[str]:
    src = {
        "deal_id": deal.deal_id,
        "account": deal.internal_account,
        "symbol": deal.symbol,
        "option_type": deal.option_type,
        "contracts": deal.contracts,
        "price": deal.price,
        "strike": deal.strike,
        "multiplier": deal.multiplier,
        "expiration_ymd": deal.expiration_ymd,
        "currency": deal.currency,
        "trade_time_ms": deal.trade_time_ms,
    }
    return [k for k, v in src.items() if v in (None, "")]


def _required_open_invalid(deal: NormalizedTradeDeal) -> list[str]:
    invalid: list[str] = []
    try:
        if deal.contracts is not None and int(deal.contracts) <= 0:
            invalid.append("contracts")
    except Exception:
        invalid.append("contracts")
    try:
        if deal.strike is not None and float(deal.strike) <= 0:
            invalid.append("strike")
    except Exception:
        invalid.append("strike")
    try:
        require_option_multiplier(deal.multiplier)
    except Exception:
        invalid.append("multiplier")
    return invalid


def _required_close_missing(deal: NormalizedTradeDeal) -> list[str]:
    src = {
        "multiplier": deal.multiplier,
        "deal_id": deal.deal_id,
        "account": deal.internal_account,
        "symbol": deal.symbol,
        "option_type": deal.option_type,
        "contracts": deal.contracts,
        "price": deal.price,
        "strike": deal.strike,
        "expiration_ymd": deal.expiration_ymd,
        "trade_time_ms": deal.trade_time_ms,
    }
    return [k for k, v in src.items() if v in (None, "")]


def load_close_candidate_records(repo: OptionPositionsRepoLike) -> list[dict[str, Any]]:
    return list_close_lot_candidates(repo)


def match_close_positions(repo: OptionPositionsRepoLike, deal: NormalizedTradeDeal) -> list[CloseMatch]:
    return list(match_close_targets(repo, deal).matches)


def match_close_targets(repo: OptionPositionsRepoLike, deal: NormalizedTradeDeal) -> CloseTargetResolution:
    try:
        multiplier = require_option_multiplier(deal.multiplier)
        resolution = resolve_broker_trade_close_targets(repo, deal=deal)
        for match in resolution.matches:
            fields = match.candidate.raw_fields
            if require_option_multiplier(fields.get("multiplier")) != multiplier:
                raise ValueError("unsupported_contract_multiplier")
            if fields.get("deliverable"):
                raise ValueError("unsupported_contract_deliverable")
        return resolution
    except LotCloseResolutionError as exc:
        if exc.code == "invalid_quantity":
            raise ValueError("contracts must be > 0 for close matching") from exc
        if exc.code == "insufficient_contracts":
            remaining = exc.remaining_contracts
            if remaining is not None:
                raise ValueError(f"close_match_insufficient_contracts: remaining={remaining}") from exc
            raise ValueError("close_match_insufficient_contracts") from exc
        if exc.code == "not_found":
            raise ValueError("close_match_not_found") from exc
        raise ValueError(str(exc)) from exc


def resolve_trade_deal(deal: NormalizedTradeDeal, *, repo: OptionPositionsRepoLike, **kwargs: Any) -> IntakeResolution:
    from contextlib import nullcontext
    from src.application.ledger.api import with_sqlite_repo_writer_lock
    with with_sqlite_repo_writer_lock(repo) if kwargs.get("apply_changes") else nullcontext():
        return _resolve_trade_deal(deal, repo=repo, **kwargs)


def _resolve_trade_deal(
    deal: NormalizedTradeDeal,
    *,
    repo: OptionPositionsRepoLike,
    state: dict[str, Any] | None,
    apply_changes: bool,
    persist_trade_event_fn=None,
    retry_failed_deal: bool = False,
    retry_skipped_deal: bool = False,
    retry_with_new_associations: bool = False,
    wheel_start_enabled: bool = False,
    notification_status: str = "pending",
    config: dict[str, Any] | None = None,
    symbol_aliases: dict[str, Any] | None = None,
) -> IntakeResolution:
    persist_fn = persist_trade_event_fn or record_normalized_trade_event
    execution = deal.execution_input
    if execution:
        strict = bool(deal.raw_payload.get("instrument_ref") or deal.raw_payload.get("execution_input"))
        errors = list(execution.get("errors") or [])
        admission_errors = errors if strict else [
            error for error in errors if error.startswith(("invalid:", "unsupported:"))
            or error == "missing:instrument_ref.asset_type"
        ]
        ref = execution.get("broker_account_ref") or {}
        instrument = execution.get("instrument_ref") or {}
        if ref.get("environment") not in (None, "REAL"):
            admission_errors.append("unsupported:ledger_environment")
        if instrument.get("deliverable"):
            admission_errors.append("unsupported:ledger_deliverable")
        events_fn = getattr(repo, "list_trade_events", None)
        events = list(events_fn()) if callable(events_fn) else []
        stock_events_fn = getattr(repo, "list_assigned_stock_events", None)
        stock_events = list(stock_events_fn()) if callable(stock_events_fn) else []
        incoming_contract = contract_key(deal.symbol, deal.option_type, deal.expiration_ymd, deal.strike)
        for event in [*events, *stock_events]:
            fields = event.get("contract_key") or event
            if str(fields.get("account") or "").lower() != deal.internal_account:
                continue
            raw = event if event.get("stock_event_id") else event.get("raw_payload") or {}
            stored_ref = (raw.get("execution_input") or {}).get("broker_account_ref") or {}
            physical_ids = (raw.get("futu_account_id"), stored_ref.get("external_account_id"))
            if any(physical and str(physical) != str(deal.futu_account_id) for physical in physical_ids):
                admission_errors.append("unsupported:multiple_physical_accounts_in_projection")
            if (instrument.get("asset_type") == "option" and deal.multiplier is not None
                    and contract_key(fields.get("underlying_symbol"), fields.get("option_type"),
                                     fields.get("expiration_ymd"), fields.get("strike")) == incoming_contract
                    and event.get("multiplier") is not None
                    and float(event["multiplier"]) != deal.multiplier):
                admission_errors.append("unsupported:ledger_contract_multiplier")
        if admission_errors:
            return _failure(status="unresolved", action=None, reason="execution_admission_failed",
                            deal=deal, diagnostics={"retryable": False, "errors": admission_errors})
        try:
            recorded = (
                completed_ledger_execution_events(
                    events,
                    deal,
                    symbol_aliases=symbol_aliases,
                    config=config,
                )
                if (symbol_aliases is not None or config is not None)
                else completed_ledger_execution_events(events, deal)
            )
        except ValueError as exc:
            return _failure(status="unresolved", action=None, reason=str(exc), deal=deal,
                            diagnostics={"retryable": False, "errors": [str(exc)]})
        if recorded:
            effective_action = execution_event_action(recorded)
            if effective_action is None:
                return _failure(status="unresolved", action=None, reason="trade_execution_applied_action_conflict",
                                deal=deal, diagnostics={"retryable": False})
            from src.application.ledger.api import verify_normalized_execution_replay
            try:
                verify_normalized_execution_replay(
                    deal,
                    recorded,
                    ledger_rows=events,
                    symbol_aliases=symbol_aliases,
                    config=config,
                )
            except ValueError as exc:
                return _failure(
                    status="unresolved",
                    action=None,
                    reason=str(exc),
                    deal=deal,
                    diagnostics={"retryable": False, "errors": [str(exc)]},
                )
            if execution.get("external_order_id") and execution.get("external_order_namespace"):
                legacy_rows = [row for row in recorded if not execution_identity_from_input(
                    (row.get("raw_payload") or {}).get("execution_input"),
                )]
                if legacy_rows:
                    # The complete legacy group is already proven above; only its
                    # existing durable order binding can be read back without migration.
                    if len(legacy_rows) != len(recorded) or any(
                        str((row.get("raw_payload") or {}).get(field) or "").strip() != execution[source_field]
                        for row in legacy_rows
                        for field, source_field in (
                            ("order_id", "external_order_id"),
                            ("external_order_namespace", "external_order_namespace"),
                        )
                    ):
                        return _failure(
                            status="unresolved", action=None, reason="legacy_execution_evidence_required", deal=deal,
                            diagnostics={"retryable": False, "errors": ["legacy_order_binding_not_proven"]},
                        )
                elif apply_changes:
                    from src.application.ledger.api import reconcile_normalized_execution_order_identity
                    try:
                        recorded = reconcile_normalized_execution_order_identity(
                            repo,
                            deal,
                            symbol_aliases=symbol_aliases,
                            config=config,
                        )
                    except ValueError as exc:
                        return _failure(status="unresolved", action=None, reason=str(exc), deal=deal,
                                        diagnostics={"retryable": False, "errors": [str(exc)]})
                    if not recorded:
                        return _failure(
                            status="unresolved", action=None, reason="trade_execution_order_binding_event_missing", deal=deal,
                            diagnostics={"retryable": False, "errors": ["trade_execution_order_binding_event_missing"]},
                        )
            notifications_fn = getattr(repo, "list_trade_lifecycle_notifications", None)
            from src.application.ledger.api import futu_compatibility_source_key
            original = recorded[0]
            original_raw = original.get("raw_payload") or {}
            source_key = futu_compatibility_source_key(
                account=original.get("account"),
                futu_account_id=original_raw.get("futu_account_id"),
                source_deal_id=original_raw.get("source_deal_id"),
                execution_input=original_raw.get("execution_input"),
            )
            notifications = (notifications_fn(case_id=f"close:{source_key}")
                             if effective_action == "close" and callable(notifications_fn) else [])
            return _failure(
                status="skipped", action=effective_action, reason="ledger_recorded", deal=deal,
                operations=recorded_trade_operations(recorded,
                    notification_outbox_id=notifications[0]["outbox_id"] if notifications else None),
            )
    state_entry = _deal_state_entry(state, deal)
    economic_hash = lifecycle_deal_economic_hash(deal)
    if state_entry is not None:
        existing_economic_hash = str(
            state_entry[1].get("economic_payload_hash") or ""
        ).strip()
        comparison_hash = economic_hash
        prior_diagnostics = dict(state_entry[1].get("diagnostics") or {})
        if (
            _state_entry_is_retryable_unresolved(state_entry)
            and prior_diagnostics.get("missing_fields") == ["multiplier"]
            and not (prior_diagnostics.get("multiplier_resolution") or {}).get("errors")
        ):
            # Only the unresolved derived multiplier may change on recovery.
            # The remaining broker economic facts must still match exactly.
            comparison_hash = lifecycle_deal_economic_hash(replace(deal, multiplier=None))
        if (
            existing_economic_hash
            and existing_economic_hash != comparison_hash
        ):
            return _failure(
                status="failed",
                action="lifecycle",
                reason="broker_deal_economic_conflict",
                deal=deal,
                diagnostics={
                    "retryable": False,
                    "existing_economic_payload_hash": (
                        existing_economic_hash
                    ),
                    "incoming_economic_payload_hash": economic_hash,
                },
            )
    can_retry_existing_deal = _state_entry_is_retryable_unresolved(state_entry) or (
        retry_failed_deal and (_state_entry_is_failed(state_entry) or (
            state_entry is not None and state_entry[0] == "unresolved_deal_ids"
            and str(state_entry[1].get("reason") or "").startswith("unknown_position_effect")
        ))
    ) or (
        retry_skipped_deal
        and state_entry is not None
        and (
            (state_entry[0] == "processed_deal_ids"
             and state_entry[1].get("status") == "skipped"
             and state_entry[1].get("reason") == "not_option_deal")
            or (state_entry[0] == "unresolved_deal_ids"
                and state_entry[1].get("status") == "unresolved"
                and state_entry[1].get("reason") == "ambiguous_lifecycle_case_match")
        )
        and bool(economic_hash)
        and state_entry[1].get("economic_payload_hash") == economic_hash
        and state_entry[1].get("futu_account_id") == deal.futu_account_id
    ) or (
        retry_with_new_associations
        and broker_deal_key(deal).startswith("execution:v1:")
        and state_entry is not None
        and (state_entry[0], state_entry[1].get("status")) in {
            ("unresolved_deal_ids", "unresolved"), ("failed_deal_ids", "failed"),
        }
    )
    if state_entry is not None and not can_retry_existing_deal:
        return _failure(status="skipped", action=None, reason="duplicate_deal_id", deal=deal)

    if not deal.deal_id:
        return _failure(status="unresolved", action=None, reason="missing_required_fields:deal_id", deal=deal)
    if deal.symbol and not deal.option_type and not deal.internal_account:
        return _failure(status="skipped", action=None, reason="not_option_deal", deal=deal)
    if not deal.internal_account:
        diagnostics = _missing_account_mapping_diagnostics(deal)
        futu_account_id = str(diagnostics.get("futu_account_id") or "").strip()
        reason = "missing_account_mapping"
        if futu_account_id:
            reason += f":futu_account_id={futu_account_id}"
        return _failure(
            status="unresolved",
            action=None,
            reason=reason,
            deal=deal,
                diagnostics=diagnostics,
        )
    if not broker_deal_key(deal):
        return _failure(
            status="unresolved",
            action=None,
            reason="identity_needs_review",
            deal=deal,
            diagnostics={
                "retryable": False,
                "identity_status": "identity_needs_review",
                "required_fields": [
                    "deal_id",
                    "internal_account",
                    "futu_account_id",
                ],
            },
        )
    if deal.symbol and not deal.option_type and str(deal.side or "").lower() == "sell":
        lifecycle_preview = resolve_lifecycle_trade_deal(
            deal, repo=repo, apply_changes=False,
            wheel_start_enabled=wheel_start_enabled,
        )
        assigned_preview = _resolve_broker_assigned_stock_sale(
            deal, repo=repo, apply_changes=False,
        )
        if lifecycle_preview is not None and assigned_preview is not None:
            return _failure(
                status="unresolved", action=None,
                reason="ambiguous_stock_trade_ownership", deal=deal,
                diagnostics={
                    "lifecycle_reason": lifecycle_preview.reason,
                    "assigned_stock_sale_reason": assigned_preview.reason,
                },
            )
        if assigned_preview is not None:
            if not apply_changes or assigned_preview.status != "dry_run":
                return assigned_preview
            return _resolve_broker_assigned_stock_sale(
                deal, repo=repo, apply_changes=True,
            )
        if lifecycle_preview is not None:
            if not apply_changes:
                return _from_lifecycle_resolution(deal, lifecycle_preview)
            lifecycle_applied = resolve_lifecycle_trade_deal(
                deal,
                repo=repo, apply_changes=True,
                wheel_start_enabled=wheel_start_enabled,
                notification_status=notification_status,
                symbol_aliases=symbol_aliases,
                config=config,
            )
            if lifecycle_applied is None:
                return _failure(
                    status="unresolved", action=None,
                    reason="stock_trade_candidate_changed", deal=deal,
                )
            return _from_lifecycle_resolution(deal, lifecycle_applied)
    if _is_zero_price_option_close_candidate(deal):
        # The lifecycle gate needs position_effect == "close", but the broker
        # spelling SELL does not normalize to close. Infer it from ledger
        # context first so this leg reaches option_zero_price_close evidence
        # instead of the expire_auto_close bypass that BUY_BACK escapes (#1075).
        inference = _infer_missing_position_effect(deal, repo=repo)
        if inference.deal is not None:
            deal = inference.deal
    lifecycle_result = resolve_lifecycle_trade_deal(
        deal,
        repo=repo,
        apply_changes=apply_changes,
        wheel_start_enabled=wheel_start_enabled,
        notification_status=notification_status,
        symbol_aliases=symbol_aliases,
        config=config,
    )
    if lifecycle_result is not None and lifecycle_result.handled:
        return _from_lifecycle_resolution(deal, lifecycle_result)
    if deal.symbol and not deal.option_type:
        assigned_stock_sale = _resolve_broker_assigned_stock_sale(deal, repo=repo, apply_changes=apply_changes)
        if assigned_stock_sale is not None:
            return assigned_stock_sale
        return _failure(status="skipped", action=None, reason="not_option_deal", deal=deal)
    if not deal.symbol or not deal.option_type:
        return _failure(status="skipped", action=None, reason="not_option_deal", deal=deal)
    position_effect_diagnostics: dict[str, Any] = {}
    if (deal.position_effect not in ("open", "close") and deal.side in {"buy", "sell"}
            and deal.price is not None and deal.price > 0):
        missing = _required_open_missing(deal)
        invalid = _required_open_invalid(deal)
        if missing or invalid:
            return _failure(status="unresolved", action=None, reason="missing_required_fields:" + ",".join(missing)
                            if missing else "invalid_required_fields:" + ",".join(invalid), deal=deal,
                            diagnostics={"retryable": False, "missing_fields": missing, "invalid_fields": invalid})
        problem = _inference_order_problem(
            repo,
            deal,
            symbol_aliases=symbol_aliases,
            config=config,
        )
        if problem:
            return _failure(status="unresolved", action=None, reason=f"unknown_position_effect:{problem}",
                            deal=deal, diagnostics={"retryable": False})
        try:
            operations = allocate_broker_option_execution(
                repo,
                deal,
                apply_changes=apply_changes,
                symbol_aliases=symbol_aliases,
                config=config,
            )
        except (LotCloseResolutionError, ValueError) as exc:
            return _failure(status="unresolved", action=None, reason=str(exc), deal=deal,
                            diagnostics={"retryable": False})
        effects = {"close" if op.contracts_to_close is not None else "open" for op in operations}
        action = "open_close" if len(effects) == 2 else next(iter(effects))
        diagnostics = {"position_effect_inference": {"source": "ledger_context", "decision": action}}
        closes = [op for op in operations if op.contracts_to_close is not None]
        if apply_changes and closes:
            verification = _verify_applied_close_projection(repo=repo, operations=closes)
            diagnostics["post_write_projection_verification"] = verification
            if not verification["ok"]:
                return _failure(status="failed", action=action, reason="projection_verification_failed",
                                deal=deal, operations=operations, diagnostics=diagnostics)
        return IntakeResolution(status="applied" if apply_changes else "dry_run", action=action,
            reason=("applied_" if apply_changes else "preview_") + action,
            deal_id=deal.deal_id, account=deal.internal_account, operations=operations, diagnostics=diagnostics)
    if deal.position_effect not in ("open", "close"):
        inference = _infer_missing_position_effect(deal, repo=repo)
        if inference.deal is None:
            return _failure(
                status="unresolved",
                action=None,
                reason=inference.reason,
                deal=deal,
                diagnostics=inference.diagnostics,
            )
        deal = inference.deal
        position_effect_diagnostics = {"position_effect_inference": inference.diagnostics}

    if deal.position_effect == "open":
        if deal.side not in {"sell", "buy"}:
            return _failure(status="unresolved", action="open", reason="unsupported_open_side", deal=deal)
        missing = _required_open_missing(deal)
        if missing:
            return _failure(
                status="unresolved",
                action="open",
                reason="missing_required_fields:" + ",".join(missing),
                deal=deal,
                diagnostics=_missing_required_fields_diagnostics(deal, missing),
            )
        invalid = _required_open_invalid(deal)
        if invalid:
            return _failure(
                status="unresolved",
                action="open",
                reason="invalid_required_fields:" + ",".join(invalid),
                deal=deal,
                diagnostics=_invalid_required_fields_diagnostics(invalid),
            )
        if apply_changes:
            return IntakeResolution(
                status="applied",
                action="open",
                reason="applied_open",
                deal_id=deal.deal_id,
                account=deal.internal_account,
                operations=[
                    apply_trade_open_with(
                        repo,
                        deal,
                        persist_trade_event_fn=persist_fn,
                        symbol_aliases=symbol_aliases,
                        config=config,
                    )
                ],
                diagnostics=position_effect_diagnostics,
            )
        preview = preview_trade_open(deal)
        return IntakeResolution(
            status="dry_run",
            action="open",
            reason="preview_open",
            deal_id=deal.deal_id,
            account=deal.internal_account,
            operations=[BrokerTradeOperation(action="open", fields=preview.fields)],
            diagnostics=position_effect_diagnostics,
        )

    missing = _required_close_missing(deal)
    if deal.side not in {"buy", "sell"}:
        return _failure(status="unresolved", action="close", reason="unsupported_close_side", deal=deal)
    if missing:
        return _failure(
            status="unresolved",
            action="close",
            reason="missing_required_fields:" + ",".join(missing),
            deal=deal,
            diagnostics=_missing_required_fields_diagnostics(deal, missing),
        )
    try:
        close_target_resolution = match_close_targets(repo, deal)
    except ValueError as exc:
        return _failure(status="unresolved", action="close", reason=str(exc), deal=deal)
    matches = list(close_target_resolution.matches)
    close_target_diagnostics = {"close_target_resolution": close_target_resolution.to_dict()}

    operations: list[BrokerTradeOperation] = []
    if apply_changes:
        operations = apply_trade_close_with(
            repo,
            matches=matches,
            deal=deal,
            persist_trade_event_fn=persist_fn,
            close_target_resolution=close_target_resolution,
            symbol_aliases=symbol_aliases,
            config=config,
        )
        verification = _verify_applied_close_projection(repo=repo, operations=operations)
        if not verification["ok"]:
            return _failure(
                status="failed",
                action="close",
                reason="projection_verification_failed",
                deal=deal,
                operations=operations,
                diagnostics={**close_target_diagnostics, "post_write_projection_verification": verification},
            )
        return IntakeResolution(
            status="applied",
            action="close",
            reason="applied_close",
            deal_id=deal.deal_id,
            account=deal.internal_account,
            operations=operations,
            diagnostics={
                **position_effect_diagnostics,
                **close_target_diagnostics,
                "post_write_projection_verification": verification,
            },
        )

    operations = preview_trade_close(
        repo,
        matches=matches,
        deal=deal,
        close_target_resolution=close_target_resolution,
    )
    return IntakeResolution(
        status="dry_run",
        action="close",
        reason="preview_close",
        deal_id=deal.deal_id,
        account=deal.internal_account,
        operations=operations,
        diagnostics={**position_effect_diagnostics, **close_target_diagnostics},
    )


def _deal_state_entry(
    state: dict[str, Any] | None,
    deal: NormalizedTradeDeal,
) -> tuple[str, dict[str, Any]] | None:
    scoped_key = broker_deal_key(deal)
    entry = lookup_deal_state_entry(state, scoped_key)
    return entry


def _state_entry_is_retryable_unresolved(
    entry: tuple[str, dict[str, Any]] | None,
) -> bool:
    if entry is None:
        return False
    bucket, payload = entry
    return (
        bucket == "unresolved_deal_ids"
        and str(payload.get("status") or "").strip().lower() == "unresolved"
        and bool(payload.get("retryable"))
    )


def _state_entry_is_failed(
    entry: tuple[str, dict[str, Any]] | None,
) -> bool:
    if entry is None:
        return False
    bucket, payload = entry
    return (
        bucket == "failed_deal_ids"
        and str(payload.get("status") or "").strip().lower() == "failed"
    )


def _is_zero_price_option_close_candidate(deal: NormalizedTradeDeal) -> bool:
    """A zero-price option close whose position effect is still missing.

    Mirrors ``trades.lifecycle._is_zero_price_option_close`` minus the
    ``position_effect`` requirement, which is exactly the field being inferred.
    """
    if deal.position_effect not in (None, ""):
        return False
    if not deal.option_type or str(deal.side or "").lower() not in {"buy", "sell"}:
        return False
    try:
        if float(deal.price) != 0.0:
            return False
    except (TypeError, ValueError):
        return False
    return bool(deal.expiration_ymd and deal.trade_time_ms)


def _infer_missing_position_effect(
    deal: NormalizedTradeDeal,
    *,
    repo: OptionPositionsRepoLike,
) -> _PositionEffectInference:
    base_diagnostics = {
        "source": "ledger_context",
        "original_position_effect": deal.position_effect,
        "side": deal.side,
        "option_type": deal.option_type,
    }
    if deal.side not in {"buy", "sell"}:
        return _PositionEffectInference(
            deal=None,
            reason="unknown_position_effect",
            diagnostics={**base_diagnostics, "decision": "unsupported_side"},
        )
    missing_identity = [
        key
        for key, value in {
            "contracts": deal.contracts,
            "strike": deal.strike,
            "expiration_ymd": deal.expiration_ymd,
        }.items()
        if value in (None, "")
    ]
    if missing_identity:
        return _PositionEffectInference(
            deal=None,
            reason="unknown_position_effect",
            diagnostics={**base_diagnostics, "decision": "missing_inference_identity", "missing_fields": missing_identity},
        )

    close_deal = replace(deal, position_effect="close")
    close_candidate_summary = _close_candidate_summary(repo, close_deal)
    try:
        close_target_resolution = resolve_broker_trade_close_targets(repo, deal=close_deal)
    except LotCloseResolutionError as exc:
        close_diagnostics = {
            "close_match_error": exc.code,
            "close_candidate_summary": close_candidate_summary,
        }
        if close_candidate_summary["exact_contract_count"] > 0:
            return _PositionEffectInference(
                deal=None,
                reason=f"unknown_position_effect:{exc.code}",
                diagnostics={**base_diagnostics, **close_diagnostics, "decision": "close_target_unresolved"},
            )
    else:
        if not deal.trade_time_ms or any(
            match.candidate is None
            or not match.candidate.opened_at
            or match.candidate.opened_at > deal.trade_time_ms
            for match in close_target_resolution.matches
        ):
            return _PositionEffectInference(
                deal=None,
                reason="unknown_position_effect:close_history_unproven",
                diagnostics={**base_diagnostics, "decision": "close_history_unproven"},
            )
        inferred = replace(
            close_deal,
            raw_payload=_with_position_effect_inference_payload(
                close_deal.raw_payload,
                inferred_effect="close",
                reason="matched_existing_position_lot",
            ),
        )
        return _PositionEffectInference(
            deal=inferred,
            reason="inferred_close",
            diagnostics={
                **base_diagnostics,
                "decision": "close",
                "close_target_resolution": close_target_resolution.to_dict(),
            },
        )

    return _PositionEffectInference(
        deal=None,
        reason="unknown_position_effect",
        diagnostics={
            **base_diagnostics,
            "decision": "not_inferred",
            "close_candidate_summary": close_candidate_summary,
        },
    )


def _with_position_effect_inference_payload(
    raw_payload: dict[str, Any],
    *,
    inferred_effect: str,
    reason: str,
) -> dict[str, Any]:
    payload = dict(raw_payload or {})
    payload.setdefault(
        "position_effect_inference",
        {
            "source": "ledger_context",
            "inferred_position_effect": inferred_effect,
            "reason": reason,
        },
    )
    return payload


def _close_candidate_summary(repo: OptionPositionsRepoLike, deal: NormalizedTradeDeal) -> dict[str, Any]:
    return summarize_broker_trade_close_candidates(repo, deal=deal)


def _verify_applied_close_projection(*, repo: OptionPositionsRepoLike, operations: list[BrokerTradeOperation]) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for operation in operations:
        payload = operation.to_payload()
        lot_id = str(payload.get("record_id") or "").strip()
        raw_result = payload.get("result")
        result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        raw_ledger_preflight = payload.get("ledger_preflight")
        ledger_preflight: dict[str, Any] = raw_ledger_preflight if isinstance(raw_ledger_preflight, dict) else {}

        explicit_unmatched = _safe_int(result.get("unmatched_explicit_close_count"))
        heuristic_unmatched = _safe_int(result.get("unmatched_heuristic_close_count"))
        if explicit_unmatched or heuristic_unmatched:
            errors.append(
                {
                    "record_id": lot_id or None,
                    "code": "projection_unmatched_close",
                    "unmatched_explicit_close_count": explicit_unmatched,
                    "unmatched_heuristic_close_count": heuristic_unmatched,
                    "projection_diagnostics": result.get("projection_diagnostics") or [],
                }
            )
        projection_errors = [
            dict(item)
            for item in list(result.get("projection_diagnostics") or [])
            if isinstance(item, dict) and str(item.get("severity") or "").strip().lower() == "error"
        ]
        if projection_errors:
            errors.append(
                {
                    "record_id": lot_id or None,
                    "code": "projection_error",
                    "projection_diagnostics": projection_errors,
                }
            )

        expected_after = ledger_preflight.get("contracts_open_after")
        has_projection_result = result.get("position_lot_count") is not None or "projection_diagnostic_count" in result
        if lot_id and expected_after is not None and has_projection_result:
            try:
                fields = repo.get_record_fields(lot_id)
                actual_after = _contracts_open(fields)
            except Exception as exc:
                errors.append(
                    {
                        "record_id": lot_id,
                        "code": "target_lot_read_failed",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            check = {
                "record_id": lot_id,
                "contracts_open_before": ledger_preflight.get("contracts_open_before"),
                "contracts_to_close": ledger_preflight.get("contracts_to_close"),
                "expected_contracts_open_after": _safe_int(expected_after),
                "actual_contracts_open_after": actual_after,
            }
            checks.append(check)
            if actual_after != _safe_int(expected_after):
                errors.append({"record_id": lot_id, "code": "target_lot_contracts_open_mismatch", **check})

    return {"ok": not errors, "checks": checks, "errors": errors}


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0


def _contracts_open(fields: dict[str, Any]) -> int:
    if fields.get("contracts_open") not in (None, ""):
        return _safe_int(fields.get("contracts_open"))
    return _safe_int(fields.get("contracts"))

def _inference_order_problem(
    repo: Any,
    deal: Any,
    *,
    symbol_aliases: Any | None = None,
    config: Any | None = None,
) -> str | None:
    """Known chronology gaps cannot be resolved using current holdings."""
    import json
    import sqlite3
    from collections.abc import Mapping
    from contextlib import closing
    from pathlib import Path
    from datetime import datetime
    from domain.domain.trade_contract_identity import canonical_contract_symbol, contract_key
    from domain.domain.trade_execution import canonical_trade_execution_content
    from src.application.symbol_aliases import symbol_aliases_from_config
    from src.application.trades.deal_identity import broker_deal_key, broker_deal_key_from_payload, structured_deal_keys_from_ledger_event
    from src.application.trades.inbox_authority import resolve_execution_inbox_path

    trusted_aliases: dict[str, str] = {}
    if isinstance(config, Mapping):
        for raw_key, raw_val in symbol_aliases_from_config(config).items():
            k = str(raw_key or "").strip().upper()
            v = str(raw_val or "").strip().upper()
            if k and v:
                trusted_aliases[k] = v
    if isinstance(symbol_aliases, Mapping):
        for raw_key, raw_val in symbol_aliases.items():
            k = str(raw_key or "").strip().upper()
            v = str(raw_val or "").strip().upper()
            if k and v:
                trusted_aliases[k] = v
    aliases_arg = trusted_aliases or None

    key = contract_key(
        canonical_contract_symbol(deal.symbol, symbol_aliases=aliases_arg) or deal.symbol,
        deal.option_type,
        deal.expiration_ymd,
        deal.strike,
    )
    events = list(repo.list_trade_events())
    # Effective chronology; retain raw events below for pending execution proof.
    for event in active_ledger_events(events):
        fields = event.get("contract_key") or event
        if str(fields.get("account") or "").lower() != deal.internal_account:
            continue
        event_symbol = fields.get("underlying_symbol") or fields.get("symbol")
        if contract_key(
            canonical_contract_symbol(event_symbol, symbol_aliases=aliases_arg) or event_symbol,
            fields.get("option_type"),
            fields.get("expiration_ymd"),
            fields.get("strike"),
        ) != key:
            continue
        if int(event.get("event_time_ms") or event.get("trade_time_ms") or 0) >= deal.trade_time_ms:
            return "later_or_same_time_ledger_event"
    candidate = getattr(repo, "primary_repo", repo)
    rows = [{"broker_deal_key": broker_deal_key_from_payload(payload, account_mapping=None),
             "payload_json": json.dumps(payload)}
            for payload in getattr(repo, "inference_pending_payloads", [])]
    if getattr(candidate, "db_path", None):
        path = resolve_execution_inbox_path(repo, Path(candidate.db_path).with_name(Path(candidate.db_path).name + ".trade_intake_inbox.sqlite3"))
        if Path(path).exists():
            with closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='trade_inbox'").fetchone():
                    rows.extend(conn.execute("SELECT broker_deal_key, payload_json FROM trade_inbox").fetchall())
    from src.application.ledger.api import execution_event_set_is_complete, valid_void_target_event_id

    current_deal_key = broker_deal_key(deal)
    voided = {valid_void_target_event_id(event) for event in events}
    events_by_deal_key: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        for dk in structured_deal_keys_from_ledger_event(event):
            events_by_deal_key.setdefault(dk, []).append(event)
    complete_booked_deal_keys = {
        dk
        for dk, related in events_by_deal_key.items()
        if related
        and execution_event_set_is_complete(related)
        and not any(event["event_id"] in voided for event in related)
    }
    for row in rows:
        row_deal_key = row["broker_deal_key"]
        if row_deal_key == current_deal_key or row_deal_key in complete_booked_deal_keys:
            continue
        payload = json.loads(row["payload_json"])
        content = canonical_trade_execution_content(payload)
        economic = content["economic"]
        account = economic["account"]
        source_account = (deal.execution_input or {}).get("broker_account_ref") or {}
        if any(str(account.get(field) or "") != str(source_account.get(field) or "")
               for field in ("broker_id", "external_account_id", "environment")):
            continue
        instrument = economic["instrument"]
        row_symbol = instrument.get("symbol")
        if contract_key(
            canonical_contract_symbol(row_symbol, symbol_aliases=aliases_arg) or row_symbol,
            instrument.get("option_type"),
            instrument.get("expiration_ymd"),
            instrument.get("strike"),
        ) != key:
            continue
        occurred = economic.get("occurred_at_utc")
        try:
            stamp = int(datetime.fromisoformat(str(occurred).replace("Z", "+00:00")).timestamp() * 1000)
        except (ValueError, TypeError):
            return "pending_trade_time_unavailable"
        if stamp > deal.trade_time_ms:
            continue
        # Durable group proof, not Inbox's handled flag, decides whether a predecessor is booked.
        return "earlier_or_same_time_pending_execution"
    return None
