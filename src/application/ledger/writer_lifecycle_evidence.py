from __future__ import annotations

from domain.domain.trade_contract_identity import require_option_multiplier

from collections import Counter
from dataclasses import replace

from domain.domain.lifecycle_allocation import allocation_id_for, terminal_event_id_for

from domain.domain.assigned_stock import assigned_stock_sale_allocations
from domain.domain.ledger.identity import position_key_for
from domain.domain.option_position_identity import normalize_side

from src.application.cash_conversion import (
    attach_assigned_stock_sale_cash_conversions,
    load_cash_fx_payload,
)
from src.application.ledger.assigned_stock_projection import (
    project_assigned_stock_lifecycle_from_rows,
)
from src.application.ledger.current_decision_assigned_stock import (
    compact_assigned_stock_view,
)
from src.application.ledger.external_event_key import (
    broker_deal_completion_payload,
    execution_identity_from_input,
    futu_compatibility_source_key,
)
from src.application.ledger.lot_resolver import (
    contract_key_from_lot_fields,
    lot_contract_value,
)
from src.application.ledger.writer_trade_events import (
    _enrich_execution_order_identity,
)

from .writer_common import (
    Any,
    ContractKey,
    Decimal,
    InvalidOperation,
    LifecycleAttemptAuditEnvelope,
    Sequence,
    advance_direct_lifecycle_anchor_resolution,
    build_initial_lifecycle_case_decision_fact,
    build_lifecycle_case,
    build_notification_intent,
    build_source_consumption_claim,
    canonical_payload_hash,
    canonical_state_fingerprint,
    capture_current_decision_projection_fence,
    date,
    datetime,
    effective_contracts_open,
    effective_expiration_ymd,
    effective_strike,
    expiration_observation_start_ms,
    finalize_current_decision_projection,
    lifecycle_evidence_facts,
    normalize_currency,
    read_current_assigned_stock_fact,
    resolve_allocations,
    symbol_market,
    timezone,
    update_assigned_stock_fact,
    utc_now_ms,
    validate_assigned_stock_fact,
    with_sqlite_repo_transaction,
    write_lifecycle_case_decision_fact,
)

from .writer_decision import (
    _advance_settlement_admission_head,
    _append_lifecycle_observation_attempt,
    _begin_lifecycle_decision_projection,
    _defer_lifecycle_decision_projection,
    _finish_lifecycle_attempt_cleanup,
    _finish_lifecycle_decision_projection,
    _match_lifecycle_attempt_replay,
    _persist_direct_stock_settlement_evidence,
    _persist_settlement_admission_evidence,
    _prepare_settlement_admission,
    _require_lifecycle_generation,
)

from .writer_lifecycle_support import (
    _allocate_lifecycle_reservation,
    _effective_void_target_ids,
    _lifecycle_notification_transition,
    _lifecycle_state_payload,
    _matching_lifecycle_lots,
    _positive_lifecycle_contracts,
    _require_duplicate_settlement_issue_state,
    _require_settlement_foreign_keys_clean,
    _validate_existing_lifecycle_evidence,
    _validate_existing_zero_price_evidence,
)


def _assigned_stock_final_cutoff_ms(
    rows: dict[str, Any],
    *,
    trade_time_ms: int,
) -> int:
    cutoff = int(trade_time_ms)
    for key in ("trade_events", "account_assigned_stock_events"):
        for row in rows.get(key) or []:
            if not isinstance(row, dict):
                continue
            for field in ("event_time_ms", "trade_time_ms"):
                try:
                    cutoff = max(cutoff, int(row.get(field) or 0))
                except (TypeError, ValueError):
                    continue
    return cutoff


def _assigned_stock_sale_ids(
    report: dict[str, Any],
    *,
    lot_id: str,
) -> set[str]:
    return {
        str(row.get("stock_event_id") or row.get("event_id") or "").strip()
        for row in report.get("assigned_stock_sale_rows") or []
        if isinstance(row, dict)
        and str(row.get("stock_lot_id") or "").strip() == lot_id
        and str(row.get("stock_event_id") or row.get("event_id") or "").strip()
    }


def _assigned_stock_coverage_intervals(
    report: dict[str, Any],
    *,
    lot_id: str,
) -> Counter[tuple[Any, ...]]:
    return Counter(
        (
            str(row.get("open_event_id") or "").strip(),
            str(row.get("stock_lot_id") or "").strip(),
            int(row.get("shares") or 0),
            int(row.get("start_at_ms") or 0),
            int(row.get("end_at_ms") or 0),
            str(row.get("allocation_status") or "").strip(),
            str(row.get("linkage_basis") or "").strip(),
        )
        for row in report.get("covered_call_allocations") or []
        if isinstance(row, dict)
        and str(row.get("stock_lot_id") or "").strip() == lot_id
    )


def _require_preserved_assigned_stock_facts(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    lot_id: str,
    stock_event_id: str,
) -> None:
    before_sales = _assigned_stock_sale_ids(before, lot_id=lot_id)
    after_sales = _assigned_stock_sale_ids(after, lot_id=lot_id)
    if not before_sales.issubset(after_sales):
        raise ValueError(
            "assigned stock sale validation failed: invalidates_subsequent_sale"
        )
    if stock_event_id not in after_sales:
        raise ValueError(
            "assigned stock sale validation failed: manual_review_required"
        )

    before_coverage = _assigned_stock_coverage_intervals(
        before,
        lot_id=lot_id,
    )
    after_coverage = _assigned_stock_coverage_intervals(
        after,
        lot_id=lot_id,
    )
    if not before_coverage <= after_coverage:
        raise ValueError(
            "assigned stock sale validation failed: "
            "invalidates_subsequent_covered_call"
        )

def record_assigned_stock_event_atomically(
    repo: Any,
    *,
    sale_event: dict[str, Any] | None = None,
    assigned_stock_after: dict[str, Any] | None = None,
    account: str | None = None,
    target_lot_id: str | None = None,
    trade_time_ms: int | None = None,
    prepare_sale: Any = None,
    identity_execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and persist one assigned-stock sale in one SQLite transaction."""

    event_seed = dict(sale_event or {})
    account_hint = str(account or event_seed.get("account") or "").strip().lower()
    stock_lot_hint = str(
        target_lot_id
        or event_seed.get("target_stock_lot_id")
        or event_seed.get("stock_lot_id")
        or ""
    ).strip()
    trade_time_hint = int(trade_time_ms or event_seed.get("trade_time_ms") or 0)
    supplied_after = (
        validate_assigned_stock_fact(assigned_stock_after)
        if assigned_stock_after is not None
        else None
    )
    if prepare_sale is None and not event_seed:
        raise ValueError("assigned stock sale event is required")
    if trade_time_hint <= 0:
        raise ValueError("assigned stock sale requires trade_time_ms > 0")

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError(
                "assigned stock event requires SQLite transaction authority"
            )
        selected_account = account_hint
        execution_id = execution_identity_from_input(identity_execution or {})
        if execution_id:
            matching_events = [
                row
                for row in sqlite_repo.list_assigned_stock_events(conn=conn)
                if execution_identity_from_input(row.get("execution_input"))
                == execution_id
            ]
            if len(matching_events) == 1:
                selected_account = str(
                    matching_events[0].get("account") or ""
                ).strip().lower()
        before_rows: dict[str, Any] | None = None
        before_report: dict[str, Any] | None = None
        if selected_account:
            before_rows = sqlite_repo.read_lifecycle_account_rows(
                account=selected_account,
                conn=conn,
            )
            before_report = project_assigned_stock_lifecycle_from_rows(
                before_rows,
                account=selected_account,
                as_of_ms=trade_time_hint,
            )
        else:
            if not stock_lot_hint:
                raise ValueError("assigned stock sale account or target lot is required")
            source_event_hint = (
                stock_lot_hint.removeprefix("assigned-stock-")
                if stock_lot_hint.startswith("assigned-stock-")
                else ""
            )
            candidate_accounts = {
                str(row[0]).strip().lower()
                for row in conn.execute(
                    """
                    SELECT account
                    FROM assigned_stock_events
                    WHERE json_extract(event_json, '$.target_stock_lot_id') = ?
                    UNION
                    SELECT account
                    FROM trade_events
                    WHERE event_id = ?
                    """,
                    (stock_lot_hint, source_event_hint),
                ).fetchall()
                if str(row[0] or "").strip()
            }
            if len(candidate_accounts) != 1:
                raise ValueError(f"assigned stock lot not found: {stock_lot_hint}")
            selected_account = next(iter(candidate_accounts))
            before_rows = sqlite_repo.read_lifecycle_account_rows(
                account=selected_account,
                conn=conn,
            )
            before_report = project_assigned_stock_lifecycle_from_rows(
                before_rows,
                account=selected_account,
                as_of_ms=trade_time_hint,
            )
        assert before_rows is not None and before_report is not None

        prepared = (
            prepare_sale(
                before_report,
                list(before_rows["account_assigned_stock_events"]),
                list(before_rows["trade_events"]),
            )
            if prepare_sale is not None
            else {"sale_event": event_seed}
        )
        if not isinstance(prepared, dict) or not isinstance(
            prepared.get("sale_event"), dict
        ):
            raise ValueError("assigned stock sale preparation is invalid")
        event = dict(prepared["sale_event"])
        event_account = str(event.get("account") or "").strip().lower()
        if event_account != selected_account:
            raise ValueError("assigned stock event account mismatch")
        event_time = int(event.get("trade_time_ms") or 0)
        if event_time != trade_time_hint:
            raise ValueError("assigned stock event trade time mismatch")
        lot_id = str(
            event.get("target_stock_lot_id") or event.get("stock_lot_id") or ""
        ).strip()
        if stock_lot_hint and lot_id != stock_lot_hint:
            raise ValueError("assigned stock event target lot mismatch")
        before_lot = next(
            (
                dict(row)
                for row in before_report.get("_all_assigned_stock_lots") or []
                if isinstance(row, dict)
                and str(row.get("stock_lot_id") or "") == lot_id
            ),
            None,
        )
        if before_lot is None:
            raise ValueError(f"assigned stock lot not found: {lot_id}")
        source_event_id = str(
            before_lot.get("source_assignment_event_id") or ""
        ).strip()
        if not source_event_id or not any(
            str(row.get("event_id") or "") == source_event_id
            for row in before_rows.get("trade_events") or []
            if isinstance(row, dict)
        ):
            raise ValueError("assigned stock sale source event is missing")

        stock_event_id = str(
            event.get("stock_event_id") or event.get("event_id") or ""
        ).strip()
        if not stock_event_id:
            raise ValueError("assigned stock sale event id is required")
        existing = next(
            (
                dict(row)
                for row in before_rows["account_assigned_stock_events"]
                if str(row.get("stock_event_id") or row.get("event_id") or "")
                == stock_event_id
            ),
            None,
        )
        stable_fields = (
            "target_stock_lot_id", "account", "broker", "symbol", "side",
            "shares", "price", "fees", "currency", "trade_time_ms",
            "source_deal_id", "futu_account_id", "source", "sale_allocations",
        )
        def stable_value(row: dict[str, Any], key: str) -> Any:
            value = row.get(key)
            if key == "sale_allocations" and isinstance(value, list):
                return [{k: v for k, v in item.items() if k != "cash_conversions"}
                        for item in value]
            return value

        if existing is not None and any(
            stable_value(existing, key) != stable_value(event, key) for key in stable_fields
        ):
            raise ValueError(
                f"assigned stock sale conflict for stock_event_id={stock_event_id}"
            )
        if (
            existing is not None and existing.get("order_id") and event.get("order_id")
            and existing["order_id"] != event["order_id"]
        ):
            raise ValueError("assigned stock sale conflict: order_id")

        storage_event = dict(existing or event)
        execution = dict(identity_execution or event.get("execution_input") or {})
        stored_execution = (
            existing.get("execution_input")
            if isinstance(existing, dict)
            and isinstance(existing.get("execution_input"), dict)
            else {}
        )
        needs_identity_enrichment = bool(
            existing is not None
            and execution.get("external_order_id")
            and execution.get("external_order_namespace")
            and not all(
                (
                    existing.get("order_id"),
                    stored_execution.get("external_order_id"),
                    stored_execution.get("external_order_namespace"),
                )
            )
        )
        identity_enriched = False
        created = existing is None
        if created and str(event.get("source") or "").strip().lower() == "broker":
            source_key = futu_compatibility_source_key(
                account=selected_account,
                futu_account_id=event.get("futu_account_id"),
                source_deal_id=event.get("source_deal_id"),
                execution_input=event.get("execution_input"),
            )
            if (not event.get("futu_account_id") or not event.get("source_deal_id")):
                raise ValueError("broker_stock_source_identity_missing")
            if (
                sqlite_repo.get_trade_lifecycle_source_consumption(source_key, conn=conn)
                or any(
                    str(row.get("source_event_id") or "").strip() == source_key
                    and str(row.get("evidence_type") or "").strip().lower()
                    == "stock_settlement_leg"
                    for row in sqlite_repo.list_trade_lifecycle_evidence(
                        account=selected_account, conn=conn,
                    )
                )
            ):
                raise ValueError("broker_stock_source_already_consumed")
        if created and event.get("price") is not None and event.get("currency"):
            storage_event = attach_assigned_stock_sale_cash_conversions(
                storage_event,
                fx_payload=load_cash_fx_payload(sqlite_repo, conn=conn),
                observed_at_ms=utc_now_ms(),
            )

        sale_allocations = assigned_stock_sale_allocations(storage_event)
        if created and "sale_allocations" in storage_event:
            prior_ids = {item.get("stock_event_id")
                         for row in before_rows["account_assigned_stock_events"]
                         for item in assigned_stock_sale_allocations(row)}
            if any(item.get("stock_event_id") in prior_ids for item in sale_allocations):
                raise ValueError("assigned stock sale allocation event id already exists")
        for allocation in sale_allocations:
            target_id = str(allocation.get("target_stock_lot_id") or "")
            allocation_lot = next((row for row in before_report.get("_all_assigned_stock_lots") or []
                                   if row.get("stock_lot_id") == target_id), None)
            if allocation_lot is None or not any(
                row.get("event_id") == allocation_lot.get("source_assignment_event_id")
                for row in before_rows.get("trade_events") or []
            ):
                raise ValueError("assigned stock sale source event is missing")
            shares = int(allocation.get("shares") or 0)
            if created and (shares <= 0 or shares > int(allocation_lot.get("shares_remaining") or 0)):
                raise ValueError("assigned stock sale has insufficient shares remaining")
            remaining_after = int(allocation_lot.get("shares_remaining") or 0) - (shares if created else 0)
            covered_shares = sum(
                int(row.get("shares") or 0)
                for row in before_report.get("covered_call_allocations") or []
                if row.get("stock_lot_id") == target_id
                and int(row.get("start_at_ms") or 0) <= trade_time_hint
                and (row.get("end_at_ms") is None or trade_time_hint < int(row["end_at_ms"]))
            )
            if covered_shares > remaining_after:
                raise ValueError("assigned stock sale validation failed: covered_call_capacity_conflict")

        after_rows = dict(before_rows)
        after_rows["account_assigned_stock_events"] = [
            *before_rows["account_assigned_stock_events"],
            *([storage_event] if created else []),
        ]
        after_report = project_assigned_stock_lifecycle_from_rows(
            after_rows,
            account=selected_account,
            as_of_ms=trade_time_hint,
        )
        allocation_ids = {str(item.get("stock_event_id") or "") for item in sale_allocations}
        projected_ids = {str(row.get("stock_event_id") or "")
                         for row in after_report.get("assigned_stock_sale_rows") or []}
        if created and not allocation_ids.issubset(projected_ids):
            review = next(
                (
                    row
                    for row in after_report.get("assigned_stock_review_rows") or []
                    if isinstance(row, dict)
                    and str(row.get("stock_event_id") or "") in allocation_ids
                ),
                {},
            )
            raise ValueError(
                "assigned stock sale validation failed: "
                + str(review.get("status") or "manual_review_required")
            )
        final_cutoff_ms = _assigned_stock_final_cutoff_ms(
            before_rows,
            trade_time_ms=trade_time_hint,
        )
        final_report = after_report
        if final_cutoff_ms > trade_time_hint and (
            created or needs_identity_enrichment
        ):
            if created:
                before_final_report = project_assigned_stock_lifecycle_from_rows(
                    before_rows,
                    account=selected_account,
                    as_of_ms=final_cutoff_ms,
                )
            final_report = project_assigned_stock_lifecycle_from_rows(
                after_rows,
                account=selected_account,
                as_of_ms=final_cutoff_ms,
            )
            if created:
                for allocation in sale_allocations:
                    _require_preserved_assigned_stock_facts(
                        before_final_report, final_report,
                        lot_id=allocation["target_stock_lot_id"],
                        stock_event_id=allocation["stock_event_id"],
                    )
        prepared["stock_lot_after"] = next(
            (
                dict(row)
                for row in after_report.get("_all_assigned_stock_lots") or []
                if isinstance(row, dict)
                and str(row.get("stock_lot_id") or "") == lot_id
            ),
            None,
        )
        prepared["review_rows"] = [
            dict(row)
            for row in after_report.get("assigned_stock_review_rows") or []
            if isinstance(row, dict)
            and str(row.get("stock_event_id") or "") == stock_event_id
        ]
        after = compact_assigned_stock_view(
            final_report,
            account=selected_account,
            current_position_lots=list(before_rows.get("account_position_lots") or []),
            as_of_ms=final_cutoff_ms,
        )
        if created and supplied_after is not None and supplied_after != after:
            raise ValueError("assigned stock compact after-view mismatch")

        fence = capture_current_decision_projection_fence(
            sqlite_repo,
            accounts=(selected_account,),
            conn=conn,
        )
        if created:
            if not sqlite_repo.upsert_assigned_stock_event(storage_event, conn=conn):
                raise ValueError(
                    f"assigned stock sale conflict for stock_event_id={stock_event_id}"
                )
        elif execution.get("external_order_id") and execution.get("external_order_namespace"):
            storage_event = _enrich_execution_order_identity(
                sqlite_repo,
                [existing],
                execution,
                conn=conn,
                assigned_stock=True,
                finalize_decision_projection=False,
            )[0]
            identity_enriched = storage_event != existing
        decision_projection = finalize_current_decision_projection(
            sqlite_repo,
            fence=fence,
            updated_at_ms=int(utc_now_ms()),
            conn=conn,
            assigned_stock_after_by_account=(
                {selected_account: after}
                if created or identity_enriched
                else None
            ),
        )
        return {
            "stock_event_id": stock_event_id,
            "created": bool(created),
            "sale_event": storage_event,
            "decision_projection": decision_projection,
            "identity_enriched": identity_enriched,
            "prepared_payload": prepared,
        }

    return with_sqlite_repo_transaction(repo, _run)

def accept_option_close_evidence_atomically(
    repo: Any,
    *,
    contract_identity: dict[str, Any],
    evidence: dict[str, Any],
    apply_changes: bool = True,
    _after_accept: Any = None,
    _on_existing: Any = None,
) -> dict[str, Any]:
    """Create/reuse one lifecycle_case.v2 and accept zero-price close evidence."""

    identity = dict(contract_identity or {})
    multiplier = require_option_multiplier(identity.get("multiplier"))
    evidence_payload = dict(evidence or {})

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError(
                "option close evidence acceptance requires SQLite transaction authority"
            )
        account = str(identity.get("account") or "").strip().lower()
        futu_account_id = str(
            identity.get("futu_account_id") or ""
        ).strip()
        source_event_id = str(
            evidence_payload.get("source_event_id") or ""
        ).strip()
        evidence_id = str(evidence_payload.get("evidence_id") or "").strip()
        contracts = _positive_lifecycle_contracts(
            evidence_payload.get("contracts")
        )
        expected_source_prefix = f"futu:{account}:{futu_account_id}:"
        if (
            not account
            or not futu_account_id
            or not evidence_id
            or not source_event_id.startswith(expected_source_prefix)
            or source_event_id == expected_source_prefix
        ):
            raise ValueError("canonical_broker_identity_missing")
        if (
            str(evidence_payload.get("evidence_type") or "").strip().lower()
            != "option_zero_price_close"
        ):
            raise ValueError("option close evidence type is invalid")
        try:
            price = Decimal(str(evidence_payload.get("price")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("option close evidence price is invalid") from exc
        if not price.is_finite() or price != 0:
            raise ValueError("option close evidence must have exact zero price")

        position_side = normalize_side(identity.get("position_side"))
        contract_key = ContractKey.from_values(
            broker=identity.get("broker"),
            account=account,
            underlying_symbol=identity.get("symbol"),
            option_type=identity.get("option_type"),
            strike=identity.get("strike"),
            expiration_ymd=identity.get("expiration_ymd"),
        )
        existing_evidence = sqlite_repo.get_trade_lifecycle_evidence(
            evidence_id,
            conn=conn,
        )
        existing_source_claim = (
            sqlite_repo.get_trade_lifecycle_source_consumption(
                source_event_id,
                conn=conn,
            )
        )
        if (
            existing_source_claim is not None
            and str(
                existing_source_claim.get("owner_evidence_id") or ""
            ).strip()
            != evidence_id
        ):
            raise ValueError("lifecycle_source_event_already_consumed")
        if existing_evidence is not None:
            existing_case_id = str(
                existing_evidence.get("case_id") or ""
            ).strip()
            lifecycle_case = sqlite_repo.get_trade_lifecycle_case(
                existing_case_id,
                conn=conn,
            )
            if lifecycle_case is None:
                raise ValueError("lifecycle evidence case is missing")
            if require_option_multiplier(lifecycle_case.get("multiplier")) != multiplier:
                raise ValueError("unsupported_contract_multiplier")
            bound_futu_account_id = str(
                lifecycle_case.get("futu_account_id") or ""
            ).strip()
            if (
                not bound_futu_account_id
                or bound_futu_account_id != futu_account_id
            ):
                raise ValueError(
                    "lifecycle_case_futu_account_mismatch"
                )
            _validate_existing_zero_price_evidence(
                existing=existing_evidence,
                incoming=evidence_payload,
                contract_key=contract_key,
                position_side=position_side,
                contracts=contracts,
            )
            expected_claim = build_source_consumption_claim(
                source_key=source_event_id,
                case_id=existing_case_id,
                owner_evidence_id=evidence_id,
                source_role="option_anchor",
                economic_payload={
                    **identity,
                    **evidence_payload,
                    "account": account,
                    "futu_account_id": futu_account_id,
                },
            )
            if existing_source_claim is None:
                raise ValueError(
                    "lifecycle_source_claim_history_unseeded"
                )
            sqlite_repo.insert_trade_lifecycle_source_consumption_once(
                expected_claim,
                conn=conn,
            )
            result = {
                "status": "existing",
                "case_id": existing_case_id,
                "case_created": False,
                "evidence_id": evidence_id,
                "evidence_created": False,
                "broker_evidence_accepted": True,
                "lifecycle_case": lifecycle_case,
                "lifecycle_evidence": existing_evidence,
                "source_claim": expected_claim,
                "source_claim_created": False,
            }
            if _on_existing is not None:
                result.update(_on_existing(sqlite_repo, conn, result))
            return result

        position_lots = list(sqlite_repo.list_position_lots(conn=conn))
        matching_lots = _matching_lifecycle_lots(
            position_lots,
            contract_key=contract_key,
            position_side=position_side,
        )
        active_lot_ids = {lot_id for lot_id, _remaining, _opened_at in matching_lots}
        for row in position_lots:
            if str(row.get("record_id") or "") in active_lot_ids:
                if require_option_multiplier((row.get("fields") or {}).get("multiplier")) != multiplier:
                    raise ValueError("unsupported_contract_multiplier")
        cases = [
            item
            for item in sqlite_repo.list_trade_lifecycle_cases(
                account=account,
                conn=conn,
            )
            if str(item.get("schema_version") or "").strip()
            == "lifecycle_case.v2"
            and str(item.get("contract_key") or "").strip()
            == position_key_for(contract_key, position_side)
        ]
        matching_cases = []
        for item in cases:
            prior_allocations = list(sqlite_repo.list_trade_lifecycle_allocations(
                case_id=str(item.get("case_id") or ""), conn=conn,
            ))
            prior_resolution = resolve_allocations(
                item.get("target_contracts_by_lot"), prior_allocations,
                void_event_ids=_effective_void_target_ids(sqlite_repo, conn=conn),
            )
            if prior_resolution.status != "ok":
                raise ValueError("existing_lifecycle_allocations_conflict")
            live_ids = {
                lot_id for lot_id, quantity in prior_resolution.remaining_contracts_by_lot.items()
                if int(quantity) > 0
            }
            if live_ids & active_lot_ids:
                if live_ids != active_lot_ids:
                    raise ValueError("lifecycle_case_active_lot_set_conflict")
                matching_cases.append(item)
        if len(matching_cases) > 1:
            raise ValueError("multiple_lifecycle_cases_for_active_lots")
        lifecycle_case = dict(matching_cases[0]) if matching_cases else None
        case_preexisting = lifecycle_case is not None
        if lifecycle_case is None:
            if not matching_lots:
                raise ValueError("lifecycle_close_target_not_found")
            target_contracts_by_lot = {
                lot_id: remaining
                for lot_id, remaining, _opened_at in matching_lots
            }
            lifecycle_case = {
                **build_lifecycle_case(
                    account=account,
                    broker=contract_key.broker,
                    contract_key=position_key_for(contract_key, position_side),
                    position_side=position_side,
                    expiration_ymd=contract_key.expiration_ymd,
                    market=str(identity.get("market") or ""),
                    target_contracts_by_lot=target_contracts_by_lot,
                    futu_account_id=futu_account_id,
                ),
                "market": str(identity.get("market") or "").strip().upper(),
                "symbol": contract_key.underlying_symbol,
                "option_type": contract_key.option_type,
                "strike": float(contract_key.strike),
                "currency": normalize_currency(identity.get("currency")),
                "multiplier": multiplier,
            }
        else:
            if require_option_multiplier(lifecycle_case.get("multiplier")) != multiplier:
                raise ValueError("unsupported_contract_multiplier")
            bound_futu_account_id = str(
                lifecycle_case.get("futu_account_id") or ""
            ).strip()
            if (
                bound_futu_account_id
                and bound_futu_account_id != futu_account_id
            ):
                raise ValueError(
                    "lifecycle_case_futu_account_mismatch"
                )
            lifecycle_case["futu_account_id"] = futu_account_id
        target_contracts_by_lot = dict(
            lifecycle_case.get("target_contracts_by_lot") or {}
        )
        void_event_ids = _effective_void_target_ids(sqlite_repo, conn=conn)
        allocations = list(
            sqlite_repo.list_trade_lifecycle_allocations(
                case_id=str(lifecycle_case.get("case_id") or ""),
                conn=conn,
            )
        )
        case_evidence = list(
            sqlite_repo.list_trade_lifecycle_evidence(
                case_id=str(lifecycle_case.get("case_id") or ""),
                conn=conn,
            )
        )
        resolution = resolve_allocations(
            target_contracts_by_lot,
            allocations,
            void_event_ids=void_event_ids,
        )
        if resolution.status != "ok":
            raise ValueError(
                "existing lifecycle allocations conflict: "
                + ",".join(resolution.reason_codes)
            )
        evidence_facts = lifecycle_evidence_facts(
            evidence=case_evidence,
            allocations=allocations,
            void_event_ids=void_event_ids,
        )
        for lot_id, expected_remaining in (
            resolution.remaining_contracts_by_lot.items()
        ):
            fields = sqlite_repo.get_position_lot_fields(lot_id, conn=conn)
            if int(fields.get("contracts_open") or 0) != expected_remaining:
                raise ValueError("target_lot_quantity_drift")
        available_by_lot = {
            lot_id: max(
                int(remaining)
                - int(
                    evidence_facts.reservation_contracts_by_lot.get(
                        lot_id,
                        0,
                    )
                ),
                0,
            )
            for lot_id, remaining in resolution.remaining_contracts_by_lot.items()
        }
        evidence_target_manifest = _allocate_lifecycle_reservation(
            contracts=contracts,
            available_by_lot=available_by_lot,
            matching_lots=matching_lots,
        )
        accepted_evidence = {
            **evidence_payload,
            "case_id": str(lifecycle_case.get("case_id") or ""),
            "account": account,
            "symbol": contract_key.underlying_symbol,
            "option_type": contract_key.option_type,
            "position_side": position_side,
            "strike": float(contract_key.strike),
            "expiration_ymd": contract_key.expiration_ymd,
            "contracts": contracts,
            "price": "0",
            "target_contracts_by_lot": evidence_target_manifest,
            "target_lot_id": (
                next(iter(evidence_target_manifest))
                if len(evidence_target_manifest) == 1
                else None
            ),
        }
        case_created = False
        evidence_created = False
        source_claim = build_source_consumption_claim(
            source_key=source_event_id,
            case_id=str(lifecycle_case.get("case_id") or ""),
            owner_evidence_id=evidence_id,
            source_role="option_anchor",
            economic_payload={
                **identity,
                **accepted_evidence,
                "account": account,
                "futu_account_id": futu_account_id,
            },
        )
        source_claim_created = False
        decision_projection: dict[str, Any] | None = None
        if apply_changes:
            decision_fence, prior_decision_fact = (
                _begin_lifecycle_decision_projection(
                    sqlite_repo,
                    conn=conn,
                    lifecycle_case=lifecycle_case,
                    allow_missing_fact=not case_preexisting,
                    global_event_owner=_after_accept is not None,
                )
            )
            if _after_accept is None:
                begin = decision_fence.accounts[0]
            decision_resolution: dict[str, Any] | None = None
            decision_deferred = False
            if _after_accept is None and begin.projection_present and begin.clean_at_start:
                prior_resolution = (
                    dict(prior_decision_fact["resolution"])
                    if prior_decision_fact is not None
                    else {
                        "status": "missing",
                        "anchor_facts": [],
                        "requested_reservations_by_lot": {},
                        "effective_reservations_by_lot": {},
                        "contested_reason_codes": [],
                    }
                )
                if str(prior_resolution.get("status") or "") not in {
                    "missing",
                    "direct",
                }:
                    decision_deferred = True
                else:
                    decision_resolution = (
                        advance_direct_lifecycle_anchor_resolution(
                            lifecycle_case=lifecycle_case,
                            prior_resolution=prior_resolution,
                            evidence=accepted_evidence,
                            source_claim=source_claim,
                        )
                    )
            if case_preexisting:
                sqlite_repo.bind_trade_lifecycle_case_futu_account_once(
                    case_id=str(
                        lifecycle_case.get("case_id") or ""
                    ),
                    futu_account_id=futu_account_id,
                    conn=conn,
                )
                lifecycle_case = (
                    sqlite_repo.get_trade_lifecycle_case(
                        str(lifecycle_case.get("case_id") or ""),
                        conn=conn,
                    )
                    or lifecycle_case
                )
            case_created = sqlite_repo.insert_trade_lifecycle_case_once(
                lifecycle_case,
                conn=conn,
            )
            if not case_preexisting:
                sqlite_repo.bind_trade_lifecycle_case_futu_account_once(
                    case_id=str(
                        lifecycle_case.get("case_id") or ""
                    ),
                    futu_account_id=futu_account_id,
                    conn=conn,
                )
            evidence_created = sqlite_repo.insert_trade_lifecycle_evidence_once(
                accepted_evidence,
                conn=conn,
            )
            source_claim_created = (
                sqlite_repo.insert_trade_lifecycle_source_consumption_once(
                    source_claim,
                    conn=conn,
                )
            )
            if _after_accept is None:
                decision_projection = (
                    _defer_lifecycle_decision_projection(decision_fence)
                    if decision_deferred
                    else _finish_lifecycle_decision_projection(
                        sqlite_repo,
                        conn=conn,
                        fence=decision_fence,
                        prior_fact=prior_decision_fact,
                        case_id=str(lifecycle_case.get("case_id") or ""),
                        resolution=decision_resolution,
                    )
                )
            else:
                applied = _after_accept(
                    sqlite_repo, conn, lifecycle_case, accepted_evidence,
                    case_created, decision_fence, prior_decision_fact,
                )
                decision_projection = applied.get("decision_projection")
            sqlite_repo.assert_foreign_keys_clean(conn=conn)
        result = {
            "status": "accepted" if apply_changes else "dry_run",
            "case_id": str(lifecycle_case.get("case_id") or ""),
            "case_created": case_created,
            "evidence_id": evidence_id,
            "evidence_created": evidence_created,
            "broker_evidence_accepted": bool(apply_changes),
            "lifecycle_case": lifecycle_case,
            "lifecycle_evidence": accepted_evidence,
            "source_claim": source_claim,
            "source_claim_created": source_claim_created,
            "decision_projection": decision_projection,
        }
        if apply_changes and _after_accept is not None:
            result.update(applied)
        return result

    return with_sqlite_repo_transaction(
        repo, _run, require_projection_publication=_after_accept is not None,
    )


def record_zero_price_option_close_atomically(
    repo: Any,
    *,
    contract_identity: dict[str, Any],
    evidence: dict[str, Any],
    base_event: Any,
) -> dict[str, Any]:
    """Adopt a broker close anchor and its economic close in one transaction."""
    from .writer_lifecycle_allocation import apply_lifecycle_allocation_atomically

    if require_option_multiplier(base_event.multiplier) != require_option_multiplier(contract_identity.get("multiplier")):
        raise ValueError("unsupported_contract_multiplier")

    def _plan(case: dict[str, Any], anchor: dict[str, Any]) -> tuple[list[dict[str, Any]], list[Any]]:
        case_id = str(case["case_id"])
        evidence_id = str(anchor["evidence_id"])
        rows: list[dict[str, Any]] = []
        events: list[Any] = []
        targets = sorted(dict(anchor["target_contracts_by_lot"]).items())
        source_payload = dict(base_event.raw_payload or {})
        source_payload.setdefault("quantity", base_event.contracts)
        source_deal_id = str(source_payload.get("source_deal_id") or "").strip()
        for split_index, (lot_id, quantity) in enumerate(targets, start=1):
            allocation_id = allocation_id_for(
                case_id=case_id, evidence_id=evidence_id, target_lot_id=lot_id,
            )
            event_id = terminal_event_id_for(
                case_id=case_id, evidence_id=evidence_id, target_lot_id=lot_id,
                terminal_type="close", contracts_allocated=int(quantity),
            )
            rows.append({
                "allocation_id": allocation_id,
                "case_id": case_id,
                "evidence_id": evidence_id,
                "target_lot_id": lot_id,
                "terminal_type": "close",
                "contracts_allocated": int(quantity),
                "canonical_terminal_event_id": event_id,
            })
            events.append(replace(
                base_event,
                event_id=event_id,
                event_type="close",
                contracts=int(quantity),
                target_lot_id=lot_id,
                raw_payload={
                    **source_payload,
                    "broker_deal_completion": broker_deal_completion_payload(
                        source_deal_id=source_deal_id,
                        expected_contracts=base_event.contracts,
                        split_count=len(targets),
                        split_index=split_index,
                        allocated_contracts=int(quantity),
                    ),
                    "schema_version": "lifecycle_terminal_event.v2",
                    "record_id": lot_id,
                    "target_lot_id": lot_id,
                    "close_type": "cause_pending",
                    "close_reason": "cause_pending",
                    "case_id": case_id,
                    "evidence_id": evidence_id,
                    "allocation_id": allocation_id,
                    "contracts": base_event.contracts,
                    "source_event_id": anchor["source_event_id"],
                },
            ))
        return rows, events

    def _after_accept(sqlite_repo: Any, conn: Any, case: dict[str, Any],
                      anchor: dict[str, Any], case_created: bool,
                      decision_fence: Any,
                      prior_decision_fact: dict[str, Any] | None) -> dict[str, Any]:
        allocations, events = _plan(case, anchor)
        prior = list(sqlite_repo.list_trade_lifecycle_allocations(
            case_id=case["case_id"], conn=conn,
        ))
        resolution = resolve_allocations(
            case["target_contracts_by_lot"], [*prior, *allocations],
            void_event_ids=_effective_void_target_ids(sqlite_repo, conn=conn),
        )
        if resolution.status != "ok":
            raise ValueError("lifecycle_close_allocation_conflict")
        result = apply_lifecycle_allocation_atomically(
            sqlite_repo,
            case_id=case["case_id"],
            evidence={**anchor, "terminal_type": "close"},
            terminal_events=events,
            allocations=allocations,
            derived_status=("ledger_written" if resolution.remaining_contracts == 0
                            else "partially_resolved"),
            derived_summary={},
            notification_status="suppressed",
            _conn=conn,
            _fresh_anchor_evidence=True,
            _new_case=case_created,
            _decision_fence=decision_fence,
            _prior_decision_fact=prior_decision_fact,
        )
        return {"economic_close": result}

    def _on_existing(sqlite_repo: Any, conn: Any,
                     accepted: dict[str, Any]) -> dict[str, Any]:
        case = dict(accepted["lifecycle_case"])
        anchor = dict(accepted["lifecycle_evidence"])
        allocations, events = _plan(case, anchor)
        stored = list(sqlite_repo.list_trade_lifecycle_allocations(
            case_id=case["case_id"], conn=conn,
        ))
        by_id = {str(row.get("allocation_id") or ""): row for row in stored}
        event_by_id = {
            str(row.get("event_id") or ""): row
            for row in sqlite_repo.get_trade_events_by_ids(
                [event.event_id for event in events], conn=conn,
            )
        }
        if any(
            row["allocation_id"] not in by_id
            or row["canonical_terminal_event_id"] not in event_by_id
            or int(by_id[row["allocation_id"]].get("contracts_allocated") or 0)
               != row["contracts_allocated"]
            or str(by_id[row["allocation_id"]].get("canonical_terminal_event_id") or "")
               != row["canonical_terminal_event_id"]
            for row in allocations
        ):
            raise ValueError("legacy_pending_requires_review")
        resolution = resolve_allocations(
            case["target_contracts_by_lot"], stored,
            void_event_ids=_effective_void_target_ids(sqlite_repo, conn=conn),
        )
        if resolution.status != "ok" or any(
            int(sqlite_repo.get_position_lot_fields(lot_id, conn=conn).get("contracts_open") or 0)
            != expected
            for lot_id, expected in resolution.remaining_contracts_by_lot.items()
        ):
            raise ValueError("lifecycle_close_replay_projection_conflict")
        return {"economic_close": {"terminal_event_ids": [
            event.event_id for event in events
        ]}}

    return accept_option_close_evidence_atomically(
        repo,
        contract_identity=contract_identity,
        evidence=evidence,
        _after_accept=_after_accept,
        _on_existing=_on_existing,
    )

def discover_expired_lifecycle_cases_atomically(
    repo: Any,
    *,
    account: str | None = None,
    observed_at_ms: int | None = None,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Freeze expired open option lots into lifecycle_case.v2 rows."""

    account_value = str(account or "").strip().lower()
    current_ms = int(
        observed_at_ms
        if observed_at_ms is not None
        else datetime.now(timezone.utc).timestamp() * 1000
    )

    def _scan_expired_lifecycle_groups(
        sqlite_repo: Any,
        conn: Any,
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Pure read-only scan of expired open option lots eligible for lifecycle_case.v2 creation."""
        sqlite_repo.assert_foreign_keys_clean(conn=conn)
        position_lots = list(sqlite_repo.list_position_lots(conn=conn))
        existing_cases = list(
            sqlite_repo.list_trade_lifecycle_cases(
                account=account_value or None,
                conn=conn,
            )
        )
        target_owner: dict[str, str] = {}
        for lifecycle_case in existing_cases:
            if str(lifecycle_case.get("schema_version") or "").strip() != "lifecycle_case.v2":
                continue
            if str(lifecycle_case.get("status") or "").strip().lower() == "superseded":
                continue
            case_id = str(lifecycle_case.get("case_id") or "").strip()
            target_manifest = dict(lifecycle_case.get("target_contracts_by_lot") or {})
            for lot_id in sorted(str(item or "").strip() for item in target_manifest):
                if not lot_id:
                    raise ValueError("lifecycle case target lot id is invalid")
                previous = target_owner.get(lot_id)
                if previous is not None and previous != case_id:
                    raise ValueError(f"lifecycle_case_target_overlap:{lot_id}")
                target_owner[lot_id] = case_id

        eligible_groups: dict[str, dict[str, Any]] = {}
        skipped_targeted_lot_ids: list[str] = []
        for row in position_lots:
            lot_id = str(row.get("record_id") or "").strip()
            fields = dict(row.get("fields") or {})
            # The converged payload carries the option contract under
            # ``contract_key``; the flat ``account``/``broker``/``symbol``/
            # ``option_type``/``strike``/``expiration_ymd``/``side`` siblings are
            # retired, so every identity read below goes through the nested key
            # (with the flat spelling kept readable for a pre-switch row).
            lot_contract_key = contract_key_from_lot_fields(fields)
            lot_account = str(
                lot_contract_value(fields, lot_contract_key, "account", "account") or ""
            ).strip().lower()
            if account_value and lot_account != account_value:
                continue
            contracts_open = effective_contracts_open(fields)
            if not lot_id or contracts_open <= 0:
                continue
            expiration_ymd = lot_contract_value(fields, lot_contract_key, "expiration_ymd")
            if expiration_ymd in (None, ""):
                expiration_ymd = effective_expiration_ymd(fields)
            strike = lot_contract_value(fields, lot_contract_key, "strike")
            if strike in (None, ""):
                strike = effective_strike(fields)
            try:
                contract_key = ContractKey.from_values(
                    broker=lot_contract_value(fields, lot_contract_key, "broker", "broker"),
                    account=lot_account,
                    underlying_symbol=lot_contract_value(
                        fields, lot_contract_key, "underlying_symbol", "symbol"
                    ),
                    option_type=lot_contract_value(
                        fields, lot_contract_key, "option_type", "option_type"
                    ),
                    strike=strike,
                    expiration_ymd=expiration_ymd,
                )
                position_side = normalize_side(
                    lot_contract_value(
                        fields, lot_contract_key, "position_side", "position_side", "side"
                    )
                )
            except (TypeError, ValueError):
                continue
            market = str(symbol_market(contract_key.underlying_symbol) or "").strip().upper()
            observation_start = expiration_observation_start_ms(
                contract_key.expiration_ymd,
                market,
            )
            if observation_start is None:
                try:
                    expired_for_review = date.fromisoformat(
                        contract_key.expiration_ymd
                    ) < datetime.fromtimestamp(current_ms / 1000, tz=timezone.utc).date()
                except ValueError:
                    expired_for_review = False
                if not expired_for_review:
                    continue
            elif current_ms < observation_start:
                continue
            if lot_id in target_owner:
                skipped_targeted_lot_ids.append(lot_id)
                continue
            multiplier = require_option_multiplier(fields.get("multiplier"))
            group = eligible_groups.setdefault(
                position_key_for(contract_key, position_side),
                {
                    "contract_key": contract_key,
                    "position_side": position_side,
                    "market": market,
                    "currency": normalize_currency(fields.get("currency")),
                    "multiplier": multiplier,
                    "target_contracts_by_lot": {},
                },
            )
            if group["multiplier"] != multiplier:
                raise ValueError("unsupported_contract_multiplier")
            group["target_contracts_by_lot"][lot_id] = contracts_open

        return eligible_groups, skipped_targeted_lot_ids

    from pathlib import Path
    from .repository_core import RepositoryCoreMixin, with_sqlite_repo_writer_lock

    # Zero-write fast path under the ledger writer lock: when previewing (apply_changes=False)
    # or when there are zero newly eligible expired lots, return directly from a read-only
    # zero-mutation SQLite snapshot without opening BEGIN IMMEDIATE or creating WAL sidecars.
    if (
        isinstance(repo, RepositoryCoreMixin)
        and getattr(repo, "db_path", None) is not None
        and Path(repo.db_path).is_file()
    ):
        with with_sqlite_repo_writer_lock(repo), repo._readonly_conn() as ro_conn:
            ro_eligible, ro_skipped = _scan_expired_lifecycle_groups(repo, ro_conn)
            if not apply_changes or not ro_eligible:
                ro_discovered: list[str] = []
                ro_would_create: list[str] = []
                for position_key, group in sorted(ro_eligible.items()):
                    contract_key = group["contract_key"]
                    position_side = group["position_side"]
                    lifecycle_case = build_lifecycle_case(
                        account=contract_key.account,
                        broker=contract_key.broker,
                        contract_key=position_key,
                        position_side=position_side,
                        expiration_ymd=contract_key.expiration_ymd,
                        market=group["market"],
                        target_contracts_by_lot=group["target_contracts_by_lot"],
                    )
                    case_id = str(lifecycle_case["case_id"])
                    ro_discovered.append(case_id)
                    if not apply_changes:
                        ro_would_create.append(case_id)
                return {
                    "schema_version": "lifecycle_discovery_result.v2",
                    "observed_at_ms": current_ms,
                    "account": account_value or None,
                    "apply_changes": bool(apply_changes),
                    "created_case_ids": [],
                    "would_create_case_ids": sorted(ro_would_create),
                    "discovered_case_ids": sorted(ro_discovered),
                    "refreshed_case_ids": [],
                    "would_refresh_case_ids": [],
                    "skipped_targeted_lot_ids": sorted(set(ro_skipped)),
                    "decision_projection": None,
                }

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError("lifecycle discovery requires SQLite transaction authority")
        eligible_groups, skipped_targeted_lot_ids = _scan_expired_lifecycle_groups(
            sqlite_repo,
            conn,
        )

        decision_accounts = sorted(
            {
                str(group["contract_key"].account).strip().lower()
                for group in eligible_groups.values()
            }
        )
        decision_fence = (
            capture_current_decision_projection_fence(
                sqlite_repo,
                accounts=decision_accounts,
                conn=conn,
            )
            if apply_changes and decision_accounts
            else None
        )
        clean_decision_accounts = {
            item.account
            for item in (decision_fence.accounts if decision_fence else ())
            if item.projection_present and item.clean_at_start
        }
        decision_mutations: dict[
            str,
            list[tuple[dict[str, Any] | None, dict[str, Any] | None]],
        ] = {}
        created_case_ids: list[str] = []
        would_create_case_ids: list[str] = []
        discovered_case_ids: list[str] = []
        for position_key, group in sorted(eligible_groups.items()):
            contract_key = group["contract_key"]
            position_side = group["position_side"]
            lifecycle_case = {
                **build_lifecycle_case(
                    account=contract_key.account,
                    broker=contract_key.broker,
                    contract_key=position_key,
                    position_side=position_side,
                    expiration_ymd=contract_key.expiration_ymd,
                    market=group["market"],
                    target_contracts_by_lot=group["target_contracts_by_lot"],
                ),
                "market": group["market"],
                "symbol": contract_key.underlying_symbol,
                "option_type": contract_key.option_type,
                "strike": float(contract_key.strike),
                "currency": group["currency"],
                "multiplier": group["multiplier"],
            }
            case_id = str(lifecycle_case["case_id"])
            discovered_case_ids.append(case_id)
            if apply_changes:
                created = sqlite_repo.insert_trade_lifecycle_case_once(
                    lifecycle_case,
                    conn=conn,
                )
                if created:
                    created_case_ids.append(case_id)
                    if contract_key.account in clean_decision_accounts:
                        final_case = sqlite_repo.get_trade_lifecycle_case(
                            case_id,
                            conn=conn,
                        )
                        fact_state = (
                            sqlite_repo.get_current_decision_lifecycle_fact_state(
                                case_id,
                                conn=conn,
                            )
                        )
                        if final_case is None or fact_state is None:
                            raise ValueError(
                                "new lifecycle decision fact source disappeared"
                            )
                        final_fact = build_initial_lifecycle_case_decision_fact(
                            lifecycle_case=final_case,
                            fact_state=fact_state,
                        )
                        write_lifecycle_case_decision_fact(
                            sqlite_repo,
                            fact=final_fact,
                            conn=conn,
                        )
                        decision_mutations.setdefault(
                            contract_key.account,
                            [],
                        ).append((None, final_fact))
            else:
                would_create_case_ids.append(case_id)

        refreshed_case_ids: list[str] = []
        would_refresh_case_ids: list[str] = []
        decision_projection = (
            finalize_current_decision_projection(
                sqlite_repo,
                fence=decision_fence,
                updated_at_ms=current_ms,
                conn=conn,
                case_mutations_by_account=decision_mutations,
            )
            if decision_fence is not None
            else None
        )
        sqlite_repo.assert_foreign_keys_clean(conn=conn)
        return {
            "schema_version": "lifecycle_discovery_result.v2",
            "observed_at_ms": current_ms,
            "account": account_value or None,
            "apply_changes": bool(apply_changes),
            "created_case_ids": sorted(created_case_ids),
            "would_create_case_ids": sorted(would_create_case_ids),
            "discovered_case_ids": sorted(discovered_case_ids),
            "refreshed_case_ids": sorted(refreshed_case_ids),
            "would_refresh_case_ids": sorted(would_refresh_case_ids),
            "skipped_targeted_lot_ids": sorted(set(skipped_targeted_lot_ids)),
            "decision_projection": decision_projection,
        }

    return with_sqlite_repo_transaction(repo, _run)

def bind_lifecycle_timing_policy_atomically(
    repo: Any,
    *,
    case_id: str,
    policy: dict[str, Any],
    apply_changes: bool,
) -> dict[str, Any]:
    """Bind one immutable timing policy and its compact case fact."""

    case_id_value = str(case_id or "").strip()
    policy_value = dict(policy or {})

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError("lifecycle timing bind requires SQLite authority")
        lifecycle_case = sqlite_repo.get_trade_lifecycle_case(
            case_id_value,
            conn=conn,
        )
        if lifecycle_case is None:
            raise ValueError(f"lifecycle case not found: {case_id_value}")
        if (
            str(policy_value.get("case_id") or "").strip() != case_id_value
            or str(policy_value.get("market") or "").strip().upper()
            != str(lifecycle_case.get("market") or "").strip().upper()
        ):
            raise ValueError("lifecycle timing policy binding mismatch")
        existing = sqlite_repo.get_trade_lifecycle_timing_policy(
            case_id_value,
            conn=conn,
        )
        if existing is not None and dict(existing) != policy_value:
            raise ValueError(
                f"lifecycle timing policy immutable conflict for case_id={case_id_value}"
            )
        if existing is not None or not apply_changes:
            return {
                "schema_version": "lifecycle_timing_binding_result.v1",
                "case_id": case_id_value,
                "apply_changes": bool(apply_changes),
                "created": False,
                "existing": existing is not None,
                "policy": policy_value,
                "decision_projection": None,
            }
        decision_fence, prior_decision_fact = (
            _begin_lifecycle_decision_projection(
                sqlite_repo,
                conn=conn,
                lifecycle_case=lifecycle_case,
            )
        )
        created = bool(
            sqlite_repo.insert_trade_lifecycle_timing_policy_once(
                policy_value,
                conn=conn,
            )
        )
        if not created:
            raise ValueError("lifecycle timing policy insert was not applied")
        decision_projection = _finish_lifecycle_decision_projection(
            sqlite_repo,
            conn=conn,
            fence=decision_fence,
            prior_fact=prior_decision_fact,
            case_id=case_id_value,
            timing={
                "observation_start_ms": expiration_observation_start_ms(
                    str(lifecycle_case.get("expiration_ymd") or ""),
                    str(lifecycle_case.get("market") or ""),
                ),
                "pending_until_ms": int(
                    policy_value.get("settlement_deadline_ms") or 0
                ),
                "timing_policy_hash": canonical_payload_hash(policy_value),
            },
        )
        sqlite_repo.assert_foreign_keys_clean(conn=conn)
        return {
            "schema_version": "lifecycle_timing_binding_result.v1",
            "case_id": case_id_value,
            "apply_changes": True,
            "created": True,
            "existing": False,
            "policy": policy_value,
            "decision_projection": decision_projection,
        }

    return with_sqlite_repo_transaction(repo, _run)

def record_lifecycle_evidence_issue_atomically(
    repo: Any,
    *,
    case_id: str,
    evidence: dict[str, Any],
    status: str,
    reason_codes: Sequence[str],
    expected_lifecycle_generation_token: str | None = None,
    attempt_evidence: dict[str, Any] | None = None,
    attempt_audit: LifecycleAttemptAuditEnvelope | None = None,
) -> dict[str, Any]:
    """Persist a uniquely matched evidence issue without creating terminal facts."""

    case_id_value = str(case_id or "").strip()
    evidence_payload = dict(evidence or {})
    attempt_evidence_payload = dict(attempt_evidence or {})
    status_value = str(status or "").strip().lower()
    reasons = sorted(
        {
            str(item or "").strip()
            for item in reason_codes
            if str(item or "").strip()
        }
    )
    if status_value not in {"needs_review", "conflict"}:
        raise ValueError("lifecycle evidence issue status must be needs_review or conflict")
    if not reasons:
        raise ValueError("lifecycle evidence issue reason_codes are required")

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError("lifecycle evidence issue requires SQLite transaction authority")
        replay = _match_lifecycle_attempt_replay(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            attempt_audit=attempt_audit,
        )
        if replay is not None:
            return replay
        if attempt_evidence_payload and attempt_audit is None:
            raise ValueError(
                "lifecycle attempt evidence requires an attempt audit"
            )
        _require_settlement_foreign_keys_clean(sqlite_repo, conn=conn)
        lifecycle_case = sqlite_repo.get_trade_lifecycle_case(case_id_value, conn=conn)
        if lifecycle_case is None:
            raise ValueError(f"lifecycle case not found: {case_id_value}")
        _require_lifecycle_generation(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            expected_generation_token=(
                expected_lifecycle_generation_token
            ),
        )
        decision_fence, prior_decision_fact = (
            _begin_lifecycle_decision_projection(
                sqlite_repo,
                conn=conn,
                lifecycle_case=lifecycle_case,
            )
        )
        admission = _prepare_settlement_admission(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            evidence=(
                attempt_evidence_payload or evidence_payload
            ),
            expected_generation_token=(
                expected_lifecycle_generation_token
            ),
        )
        if attempt_audit is not None and admission is None:
            raise ValueError(
                "lifecycle evidence issue attempt audit requires observation admission"
            )
        if (
            not attempt_evidence_payload
            and admission is not None
            and bool(admission.get("duplicate"))
        ):
            duplicate_state = _require_duplicate_settlement_issue_state(
                sqlite_repo,
                conn=conn,
                lifecycle_case=lifecycle_case,
                admission=admission,
                requested_status=status_value,
                requested_reasons=reasons,
            )
            prior_summary = duplicate_state["summary"]
            audit_result = _append_lifecycle_observation_attempt(
                sqlite_repo,
                conn=conn,
                attempt_audit=attempt_audit,
                admission=admission,
            )
            decision_projection = _finish_lifecycle_decision_projection(
                sqlite_repo,
                conn=conn,
                fence=decision_fence,
                prior_fact=prior_decision_fact,
                case_id=case_id_value,
                publish_case=bool(admission.get("head_repaired")),
            )
            return {
                "case_id": case_id_value,
                "evidence_id": admission["evidence_id"],
                "evidence_created": False,
                "evidence_bound": False,
                "status": str(
                    lifecycle_case.get("status") or status_value
                ),
                "reason_codes": list(
                    prior_summary.get("lifecycle_reason_codes") or []
                ),
                "status_changed": False,
                "source_claim_created": False,
                "resolution_revision": int(
                    prior_summary.get("resolution_revision") or 0
                ),
                "state_fingerprint": str(
                    prior_summary.get("state_fingerprint") or ""
                ),
                "business_state_changed": False,
                "notification_outbox_id": None,
                "notification_outbox_created": False,
                "notification_audit_codes": list(
                    prior_summary.get("notification_audit_codes") or []
                ),
                "terminal_event_ids": [],
                "allocation_ids": [],
                "admission_status": "duplicate_semantic",
                "semantic_fingerprint": admission[
                    "semantic_fingerprint"
                ],
                "decision_projection": decision_projection,
                **audit_result,
            }
        if attempt_evidence_payload:
            _persist_settlement_admission_evidence(
                sqlite_repo,
                conn=conn,
                case_id=case_id_value,
                evidence=attempt_evidence_payload,
                admission=admission,
            )
        evidence_id = str(evidence_payload.get("evidence_id") or "").strip()
        if not evidence_id:
            raise ValueError("lifecycle evidence_id is required")
        if evidence_payload.get("case_id") not in (None, "", case_id_value):
            raise ValueError("lifecycle evidence is bound to another case")
        existing = sqlite_repo.get_trade_lifecycle_evidence(evidence_id, conn=conn)
        if existing is None:
            evidence_created = sqlite_repo.insert_trade_lifecycle_evidence_once(
                evidence_payload,
                conn=conn,
            )
        else:
            _validate_existing_lifecycle_evidence(
                existing=existing,
                incoming=evidence_payload,
                case_id=case_id_value,
            )
            evidence_created = False
        allocations = list(
            sqlite_repo.list_trade_lifecycle_allocations(
                case_id=case_id_value,
                conn=conn,
            )
        )
        if any(
            str(item.get("evidence_id") or "").strip() == evidence_id
            for item in allocations
        ):
            raise ValueError("allocated lifecycle evidence cannot be reclassified as an issue")
        evidence_bound = sqlite_repo.bind_trade_lifecycle_evidence_case_once(
            evidence_id=evidence_id,
            case_id=case_id_value,
            conn=conn,
        )
        requires_broker_claims = (
            str(
                evidence_payload.get("source_type") or ""
            ).strip().lower()
            == "broker_settlement_pair"
            or bool(evidence_payload.get("source_evidence_ids"))
        )
        source_claim_created = False
        if requires_broker_claims:
            existing_claims = list(
                sqlite_repo.list_trade_lifecycle_source_consumptions(
                    case_id=case_id_value,
                    conn=conn,
                )
            )
            if not any(
                str(item.get("source_role") or "").strip().lower()
                == "option_anchor"
                for item in existing_claims
            ):
                raise ValueError(
                    "lifecycle_option_anchor_claim_missing"
                )
            stock = (
                dict(evidence_payload.get("stock_settlement") or {})
                if isinstance(
                    evidence_payload.get("stock_settlement"),
                    dict,
                )
                else {}
            )
            if str(stock.get("source_event_id") or "").strip():
                claim = build_source_consumption_claim(
                    source_key=str(stock["source_event_id"]),
                    case_id=case_id_value,
                    owner_evidence_id=evidence_id,
                    source_role="stock_settlement",
                    economic_payload={
                        "account": lifecycle_case.get("account"),
                        "futu_account_id": stock.get(
                            "futu_account_id"
                        ),
                        "symbol": stock.get("symbol")
                        or lifecycle_case.get("symbol"),
                        "side": stock.get("side"),
                        "shares": stock.get("shares"),
                        "price": stock.get("price"),
                        "execution_time_ms": stock.get(
                            "event_time_ms"
                        ),
                        "order_id": stock.get("order_id"),
                        "clearing_date": stock.get("clearing_date"),
                    },
                )
                source_claim_created = (
                    sqlite_repo.insert_trade_lifecycle_source_consumption_once(
                        claim,
                        conn=conn,
                    )
                )
        resolution = resolve_allocations(
            lifecycle_case.get("target_contracts_by_lot"),
            allocations,
            void_event_ids=_effective_void_target_ids(sqlite_repo, conn=conn),
        )
        prior_summary = dict(lifecycle_case.get("derived_summary") or {})
        prior_conflicts = list(prior_summary.get("conflict_evidence_ids") or [])
        effective_reasons = (
            sorted(set(prior_summary.get("lifecycle_reason_codes") or []) | set(reasons))
            if status_value == "conflict" else reasons
        )
        void_event_ids = _effective_void_target_ids(
            sqlite_repo,
            conn=conn,
        )
        new_summary = {
            **prior_summary,
            "target_contracts_by_lot": resolution.target_contracts_by_lot,
            "resolved_contracts_by_lot": resolution.resolved_contracts_by_lot,
            "remaining_contracts_by_lot": (
                resolution.remaining_contracts_by_lot
            ),
            "resolved_contracts_by_terminal_type": (
                resolution.resolved_contracts_by_terminal_type
            ),
            **({"reason_state": "conflict"} if status_value == "conflict" else {}),
            "lifecycle_reason_codes": effective_reasons,
            "conflict_evidence_ids": sorted(
                set(prior_conflicts + [evidence_id])
            ),
        }
        projected_remaining = {
            lot_id: int(
                sqlite_repo.get_position_lot_fields(
                    lot_id,
                    conn=conn,
                ).get("contracts_open")
                or 0
            )
            for lot_id in sorted(
                dict(
                    lifecycle_case.get("target_contracts_by_lot") or {}
                )
            )
        }
        state_fingerprint = canonical_state_fingerprint(
            _lifecycle_state_payload(
                lifecycle_case=lifecycle_case,
                evidence_rows=(
                    sqlite_repo.list_trade_lifecycle_evidence(
                        case_id=case_id_value,
                        conn=conn,
                    )
                ),
                source_claims=(
                    sqlite_repo.list_trade_lifecycle_source_consumptions(
                        case_id=case_id_value,
                        conn=conn,
                    )
                ),
                allocations=allocations,
                void_event_ids=void_event_ids,
                projected_remaining_by_lot=projected_remaining,
                status=status_value,
                summary=new_summary,
            )
        )
        prior_fingerprint = str(
            prior_summary.get("state_fingerprint") or ""
        ).strip()
        business_state_changed = (
            state_fingerprint != prior_fingerprint
        )
        resolution_revision = int(
            prior_summary.get("resolution_revision") or 0
        ) + int(business_state_changed)
        if resolution_revision <= 0:
            raise ValueError("lifecycle resolution revision is invalid")
        transition_type, transition_key = (
            _lifecycle_notification_transition(
                case_id=case_id_value,
                status=status_value,
            )
        )
        notification_intent = build_notification_intent(
            case_id=case_id_value,
            transition_type=transition_type,
            resolution_revision=resolution_revision,
            delivery_revision=0,
            transition_key=transition_key,
            state_fingerprint=state_fingerprint,
            payload={
                "schema_version": "trade_lifecycle_notification.v1",
                "case_id": case_id_value,
                "transition_type": transition_type,
                "resolution_revision": resolution_revision,
                "state_fingerprint": state_fingerprint,
                "account": lifecycle_case.get("account"),
                "market": lifecycle_case.get("market"),
                "symbol": lifecycle_case.get("symbol"),
                "option_type": lifecycle_case.get("option_type"),
                "position_side": lifecycle_case.get("position_side"),
                "strike": lifecycle_case.get("strike"),
                "expiration_ymd": lifecycle_case.get(
                    "expiration_ymd"
                ),
                "reason_codes": effective_reasons,
                "evidence_id": evidence_id,
            },
        )
        notification_audit_codes = list(
            prior_summary.get("notification_audit_codes") or []
        )
        existing_transition = (
            sqlite_repo.get_trade_lifecycle_notification_by_transition(
                transition_key=transition_key,
                delivery_revision=0,
                conn=conn,
            )
        )
        outbox_created = False
        if business_state_changed:
            if (
                existing_transition is not None
                and (
                    str(
                        existing_transition.get("state_fingerprint")
                        or ""
                    )
                    != state_fingerprint
                    or str(existing_transition.get("payload_hash") or "")
                    != str(notification_intent.get("payload_hash") or "")
                )
            ):
                notification_audit_codes = sorted(
                    set(
                        notification_audit_codes
                        + ["notification_transition_conflict"]
                    )
                )
            else:
                outbox_created = (
                    sqlite_repo.insert_trade_lifecycle_notification_once(
                        notification_intent,
                        conn=conn,
                    )
                )
        new_summary.update(
            {
                "resolution_revision": resolution_revision,
                "state_fingerprint": state_fingerprint,
                "notification_audit_codes": (
                    notification_audit_codes
                ),
            }
        )
        status_changed = sqlite_repo.update_trade_lifecycle_case_derived_status(
            case_id=case_id_value,
            status=status_value,
            derived_summary=new_summary,
            expected_state_fingerprint=prior_fingerprint,
            conn=conn,
        )
        _advance_settlement_admission_head(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            admission=admission,
        )
        audit_result = _append_lifecycle_observation_attempt(
            sqlite_repo,
            conn=conn,
            attempt_audit=attempt_audit,
            admission=admission,
        )
        decision_projection = _finish_lifecycle_decision_projection(
            sqlite_repo,
            conn=conn,
            fence=decision_fence,
            prior_fact=prior_decision_fact,
            case_id=case_id_value,
        )
        sqlite_repo.assert_foreign_keys_clean(conn=conn)
        return {
            "case_id": case_id_value,
            "evidence_id": evidence_id,
            "evidence_created": evidence_created,
            "evidence_bound": evidence_bound,
            "status": status_value,
            "reason_codes": effective_reasons,
            "status_changed": status_changed,
            "source_claim_created": source_claim_created,
            "resolution_revision": resolution_revision,
            "state_fingerprint": state_fingerprint,
            "business_state_changed": business_state_changed,
            "notification_outbox_id": (
                notification_intent.get("outbox_id") if outbox_created
                else (existing_transition.get("outbox_id") if existing_transition is not None else None)
            ),
            "notification_outbox_created": outbox_created,
            "notification_audit_codes": notification_audit_codes,
            "terminal_event_ids": [],
            "allocation_ids": [],
            "admission_status": (
                "admitted_semantic"
                if admission is not None
                else "not_applicable"
            ),
            "semantic_fingerprint": (
                admission.get("semantic_fingerprint")
                if admission is not None
                else None
            ),
            "decision_projection": decision_projection,
            **audit_result,
        }

    return _finish_lifecycle_attempt_cleanup(
        repo,
        with_sqlite_repo_transaction(repo, _run),
    )

def record_lifecycle_attempt_audit_atomically(
    repo: Any,
    *,
    attempt_audit: LifecycleAttemptAuditEnvelope,
) -> dict[str, Any]:
    """Persist one provider failure/stale attempt without business mutation."""

    if attempt_audit.outcome_code in (1, 2):
        raise ValueError(
            "audit-only lifecycle writer accepts only failed or stale attempts"
        )

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError(
                "lifecycle attempt audit requires SQLite transaction authority"
            )
        return sqlite_repo.append_trade_lifecycle_attempt_audit_in_transaction(
            attempt_audit=attempt_audit,
            conn=conn,
        )

    return _finish_lifecycle_attempt_cleanup(
        repo,
        with_sqlite_repo_transaction(repo, _run),
    )

def record_lifecycle_observation_attempt_atomically(
    repo: Any,
    *,
    case_id: str,
    evidence: dict[str, Any],
    expected_lifecycle_generation_token: str,
    attempt_audit: LifecycleAttemptAuditEnvelope,
    direct_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Admit one provider observation without a business transition."""

    case_id_value = str(case_id or "").strip()
    evidence_payload = dict(evidence or {})
    direct_evidence_payload = dict(direct_evidence or {})

    def _run(sqlite_repo: Any, conn: Any | None) -> dict[str, Any]:
        if conn is None:
            raise TypeError(
                "lifecycle observation attempt requires SQLite authority"
            )
        replay = _match_lifecycle_attempt_replay(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            attempt_audit=attempt_audit,
        )
        if replay is not None:
            return replay
        _require_settlement_foreign_keys_clean(sqlite_repo, conn=conn)
        lifecycle_case = sqlite_repo.get_trade_lifecycle_case(
            case_id_value,
            conn=conn,
        )
        if lifecycle_case is None:
            raise ValueError(f"lifecycle case not found: {case_id_value}")
        _require_lifecycle_generation(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            expected_generation_token=(
                expected_lifecycle_generation_token
            ),
        )
        decision_fence, prior_decision_fact = (
            _begin_lifecycle_decision_projection(
                sqlite_repo,
                conn=conn,
                lifecycle_case=lifecycle_case,
            )
        )
        admission = _prepare_settlement_admission(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            evidence=evidence_payload,
            expected_generation_token=(
                expected_lifecycle_generation_token
            ),
        )
        if admission is None:
            raise ValueError(
                "lifecycle observation attempt requires observation admission"
            )
        evidence_created, evidence_bound = (
            _persist_settlement_admission_evidence(
                sqlite_repo,
                conn=conn,
                case_id=case_id_value,
                evidence=evidence_payload,
                admission=admission,
            )
        )
        direct_evidence_created = (
            _persist_direct_stock_settlement_evidence(
                sqlite_repo,
                conn=conn,
                evidence=direct_evidence_payload,
            )
            if direct_evidence_payload
            else False
        )
        _advance_settlement_admission_head(
            sqlite_repo,
            conn=conn,
            case_id=case_id_value,
            admission=admission,
        )
        audit_result = _append_lifecycle_observation_attempt(
            sqlite_repo,
            conn=conn,
            attempt_audit=attempt_audit,
            admission=admission,
        )
        decision_projection = _finish_lifecycle_decision_projection(
            sqlite_repo,
            conn=conn,
            fence=decision_fence,
            prior_fact=prior_decision_fact,
            case_id=case_id_value,
            publish_case=(
                not bool(admission.get("duplicate"))
                or bool(admission.get("head_repaired"))
            ),
        )
        sqlite_repo.assert_foreign_keys_clean(conn=conn)
        return {
            "case_id": case_id_value,
            "evidence_id": admission["evidence_id"],
            "evidence_created": evidence_created,
            "evidence_bound": evidence_bound,
            "direct_evidence_created": direct_evidence_created,
            "admission_status": (
                "duplicate_semantic"
                if bool(admission.get("duplicate"))
                else "admitted_semantic"
            ),
            "semantic_fingerprint": admission[
                "semantic_fingerprint"
            ],
            "decision_projection": decision_projection,
            **audit_result,
        }

    return _finish_lifecycle_attempt_cleanup(
        repo,
        with_sqlite_repo_transaction(repo, _run),
    )
