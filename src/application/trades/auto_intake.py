#!/usr/bin/env python3
from __future__ import annotations

from domain.domain.trade_execution import execution_event_action
from src.application.trades.workflows import recorded_trade_operations
from src.application.ledger.api import open_option_execution_preview_repo, verify_trade_receipt_projection

import argparse
from collections import Counter
import contextlib
from contextvars import ContextVar
from dataclasses import replace
import hashlib
import json
import os
import queue
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, NamedTuple

repo_base = Path(__file__).resolve().parents[3]
if str(repo_base) not in sys.path:
    sys.path.insert(0, str(repo_base))

from domain.domain.trade_account_identity import extract_primary_account_id
from domain.domain.trade_execution import _futu_asset_type, _parse_futu_option_code, execution_source_status
from src.application.config_loader import load_config
from src.application.provider_admission import (
    PluginUnavailableError,
    open_broker_settlement_ports,
    open_broker_trade_history_port,
    open_broker_trade_push_port,
    project_market_quote_route_offline,
    require_market_quote_port,
)
from src.application.symbol_aliases import symbol_aliases_from_config
from src.ports.errors import PortAuthRequiredError, PortCancelledError
from src.application.trades.account_mapping import resolve_trade_intake_config
from src.application.trades.normalizer import normalize_trade_deal
from src.application.trades.resolver import resolve_trade_deal
from src.application.trades.state import (
    append_lifecycle_attempt_checkpoint_seal,
    append_settlement_observation_failures,
    append_trade_intake_audit,
    is_durable_processed_deal,
    load_trade_intake_state,
    update_trade_intake_state_entries,
    upsert_deal_state,
    write_trade_intake_state,
)
from src.application.wheel.config import resolve_wheel_config
from src.application.trades.backfill import payload_deal_id, run_history_backfill
from src.application.trades.order_fee_sync import (
    fee_target_from_trusted_payload,
    preload_fee_selection,
    recover_order_fee_targets,
    sync_order_fees,
)
from src.application.trades.order_fee_timing import (
    ClockSample, fee_clock_sample, fee_elapsed_ms, fee_timing_audit_summary, fee_timing_phase,
)
from src.application.trades.deal_identity import (
    broker_deal_key, broker_deal_key_from_payload, completed_ledger_execution_events,
    structured_deal_keys_from_ledger_event,
)
from src.application.trades.state_reconcile import (
    reconcile_trade_intake_state, reconciled_source_matches_deal,
)
from src.application.trades.lifecycle_outbox import (
    MAX_ATTEMPTS,
)
from src.application.trades.lifecycle_batch_dispatcher import (
    LifecycleReceiptBatchDispatcher,
    lifecycle_receipt_dispatcher_status,
    resolve_lifecycle_receipt_dispatch_scope,
)
from src.application.trades.lifecycle_runtime import (
    ensure_lifecycle_timing_after_intake,
    reconcile_due_lifecycle_cases_for_source,
)
from src.application.trades.settlement_attempts import CALLER_CONTROL_EXCEPTIONS
from src.application.trades.settlement_observation import (
    build_settlement_observation_collector,
)
from src.application.trades.receipt import (
    trade_receipt_delivery_is_current,
    resolve_trade_lifecycle_notification_batch_route,
    send_trade_lifecycle_outbox_payload,
    send_trade_intake_receipt,
)
from src.application.trades.receipt_compensation import (
    LEGACY_FALSE_OUTBOX_REASON,
    compensate_trade_intake_receipts,
    receipt_compensation_takeover,
)
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.trades.inbox import (
    TRADE_INTAKE_ADAPTER_VERSIONS,
    claim_trade_payload,
    read_trade_payload,
    read_trade_payloads_for_reconciliation,
    settle_reconciled_trade_payload,
    resume_trade_payload,
    resume_skipped_trade_payload,
    save_trade_payload_result,
    trade_payload_commit_scope,
    enqueue_trade_payload,
    list_retryable_trade_payloads,
    list_trade_receipt_recovery_rows,
    prepare_trade_receipt_result,
    TradePayloadClaimLost,
    mark_trade_payload_retryable,
    mark_trade_payload_review,
    settle_trade_payload_result,
    trade_payload_evidence_ref,
    trade_inbox_revision,
    trade_inbox_summary,
)
from src.application.opend_fetch_config import opend_fetch_kwargs
from src.application.ledger.api import (
    open_position_ledger_from_runtime_config,
    open_trade_reconciliation_evidence_repo,
    read_trade_intake_recovery_snapshot,
    broker_external_event_key,
    with_sqlite_repo_writer_lock,
    resolve_position_ledger_sqlite_path,
)
from src.application.runtime_paths import resolve_runtime_root

from src.application.trades.intake import (
    TRADE_INTAKE_SOURCE_CONTEXT_KEY,
    TRADE_INTAKE_SOURCE_CONTEXT_SCHEMA,
    process_trade_payload,
)
from src.application.write_contract import attach_write_contract, write_control
from src.infrastructure.io_utils import atomic_write_json, utc_now


TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE = 78
_QUERY_IDLE_SECONDS = 60
_SUPERVISED_SIGTERM_EXIT_CODE: ContextVar[int | None] = ContextVar(
    "auto_intake_supervised_sigterm_exit_code",
    default=None,
)


def _append_evidence_ref(value: Any, evidence_ref: str) -> Any:
    if value is None:
        return [evidence_ref]
    if not isinstance(value, list):
        return value
    return [*value, evidence_ref] if evidence_ref not in value else list(value)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Auto trade intake via OpenD deal push")
    ap.add_argument("action", nargs="?", default="listen", choices=["listen"])
    ap.add_argument("--actor")
    ap.add_argument("--writers-stopped", action="store_true")
    ap.add_argument("--config", required=True)
    ap.add_argument("--data-config", default=None)
    ap.add_argument("--runtime-root", default=None, help="runtime root for state, audit, status, and active ledger store")
    ap.add_argument("--mode", choices=["dry-run", "apply"], default=None)
    ap.add_argument("--confirm", action="store_true", help="confirm high-risk trade-event writes and receipts")
    ap.add_argument("--yes", action="store_true", help="non-interactive confirmation; emits an audit_id")
    ap.add_argument("--state-path", default=None)
    ap.add_argument("--audit-path", default=None)
    ap.add_argument("--status-path", default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--once", action="store_true", help="Validate config and exit")
    ap.add_argument("--deal-json", default=None, help="Replay a single normalized/raw deal payload from a JSON file")
    ap.add_argument("--execution-file", help="Import bounded UTF-8 trade_execution.v1 JSONL; preview by default")
    ap.add_argument("--inbox-id", help="Preview or resume one saved Inbox entry; no broker history query")
    ap.add_argument("--recover-skipped", action="store_true", help="Review or recover one historical skipped or manual-required stock deal")
    ap.add_argument("--expected-recovery-hash", help="Exact hash from --recover-skipped preview")
    ap.add_argument("--retry-failed", action="store_true", help="Allow --deal-json replay of a previously failed deal_id")
    ap.add_argument("--reconcile-state", action="store_true", help="Reconcile historical failed/unresolved deal state from ledger/audit evidence")
    ap.add_argument(
        "--compensate-receipts",
        action="store_true",
        help=(
            "Send one guarded historical receipt for canonical open deal IDs "
            "that carry an explicitly supported unsent marker"
        ),
    )
    ap.add_argument(
        "--compensation-reason",
        default=LEGACY_FALSE_OUTBOX_REASON,
        help="Explicit unsent-marker reason for --compensate-receipts",
    )
    ap.add_argument(
        "--expected-payload-hash",
        default=None,
        help="Exact payload_hash returned by receipt compensation dry-run",
    )
    ap.add_argument("--account", default=None, help="Limit state reconciliation or receipt compensation to one configured intake account")
    ap.add_argument("--deal-id", action="append", default=None, help="Canonical deal ID for state reconciliation or receipt compensation; repeatable")
    ap.add_argument("--apply", action="store_true", help="Apply state reconciliation or confirmed receipt compensation; dry-run by default")
    ap.add_argument("--dry-run", action="store_true", help="Preview state reconciliation or receipt compensation without writing or sending")
    return ap.parse_args(argv)


def _skipped_recovery_snapshot(
    *, inbox_path: Path, inbox_id: str, state_path: Path, ledger_path: Path,
    account_mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    saved = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
    prior_skip = bool(saved and (
        saved.get("status"), saved.get("result_status"), saved.get("result_reason")
    ) == ("handled", "skipped", "not_option_deal"))
    execution = (saved.get("payload") or {}).get("execution_input") if saved else None
    instrument = execution.get("instrument_ref") if isinstance(execution, dict) else None
    raw_payload = (saved or {}).get("payload") or {}
    asset_type = (instrument.get("asset_type") if isinstance(instrument, dict) else
                  _futu_asset_type(raw_payload, _parse_futu_option_code(raw_payload.get("code"))))
    prior_manual = bool(saved and (
        saved.get("status"), saved.get("result_status"), saved.get("result_reason"),
        (saved.get("result") or {}).get("receipt_kind"),
    ) == ("handled", "unresolved", "ambiguous_lifecycle_case_match", "manual_required")
        and asset_type == "stock")
    interrupted = bool(saved and saved.get("status") == "pending"
                       and (saved.get("result") or {}).get("recovery_mode") == "skipped_stock")
    if not (prior_skip or prior_manual or interrupted) or saved.get("identity_status") != "bound":
        raise ValueError("Inbox entry is not an exact historical stock recovery source")
    key = str(saved.get("broker_deal_key") or "")
    parts = key.split(":", 3)
    payload = saved["payload"]
    trusted_source = payload.get("_trade_intake_source") or {}
    physical = str(extract_primary_account_id(payload) or "").strip()
    if len(parts) == 4 and parts[0] == "futu" and all(parts[1:]):
        account = parts[1]
        if physical != parts[2]:
            raise ValueError("saved Futu source physical account differs from payload")
    elif key.startswith("execution:v1:") and len(key) == len("execution:v1:") + 64:
        account = str(trusted_source.get("account") or "").strip()
        result_account = str((saved.get("result") or {}).get("account") or "").strip()
        if (not account or not physical or
                str(trusted_source.get("futu_account_id") or "").strip() != physical
                or (result_account and result_account != account)
                or str(payload.get("environment") or payload.get("trd_env") or "").upper() != "REAL"
                or str(payload.get("external_id_namespace") or "") != "futu.deal"):
            raise ValueError("structured Futu source lacks trusted account binding")
    else:
        raise ValueError("recovery requires one canonical Futu source")
    if account_mapping is not None and (
        account_mapping.get(physical) != account
        or broker_deal_key_from_payload(payload, account_mapping=account_mapping) != key
    ):
        raise ValueError("current account mapping differs from saved Futu source")
    economic_hash = str(saved.get("economic_payload_hash") or "")
    if not economic_hash:
        raise ValueError("saved economic payload hash is missing")
    if saved.get("receipt"):
        raise ValueError("existing receipt requires separate reconciliation")
    state_bytes = state_path.read_bytes() if state_path.is_file() else b""
    state = load_trade_intake_state(state_path)
    entries = {identity: {
        bucket: (state.get(bucket) or {}).get(identity)
        for bucket in ("processed_deal_ids", "failed_deal_ids", "unresolved_deal_ids")
    } for identity in (key, str(saved.get("deal_id") or ""))}
    if prior_skip and not any(
        (entry := item.get("processed_deal_ids") or {}).get("status") == "skipped"
        and entry.get("reason") == "not_option_deal"
        and bool(entry.get("economic_payload_hash"))
        and entry.get("futu_account_id") == physical
        for item in entries.values()
    ):
        raise ValueError("original processed stock skip differs from Inbox source")
    if prior_manual and not any(
        (entry := item.get("unresolved_deal_ids") or {}).get("status") == "unresolved"
        and entry.get("reason") == "ambiguous_lifecycle_case_match"
        and bool(entry.get("economic_payload_hash"))
        and entry.get("futu_account_id") == physical
        for item in entries.values()
    ):
        raise ValueError("original unresolved stock deal differs from Inbox source")
    ledger_snapshot = read_trade_intake_recovery_snapshot(
        ledger_path, account=account, inbox_observation=saved, state_bytes=state_bytes,
    )
    return {
        "inbox_id": inbox_id, "broker_deal_key": key, "account": account,
        "economic_payload_hash": economic_hash, "state_entries": entries,
        **ledger_snapshot,
        "receipt_suppressed": True,
        "lifecycle_outbox_status": "suppressed", "dry_run": True,
    }


def _log(message: str) -> None:
    level = "<3>" if message.startswith("[ERROR]") else "<4>" if message.startswith("[WARN]") else ""
    print(level + message, flush=True)




def _receipt_deal_snapshot(deal: Any) -> dict[str, Any]:
    return {key: getattr(deal, key, None) for key in (
        "deal_id", "internal_account", "futu_account_id", "symbol", "option_type", "side",
        "position_effect", "contracts", "price", "strike", "multiplier", "expiration_ymd",
        "currency", "trade_time_ms", "asset_type", "execution_input",
    )} if deal is not None else {}


@contextlib.contextmanager
def _receipt_preparation_scope(*, source: dict[str, Any], deal: Any, result: dict[str, Any]):
    key = broker_external_event_key(deal) if deal is not None else ""
    parts = key.split(":")
    if len(parts) != 4 or parts[0] != "futu" or not parts[2].isdigit() or not parts[3].isdigit():
        yield result
        return
    with receipt_compensation_takeover(source=source, account=deal.internal_account,
                                      canonical_deal_id=key) as evidence:
        yield {**result, "_receipt_legacy_evidence": evidence}


def _readback_trade_receipt_result(*, repo: Any, deal: Any,
                                  result: dict[str, Any],
                                  observed_attempt_count: int | None = None) -> dict[str, Any]:
    """Resolve uncertain writes from one read-only snapshot, never through the writer."""
    diagnostics = dict(result.get("diagnostics") or {})
    policy = result.get("retry_policy")
    saved_attempt_count = policy.get("attempt_count") if isinstance(policy, dict) else None
    if (result.get("status") == "failed"
            and diagnostics.get("exception_stage") == "lifecycle_context_read"
            and diagnostics.get("write_outcome") == "not_started"
            and result.get("receipt_kind") not in {"recorded", "verification_pending"}
            and type(saved_attempt_count) is int and saved_attempt_count > 0
            and type(observed_attempt_count) is int and observed_attempt_count > 0
            and saved_attempt_count == observed_attempt_count):
        # The original saved policy must prove the observed latest attempt;
        # a newer claim retains an older result until it saves its own outcome.
        return result
    try:
        if deal is None or not getattr(deal, "execution_input", None):
            raise ValueError("execution identity unavailable for readback")
        if getattr(deal, "asset_type", None) != "option":
            raise ValueError("non-option execution requires its existing ledger owner readback")
        path = getattr(repo, "db_path", None)
        if not isinstance(path, (str, Path)):
            raise ValueError("ledger readback path unavailable")
        evidence = open_trade_reconciliation_evidence_repo(path).read_trade_receipt_evidence()
        events = evidence["trade_events"]
        complete = completed_ledger_execution_events(events, deal)
        if complete:
            action = execution_event_action(complete)
            if action == "close" and (getattr(deal, "position_effect", None) == "close"
                                      or diagnostics.get("notification_authority") == "lifecycle_outbox"):
                # Pure lifecycle closes retain their durable receipt owner.
                raise ValueError("lifecycle result requires lifecycle readback")
            verify_trade_receipt_projection(evidence)
            diagnostics.update(retryable=False, verification_pending=False, recovered_from_ledger=True)
            return {**result, "status": "applied", "action": action, "reason": f"applied_{action}",
                    "account": deal.internal_account, "deal_id": deal.deal_id,
                    "receipt_kind": "recorded", "diagnostics": diagnostics,
                    "operations": [op.to_payload() for op in recorded_trade_operations(complete)],
                    "_receipt_payload": _receipt_deal_snapshot(deal)}
        keys = {broker_deal_key_from_payload(deal.execution_input, account_mapping=None),
                broker_external_event_key(deal)} - {""}
        if any(keys.intersection(structured_deal_keys_from_ledger_event(event)) for event in events):
            raise ValueError("execution evidence voided or incomplete")
        if result.get("receipt_kind") == "recorded" or result.get("status") == "applied":
            raise ValueError("previously recorded execution is absent")
        diagnostics["verification_pending"] = False
        # A crashed claim with no result can retry only after absence is established.
        retryable = bool(diagnostics.get("retryable") or diagnostics.get("verification_retryable") or not result)
        diagnostics.update(retryable=retryable, readback="absent")
        return {**result, "status": "failed", "reason": result.get("reason") or "interrupted_before_recording",
                "account": deal.internal_account, "deal_id": deal.deal_id,
                "receipt_kind": "pending_retry" if retryable else "manual_required",
                "diagnostics": diagnostics, "_receipt_payload": _receipt_deal_snapshot(deal)}
    except Exception as exc:
        diagnostics.setdefault("notification_category", result.get("status") or "failed")
        diagnostics["verification_retryable"] = bool(diagnostics.get("verification_retryable") or diagnostics.get("retryable") or not result)
        diagnostics.update(retryable=False, verification_pending=True,
                           readback_error=f"{type(exc).__name__}: {exc}")
        return {**result, "status": result.get("status") if result.get("status") in {"failed", "unresolved"} else "failed",
                "receipt_kind": "verification_pending", "diagnostics": diagnostics,
                "_receipt_payload": _receipt_deal_snapshot(deal)}


def recover_trade_intake_receipts(*, repo: Any, source: dict[str, Any],
                                  receipt_callback: Callable[[dict[str, Any]], Any],
                                  stop_event: threading.Event) -> dict[str, Any]:
    """Run bounded local readback and notification work independently of OpenD."""
    path = source["inbox_path"]
    counts: dict[str, Any] = {"checked": 0, "sent": 0, "errors": []}
    if not source.get("enabled", True) or not (source.get("receipt") or {}).get("enabled", True):
        return counts
    for row in list_trade_receipt_recovery_rows(path, account_ids=source.get("futu_account_ids") or [], limit=100):
        if stop_event.is_set():
            break
        try:
            result = dict(row.get("result") or {})
            snapshot = result.get("_receipt_payload") or (row.get("receipt") or {}).get("payload")
            if snapshot:
                # The frozen receipt snapshot omits source fields; identity proof owns
                # the durable Inbox payload from this same CAS observation.
                deal = SimpleNamespace(**{**snapshot, "raw_payload": row["payload"]})
            elif result.get("receipt_kind") == "manual_required" and result.get("account"):
                deal = SimpleNamespace(internal_account=result["account"], deal_id=result.get("deal_id"))
            else:
                deal = normalize_trade_deal(row["payload"], futu_account_mapping=source.get("account_mapping"),
                                            allow_opend_refresh=False)
            execution = row["payload"].get("execution_input") or row["payload"]
            physical = str((execution.get("broker_account_ref") or {}).get("external_account_id")
                           or extract_primary_account_id(row["payload"]) or "")
            account = str(getattr(deal, "internal_account", "") or "")
            if (not account or (source.get("account") and account != source["account"])
                    or (source.get("account_mapping") or {}).get(physical) != account):
                continue
            with _receipt_preparation_scope(source={**source, "account": account}, deal=deal, result=result) as prepared:
                # Keep compensation -> repository -> Inbox order; an expired lease may still be committing.
                with with_sqlite_repo_writer_lock(repo):
                    if row["status"] == "pending":
                        prepared = {**prepared, **_readback_trade_receipt_result(
                            repo=repo, deal=deal, result=result, observed_attempt_count=row["attempt_count"])}
                    prepared.setdefault("_receipt_payload", _receipt_deal_snapshot(deal))
                    result = prepare_trade_receipt_result(path, inbox_id=row["inbox_id"], result=prepared,
                        expected_payload_version=row["payload_version"], expected_result=row.get("result"),
                        expected_observation=row)
            if stop_event.is_set():
                break
            sent = receipt_callback({"result": result, "deal": deal, "effective_payload": result["_receipt_payload"],
                "payload": row["payload"], "state": {}, "state_path": source["state_path"],
                "audit_path": source.get("audit_path"), "apply_changes": True,
                "inbox_path": path, "inbox_id": row["inbox_id"], "source": row["source"]})
            counts["checked"] += 1
            counts["sent"] += int(bool(isinstance(sent, dict) and sent.get("delivery_confirmed") and sent.get("status") == "sent"))
        except TradePayloadClaimLost:
            continue
        except Exception as exc:
            counts["errors"].append({"inbox_id": row["inbox_id"], "error": f"{type(exc).__name__}: {exc}"})
    return counts


def _trade_attribution_diagnosis(
    *,
    repo: Any,
    config: dict[str, Any],
    account: str,
    symbol: Any,
    execution: Mapping[str, Any],
    runtime_root: Path,
) -> dict[str, Any]:
    """Best-effort per-fill attribution preview bound to the fill's own market config.

    The fill's market may differ from the listener source's market; the preview is
    then built from that market's generated runtime config, never from the source
    config. A missing, stale or mismatched sibling config keeps the existing
    best-effort receipt contract and surfaces as ``attribution_error``.
    """
    try:
        from domain.domain.symbol_identity import symbol_market
        from domain.domain.trade_execution import execution_identity_from_input
        from src.application.ledger.api import read_trade_attribution_snapshot, trade_attribution_facts_from_events
        from src.application.trades.attribution import (
            attribution_result_payload, bind_attribution_market_config,
            build_trade_attribution_view)
        from src.application.wheel.candidate_snapshot import load_wheel_scan_recommendation_evidence

        market = str(symbol_market(symbol) or "").lower()
        bound = bind_attribution_market_config(config=config, repo=repo, account=account, market=market,
            runtime_root=runtime_root)
        rows = read_trade_attribution_snapshot(repo, account=account, market=market)
        instant = int(time.time() * 1000)
        execution_key = execution_identity_from_input(execution)
        account_facts = trade_attribution_facts_from_events(rows["trade_events"], account=account)
        target_facts = [row for row in account_facts if row["execution_key"] == execution_key]
        wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
            runtime_root=runtime_root, account=account, market=market, facts=target_facts,
        )
        view = build_trade_attribution_view(rows, config=bound, account=account, market=market, now_ms=instant,
            wheel_scan_evidence=wheel_scan_evidence, _account_facts=account_facts)
        matched = [row for row in view["rows"] if row["execution_key"] == execution_key]
        if len(matched) != 1:
            return {}
        return {"attribution_result": attribution_result_payload(matched[0])}
    except Exception as exc:
        return {"attribution_error": type(exc).__name__}


def _process_payload(
    payload: dict[str, Any],
    *,
    repo: Any,
    state_path: Path,
    audit_path: Path,
    account_mapping: dict[str, str],
    futu_account_ids: list[str],
    apply_changes: bool,
    host: str,
    port: int,
    config: dict[str, Any] | None = None,
    config_path: Path | None = None,
    runtime_root: Path | None = None,
    before_receipt_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    on_result_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    retry_failed_deal: bool = False,
    recover_skipped: bool = False,
    source: str = "push",
    allow_external_lookup: bool = True,
    inbox_path: Path | None = None,
) -> dict[str, Any]:
    inbox_path = Path(inbox_path or Path(state_path).with_name("trade_intake_inbox.sqlite3"))
    if apply_changes:
        inbox_path = resolve_execution_inbox_path(repo, inbox_path)
    input_errors = (payload.get("_trade_intake_file_errors") or
                    payload.get("_trade_intake_source_identity_errors"))
    review_reason = ("source_identity_needs_review" if payload.get("_trade_intake_source_identity_errors")
                     else "file_input_needs_review")
    claim = None

    def _record_lookup_evidence(lookup: Any) -> dict[str, Any] | None:
        diagnostics = dict(getattr(lookup, "diagnostics", {}) or {})
        evidence = diagnostics.get("deal_lookup_evidence") or diagnostics.get("underlying_lookup_evidence")
        underlying_errors = (diagnostics.get("underlying_conflicts") or {}).get("errors") or []
        if not apply_changes or not isinstance(evidence, dict):
            return None
        if broker_deal_key_from_payload(evidence, account_mapping=account_mapping) != key:
            raise ValueError("lookup economic evidence changed execution identity")
        with with_sqlite_repo_writer_lock(repo):
            recorded_id = enqueue_trade_payload(
                inbox_path, payload=evidence, source="lookup", broker_deal_key=key, repo=repo,
                adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["lookup"],
                underlying_conflict_errors=underlying_errors,
            )
            recorded = read_trade_payload(inbox_path, inbox_id=recorded_id)
            if recorded_id != inbox_id or recorded is None:
                raise RuntimeError("lookup evidence readback missing")
            if underlying_errors and not (
                recorded["status"] in {"conflict", "handled"} or (
                    recorded["status"] == "identity_needs_review"
                    and recorded["result_reason"] == "broker_underlying_symbol_conflict")
            ):
                raise RuntimeError("lookup underlying conflict was not durably quarantined")
        return recorded

    def _lookup_conflict_result(
        lookup: Any, observed: dict[str, Any] | None, *, recover_missing_status: bool = False,
    ) -> dict[str, Any] | None:
        diagnostics = dict(getattr(lookup, "diagnostics", {}) or {})
        economic_errors = diagnostics.get("economic_conflicts") or []
        underlying_errors = (diagnostics.get("underlying_conflicts") or {}).get("errors") or []
        observed_conflict = (observed or {}).get("status") == "conflict" and not (
            recover_missing_status and (observed or {}).get("result_reason") == "broker_deal_status_missing")
        if not (economic_errors or underlying_errors or observed_conflict):
            return None
        if apply_changes and economic_errors and (observed or {}).get("status") != "conflict":
            raise RuntimeError("lookup economic conflict was not durably quarantined")
        handled = (observed or {}).get("status") == "handled"
        return {"status": "skipped" if handled else "unresolved",
                "reason": "duplicate" if handled else (observed or {}).get("result_reason") or (
                    "broker_economic_payload_conflict" if economic_errors else "broker_underlying_symbol_conflict"),
                "deal_id": payload_deal_id(payload), **({"inbox_id": inbox_id} if apply_changes else {}),
                "diagnostics": {"retryable": False, "errors": economic_errors + underlying_errors,
                                "enrichment": diagnostics}}

    if apply_changes:
        key = ("" if (payload.get("_trade_intake_file_identity_unbound") or payload.get("_trade_intake_source_identity_errors")) else
               broker_deal_key_from_payload(payload, account_mapping=account_mapping))
        inbox_id = enqueue_trade_payload(
            inbox_path,
            payload=payload,
            source=source,
            broker_deal_key=key,
            repo=repo,
            adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS.get(
                str(source or "").strip().lower(), "legacy/unversioned"
            ),
        )
        evidence_ref = trade_payload_evidence_ref(inbox_id)
        nested_execution = payload.get("execution_input")
        if isinstance(nested_execution, dict):
            payload = {
                **payload,
                "execution_input": {
                    **nested_execution,
                    "evidence_refs": _append_evidence_ref(
                        nested_execution.get("evidence_refs"), evidence_ref
                    ),
                },
            }
        else:
            payload = {
                **payload,
                "evidence_refs": _append_evidence_ref(payload.get("evidence_refs"), evidence_ref),
            }
        stored = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
        if (
            source == "push"
            and allow_external_lookup
            and (stored or {}).get("result_reason") == "broker_deal_status_missing"
        ):
            lookup_port = open_broker_trade_history_port(
                config,
                broker_id="futu",
                route_binding={"host": host, "port": port},
            )
            try:
                lookup = lookup_port.enrich_deal_account_identity(
                    payload,
                    cfg=config,
                    physical_account_ids=futu_account_ids,
                    symbol_aliases=symbol_aliases_from_config(config),
                )
            finally:
                lookup_port.close()
            stored = _record_lookup_evidence(lookup) or stored
            conflict_result = _lookup_conflict_result(lookup, stored, recover_missing_status=True)
            if conflict_result is not None:
                return conflict_result
            checked = lookup.payload
            if (
                execution_source_status(checked) is not None
                and broker_deal_key_from_payload(checked, account_mapping=account_mapping) == key
            ):
                enqueue_trade_payload(
                    inbox_path, payload=checked, source="lookup", broker_deal_key=key,
                    repo=repo, adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["lookup"],
                )
                payload = checked
                stored = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
        if input_errors:
            mark_trade_payload_review(inbox_path, inbox_id=inbox_id, errors=input_errors, repo=repo)
            return {"status": "unresolved", "reason": review_reason, "inbox_id": inbox_id,
                    "diagnostics": {"errors": input_errors, "retryable": False}}
        if retry_failed_deal:
            resume_trade_payload(inbox_path, inbox_id=inbox_id, operator="manual-retry", repo=repo)
        claim = claim_trade_payload(inbox_path, inbox_id=inbox_id, repo=repo,
                                    owner=f"listener:{os.getpid()}",
                                    recover_skipped=recover_skipped)
        if claim is None:
            status = str((stored or {}).get("status") or "identity_needs_review")
            saved = dict((stored or {}).get("result") or {})
            return {**saved, "status": "skipped" if status == "handled" else "unresolved",
                    "reason": "duplicate" if status == "handled" else f"inbox_{status}",
                    "deal_id": payload_deal_id(payload),
                    "inbox_id": inbox_id, "diagnostics": {"retryable": status == "pending"}}
        if recover_skipped and (json.loads(claim.get("result_json") or "null") or {}).get(
            "recovery_mode"
        ) != "skipped_stock":
            raise ValueError("recovery claim is not the original skipped stock source")
        retry_failed_deal = retry_failed_deal or str(claim.get("last_error") or "").startswith("resumed_by:") or (
            str(claim.get("result_status") or "").strip().lower() == "failed"
            and str(claim.get("result_reason") or "").startswith("exception:")
        )
        payload = {**payload, "_trade_intake_delivery_purpose": claim["delivery_purpose"]}
    elif input_errors:
        return {"status": "unresolved", "reason": review_reason,
                "diagnostics": {"errors": input_errors, "retryable": False}}

    normalized_deal = None
    opend_config = opend_fetch_kwargs(config) if isinstance(config, dict) else None
    def normalize_fn(raw: dict[str, Any], *, futu_account_mapping=None):
        nonlocal normalized_deal
        deal = normalize_trade_deal(
            raw, futu_account_mapping=futu_account_mapping, repo_base=repo_base,
            runtime_root=runtime_root, config_path=config_path, config=config,
            host=host, port=port, opend_fetch_config=opend_config,
            allow_opend_refresh=bool(allow_external_lookup),
        )
        associations = dict((claim or {}).get("associations") or {})
        if not associations:
            normalized_deal = deal
            return deal
        execution = dict(deal.execution_input or {})
        changes = {}
        for field, value in associations.items():
            if field not in {"position_effect", "external_order_id", "external_order_namespace"} or not value:
                continue
            current = execution.get(field)
            if current and current != value:
                raise ValueError(f"trade claim association conflict: {field}")
            execution[field] = value
            attribute = {"position_effect": "position_effect", "external_order_id": "order_id"}.get(field)
            if attribute:
                existing = getattr(deal, attribute)
                if existing and existing != value:
                    raise ValueError(f"trade claim association conflict: {field}")
                changes[attribute] = value
        normalized_deal = replace(deal, execution_input=execution, **changes)
        return normalized_deal

    def _resolve_with_wheel_intent(deal: Any, **kwargs: Any) -> Any:
        deal_account = str(getattr(deal, "internal_account", "") or "").strip()
        wheel_start_enabled = bool(
            isinstance(config, dict)
            and deal_account
            and resolve_wheel_config(
                config,
                deal_account,
            ).get("enabled_for_new_lifecycle")
        )
        resolve_kwargs = {**kwargs, "wheel_start_enabled": wheel_start_enabled,
                          "retry_with_new_associations": bool((claim or {}).get("new_associations"))}
        if recover_skipped:
            resolve_kwargs.update(retry_skipped_deal=True, notification_status="suppressed")
        scope = (trade_payload_commit_scope(inbox_path, claim=claim, repo=repo)
                 if claim is not None else contextlib.nullcontext())
        with scope:
            resolved = resolve_trade_deal(deal, **resolve_kwargs)
            if (claim is not None and claim.get("receipt_recovery_allowed")
                    and resolved.reason == "ledger_recorded" and resolved.action in {"open", "close", "open_close"}):
                resolved = replace(resolved, status="applied", reason=f"applied_{resolved.action}",
                                   diagnostics={**resolved.diagnostics, "recovered_from_ledger": True})
            return resolved

    def _before_receipt(current: dict[str, Any]) -> dict[str, Any]:
        if not current.get("account"):
            execution = payload.get("execution_input") or payload
            physical = extract_primary_account_id(payload) or (execution.get("broker_account_ref") or {}).get("external_account_id")
            if str(physical or "") in futu_account_ids and str(physical or "") in account_mapping:
                current = {**current, "account": account_mapping[str(physical)]}
        if claim is not None and (current.get("diagnostics") or {}).get("exception_stage") in {"resolve", "post_resolve"}:
            current = _readback_trade_receipt_result(repo=repo, deal=normalized_deal, result=current)
        if before_receipt_fn is not None:
            current = before_receipt_fn(current) or current
        if (apply_changes and allow_external_lookup and isinstance(config, dict)
                and current.get("status") == "applied" and normalized_deal is not None
                and getattr(normalized_deal, "asset_type", None) == "option"
                and (claim is None or claim.get("delivery_purpose") == "live")):
            from domain.domain.symbol_identity import symbol_market
            from src.application.quality.service import check_post_trade_positions
            current = {**current, "position_quality_check": check_post_trade_positions(
                repo=repo, cfg=config, account=normalized_deal.internal_account,
                market=str(symbol_market(normalized_deal.symbol) or "").lower())}
        if isinstance(config, dict) and runtime_root is not None and current.get("action") in {"open", "open_close"}:
            current = {**current, **_trade_attribution_diagnosis(
                repo=repo, config=config,
                account=str(getattr(normalized_deal, "internal_account", "") or ""),
                symbol=getattr(normalized_deal, "symbol", ""),
                execution=getattr(normalized_deal, "execution_input", None) or {},
                runtime_root=runtime_root)}
        if _lifecycle_notification_is_outbox_owned({"deal": normalized_deal, "result": current}):
            current = {**current, "receipt_notification_owner": "lifecycle_outbox"}
        if recover_skipped:
            current = {**current, "receipt_notification_owner": "lifecycle_outbox",
                       "receipt_suppression_reason": "historical_recovery",
                       "recovery_mode": "skipped_stock"}
        if claim is not None:
            with _receipt_preparation_scope(source={"state_path": state_path,
                    "account": getattr(normalized_deal, "internal_account", None)},
                    deal=normalized_deal, result=current) as prepared:
                current = save_trade_payload_result(inbox_path, claim=claim, result={
                    **prepared, "_receipt_payload": _receipt_deal_snapshot(normalized_deal)})
        return current

    def _write_state(path: Path, current: dict[str, Any]) -> Path:
        scope = (trade_payload_commit_scope(inbox_path, claim=claim, repo=repo)
                 if claim is not None else contextlib.nullcontext())
        with scope:
            if claim is None:
                return write_trade_intake_state(path, current)
            return update_trade_intake_state_entries(
                path,
                current,
                deal_ids=(
                    str(claim.get("broker_deal_key") or ""),
                    payload_deal_id(payload),
                ),
            )

    def _receipt(context: dict[str, Any]) -> dict[str, Any] | None:
        if claim is not None:
            current = context["result"]
            if not current.get("receipt_kind") and (current.get("diagnostics") or {}).get("exception_stage") in {"resolve", "post_resolve"}:
                current = _readback_trade_receipt_result(repo=repo, deal=context.get("deal"), result=current)
            if _lifecycle_notification_is_outbox_owned({**context, "result": current}):
                current = {**current, "receipt_notification_owner": "lifecycle_outbox"}
            with _receipt_preparation_scope(source={"state_path": state_path,
                    "account": getattr(context.get("deal"), "internal_account", None)},
                    deal=context.get("deal"), result=current) as prepared:
                enriched = save_trade_payload_result(inbox_path, claim=claim, result={
                    **prepared, "_receipt_payload": _receipt_deal_snapshot(context.get("deal"))})
            context["result"].update(enriched)
        if recover_skipped:
            return {"status": "skipped", "reason": "historical_recovery", "delivery_confirmed": False}
        if claim is not None and claim.get("association_enrichment"):
            return {"status": "skipped", "reason": "execution_association_enrichment", "delivery_confirmed": False}
        if claim is not None and claim["delivery_purpose"] == "historical":
            return {"status": "skipped", "reason": "historical_import", "delivery_confirmed": False}
        if claim is not None and not claim.get("receipt_recovery_allowed"):
            return {"status": "skipped", "reason": "legacy_receipt_history_unproven", "delivery_confirmed": False}
        if on_result_fn is None:
            return None
        return on_result_fn({**context, "inbox_path": inbox_path, "inbox_claim": claim,
                             "inbox_id": claim["inbox_id"] if claim else None})

    try:
        lookup = None
        if allow_external_lookup:
            if apply_changes:
                # Keep state validation ahead of provider work; generic intake rechecks its own snapshot.
                load_trade_intake_state(state_path)
            lookup_port = open_broker_trade_history_port(
                config,
                broker_id="futu",
                route_binding={"host": host, "port": port},
            )
            try:
                lookup = lookup_port.enrich_deal_account_identity(
                    payload,
                    cfg=config,
                    physical_account_ids=futu_account_ids,
                    symbol_aliases=symbol_aliases_from_config(config),
                )
            finally:
                lookup_port.close()
            observed = _record_lookup_evidence(lookup)
            conflict_result = _lookup_conflict_result(lookup, observed)
            if conflict_result is not None:
                return conflict_result
        result = process_trade_payload(
        payload,
        repo=repo,
        state_path=state_path,
        audit_path=audit_path,
        account_mapping=account_mapping,
        apply_changes=apply_changes,
        load_trade_intake_state_fn=load_trade_intake_state,
        write_trade_intake_state_fn=_write_state,
        upsert_deal_state_fn=upsert_deal_state,
        append_trade_intake_audit_fn=append_trade_intake_audit if apply_changes else lambda *_a, **_k: None,
        enrich_trade_payload_fn=(lambda _raw: lookup) if allow_external_lookup else None,
        normalize_trade_deal_fn=normalize_fn,
        resolve_trade_deal_fn=_resolve_with_wheel_intent,
        before_receipt_fn=_before_receipt,
        on_result_fn=_receipt,
        retry_failed_deal=retry_failed_deal,
        source=source,
    )
    except TradePayloadClaimLost:
        raise
    except Exception as exc:
        if claim is not None:
            mark_trade_payload_retryable(inbox_path, inbox_id=claim["inbox_id"],
                                         error=f"{type(exc).__name__}: {exc}", claim=claim)
        raise
    if claim is not None:
        settle_trade_payload_result(inbox_path, inbox_id=claim["inbox_id"], result=result, claim=claim)
        result["inbox_id"] = claim["inbox_id"]
    return result


def _bind_push_payload_to_source(
    payload: dict[str, Any],
    *,
    source: dict[str, Any],
    received_at_utc: str,
) -> dict[str, Any]:
    """Bind a raw push to its trusted OpenD source before durable identity is built."""

    out = dict(payload)
    source_id = str(source.get("id") or "").strip()
    source_account = str(source.get("account") or "").strip().lower()
    host = str(source.get("host") or "127.0.0.1").strip()
    port = int(source.get("port") or 11111)
    account_mapping = {
        str(key or "").strip(): str(value or "").strip().lower()
        for key, value in dict(source.get("account_mapping") or {}).items()
        if str(key or "").strip() and str(value or "").strip()
    }
    configured_account_ids = list(
        dict.fromkeys(
            str(value or "").strip()
            for value in list(source.get("futu_account_ids") or [])
            if str(value or "").strip()
        )
    )
    futu_account_id = str(extract_primary_account_id(out) or "").strip()
    if futu_account_id:
        if configured_account_ids and futu_account_id not in configured_account_ids:
            raise ValueError(
                "push futu_account_id conflicts with OpenD source binding: "
                f"source_id={source_id or '-'} port={port} "
                f"payload={futu_account_id} configured={','.join(configured_account_ids)}"
            )
    else:
        raise ValueError(
            "push OpenD source binding requires verified futu_account_id when "
            f"the payload omits account identity: source_id={source_id or '-'} "
            f"port={port} configured_count={len(configured_account_ids)}"
        )

    mapped_account = str(account_mapping.get(futu_account_id) or "").strip().lower()
    if source_account and mapped_account and source_account != mapped_account:
        raise ValueError(
            "push OpenD source account conflicts with account mapping: "
            f"source_id={source_id or '-'} port={port} "
            f"source_account={source_account} mapped_account={mapped_account}"
        )
    account = source_account or mapped_account
    if not account:
        raise ValueError(
            "push OpenD source binding cannot resolve internal account: "
            f"source_id={source_id or '-'} port={port} futu_account_id={futu_account_id}"
        )
    for key in ("internal_account", "account"):
        payload_account = str(out.get(key) or "").strip().lower()
        if payload_account and payload_account != account:
            raise ValueError(
                "push payload account conflicts with OpenD source binding: "
                f"source_id={source_id or '-'} port={port} "
                f"payload_account={payload_account} source_account={account}"
            )

    out["futu_account_id"] = futu_account_id
    out[TRADE_INTAKE_SOURCE_CONTEXT_KEY] = {
        "schema_version": TRADE_INTAKE_SOURCE_CONTEXT_SCHEMA,
        "transport": "push",
        "source_id": source_id or account,
        "account": account,
        "futu_account_id": futu_account_id,
        "opend_process": "FutuOpenD",
        "opend_host": host,
        "opend_port": port,
        "received_at_utc": str(received_at_utc),
    }
    return out


_STOP_SENTINEL = object()


class _SignalSafeStopEvent(threading.Event):
    """Event using an RLock so a SIGTERM handler on the main thread cannot deadlock,
    recording the exact monotonic timestamp of first set() and waking coordinators."""

    def __init__(self) -> None:
        super().__init__()
        self._cond = threading.Condition(threading.RLock())
        self._set_at_monotonic: float | None = None
        self._on_set_callbacks: list[Callable[[], None]] = []

    @property
    def set_at_monotonic(self) -> float | None:
        return self._set_at_monotonic

    def register_on_set(self, callback: Callable[[], None]) -> None:
        with self._cond:
            if self.is_set():
                fire_now = True
            else:
                self._on_set_callbacks.append(callback)
                fire_now = False
        if fire_now:
            callback()

    def set(self) -> None:
        callbacks: list[Callable[[], None]] = []
        with self._cond:
            if self._set_at_monotonic is None:
                self._set_at_monotonic = time.monotonic()
            super().set()
            if self._on_set_callbacks:
                callbacks = list(self._on_set_callbacks)
                self._on_set_callbacks.clear()
        for callback in callbacks:
            callback()


def _coordinate_listener_sources(
    sources: list[dict[str, Any]],
    *,
    run_source: Callable[[dict[str, Any], threading.Event], int],
    shutdown_timeout_sec: float = 5.0,
    stop_event: threading.Event | None = None,
) -> int:
    external_stop = stop_event is not None
    stop_event = stop_event or threading.Event()
    results: Any = queue.SimpleQueue() if external_stop else queue.Queue()

    watcher_cancel = threading.Event()
    watcher_thread: threading.Thread | None = None
    plain_stop_at: list[float] = []

    def _stop_timestamp() -> float:
        if (
            isinstance(stop_event, _SignalSafeStopEvent)
            and stop_event.set_at_monotonic is not None
        ):
            return stop_event.set_at_monotonic
        if plain_stop_at:
            return plain_stop_at[0]
        return time.monotonic()

    if external_stop:
        if isinstance(stop_event, _SignalSafeStopEvent):
            stop_event.register_on_set(lambda: results.put(_STOP_SENTINEL))
        else:
            def _watch_plain_stop() -> None:
                while not watcher_cancel.is_set():
                    if stop_event.wait(0.01):
                        plain_stop_at.append(time.monotonic())
                        results.put(_STOP_SENTINEL)
                        return

            watcher_thread = threading.Thread(
                target=_watch_plain_stop,
                name="trade-intake-stop-watcher",
                daemon=True,
            )
            watcher_thread.start()

    def _worker(source: dict[str, Any]) -> None:
        try:
            result = run_source(source, stop_event)
        except Exception as exc:
            _log(f"[ERROR] listener source={source.get('id')} crashed: {type(exc).__name__}: {exc}")
            result = 1
        results.put(result)
        # A source finishing is terminal for the coordinated listener set. Stop
        # siblings so the service cannot remain partially alive.
        stop_event.set()

    threads = [
        threading.Thread(target=_worker, args=(source,), name=f"trade-intake-{source.get('id')}", daemon=True)
        for source in sources
    ]
    exit_code = 0
    completed = 0
    shutdown_deadline: float | None = None
    timed_out = False
    timeout_sec = max(0.0, float(shutdown_timeout_sec))

    def _record_result(source_code: int) -> None:
        nonlocal completed, exit_code
        completed += 1
        if source_code == TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE or (source_code != 0 and exit_code == 0):
            exit_code = source_code

    try:
        for thread in threads:
            thread.start()
        while completed < len(threads):
            if stop_event.is_set() and shutdown_deadline is None:
                shutdown_deadline = _stop_timestamp() + timeout_sec
            # Results and external stop sentinels wake the coordinator directly.
            # Keep a finite wait on Windows so Ctrl+C can interrupt an idle queue.
            wait_timeout: float | None = 0.2 if os.name == "nt" else None
            if shutdown_deadline is not None:
                remaining = shutdown_deadline - time.monotonic()
                if remaining <= 0:
                    if timeout_sec > 0 or time.monotonic() > shutdown_deadline:
                        timed_out = True
                    break
                wait_timeout = remaining if wait_timeout is None else min(wait_timeout, remaining)
            try:
                item = results.get(timeout=wait_timeout)
            except queue.Empty:
                if shutdown_deadline is not None and time.monotonic() >= shutdown_deadline:
                    timed_out = True
                    break
                continue
            if item is _STOP_SENTINEL:
                if shutdown_deadline is None:
                    shutdown_deadline = _stop_timestamp() + timeout_sec
                continue
            if shutdown_deadline is not None and time.monotonic() > shutdown_deadline:
                timed_out = True
                if item != 0:
                    _record_result(item)
                break
            _record_result(item)
            if shutdown_deadline is None:
                shutdown_deadline = time.monotonic() + timeout_sec
        for thread in threads:
            remaining = None if shutdown_deadline is None else max(0.0, shutdown_deadline - time.monotonic())
            thread.join(timeout=remaining)
        if timed_out and exit_code == 0:
            exit_code = 1
        # A worker can publish its result during the final join. Consume only
        # results already available; never accept a late 0 after timeout.
        while completed < len(threads):
            try:
                item = results.get_nowait()
            except queue.Empty:
                break
            if item is _STOP_SENTINEL:
                continue
            if timed_out and item == 0:
                continue
            _record_result(item)
        alive_threads = [thread for thread in threads if thread.is_alive()]
        for thread in alive_threads:
            _log(f"[ERROR] listener thread={thread.name} did not stop within {timeout_sec:g} sec")
        if timed_out or completed != len(threads) or alive_threads:
            _log(f"[ERROR] listener shutdown incomplete: results={completed}/{len(threads)} alive={len(alive_threads)}")
            if exit_code == 0:
                exit_code = 1
    except KeyboardInterrupt:
        stop_event.set()
        for thread in threads:
            thread.join(timeout=timeout_sec)
        return 0
    finally:
        watcher_cancel.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=0.5)
    return exit_code

def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base = repo_base
    runtime_resolution = resolve_runtime_root(repo_root=base, runtime_root=args.runtime_root)
    runtime_root = runtime_resolution.runtime_root
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = (base / cfg_path).resolve()
    cfg = load_config(base=base, config_path=cfg_path, is_scheduled=False, log=_log)
    cfg["config_source_path"] = str(cfg_path.resolve())
    intake_cfg = resolve_trade_intake_config(
        cfg,
        mode_override=args.mode,
        state_path_override=args.state_path,
        audit_path_override=args.audit_path,
        status_path_override=args.status_path,
    )
    if args.host or args.port:
        sources = _legacy_override_sources(intake_cfg, host=args.host, port=args.port)
    else:
        sources = list(intake_cfg.get("sources") or [])
    state_path = intake_cfg["state_path"]
    audit_path = intake_cfg["audit_path"]
    status_path = intake_cfg["status_path"]
    if not state_path.is_absolute():
        state_path = (runtime_root / state_path).resolve()
    if not audit_path.is_absolute():
        audit_path = (runtime_root / audit_path).resolve()
    if not status_path.is_absolute():
        status_path = (runtime_root / status_path).resolve()
    sources = [_resolve_source_paths(source, runtime_root=runtime_root) for source in sources]
    status_base = _status_base_payload(
        cfg_path=cfg_path,
        intake_cfg=intake_cfg,
        state_path=state_path,
        audit_path=audit_path,
        status_path=status_path,
        host=str(args.host or "127.0.0.1"),
        port=int(args.port or 11111),
        runtime_root=runtime_root,
        runtime_root_source=runtime_resolution.source,
    )
    if sum(bool(value) for value in (args.deal_json, args.execution_file, args.inbox_id)) > 1:
        print("--deal-json, --execution-file and --inbox-id are mutually exclusive")
        return 2
    if args.retry_failed and not (args.deal_json or args.inbox_id):
        print("--retry-failed requires --deal-json or --inbox-id replay")
        return 2
    if args.recover_skipped and (not args.inbox_id or args.deal_json or args.execution_file
                                 or args.retry_failed or args.reconcile_state or args.compensate_receipts
                                 or args.once):
        print("--recover-skipped requires only one --inbox-id source")
        return 2
    if args.expected_recovery_hash and not args.recover_skipped:
        print("--expected-recovery-hash requires --recover-skipped")
        return 2
    state_operation = bool(args.reconcile_state or args.compensate_receipts)
    if args.expected_payload_hash and not args.compensate_receipts:
        print("--expected-payload-hash is only supported with --compensate-receipts")
        return 2
    if args.deal_id and not state_operation:
        print("--deal-id is only supported with --reconcile-state or --compensate-receipts")
        return 2
    if args.account and not state_operation:
        print("--account is only supported with --reconcile-state or --compensate-receipts")
        return 2
    if args.apply and not state_operation:
        print("--apply is only supported with --reconcile-state or --compensate-receipts; use --mode apply for trade-event writes")
        return 2
    if args.dry_run and not state_operation:
        print("--dry-run is only supported with --reconcile-state or --compensate-receipts; use --mode dry-run for trade intake")
        return 2
    if args.apply and args.dry_run:
        print("--dry-run cannot be combined with --apply")
        return 2
    if args.reconcile_state and args.mode:
        print("--reconcile-state uses --apply/--dry-run; do not use --mode")
        return 2
    if args.reconcile_state and args.compensate_receipts:
        print("--reconcile-state cannot be combined with --compensate-receipts")
        return 2
    if args.compensate_receipts:
        forbidden = [
            name
            for name, enabled in (
                ("--mode", bool(args.mode)),
                ("--once", bool(args.once)),
                ("--deal-json", bool(args.deal_json)),
                ("--execution-file", bool(args.execution_file)),
                ("--inbox-id", bool(args.inbox_id)),
                ("--retry-failed", bool(args.retry_failed)),
                ("--state-path", args.state_path is not None),
                ("--audit-path", args.audit_path is not None),
                ("--status-path", args.status_path is not None),
                ("--host", args.host is not None),
                ("--port", args.port is not None),
            )
            if enabled
        ]
        if forbidden:
            print(
                "--compensate-receipts cannot be combined with "
                + ", ".join(forbidden)
            )
            return 2
        if not str(args.account or "").strip() or not args.deal_id:
            print("--compensate-receipts requires --account and at least one canonical --deal-id")
            return 2
        if (args.confirm or args.yes) and not args.apply:
            print("--confirm/--yes requires --apply for --compensate-receipts")
            return 2
        if args.apply and not (args.confirm or args.yes):
            print(
                "receipt compensation sends one real notification and writes "
                "durable audit evidence; use --apply with --confirm or --yes"
            )
            return 2
        if args.apply and not str(args.expected_payload_hash or "").strip():
            print(
                "receipt compensation apply requires --expected-payload-hash "
                "from the reviewed dry-run"
            )
            return 2
        try:
            _data_config, repo = open_position_ledger_from_runtime_config(
                base=runtime_root,
                cfg=cfg,
                data_config=args.data_config,
            )
            result = compensate_trade_intake_receipts(
                base=base,
                config=cfg,
                sources=sources,
                repo=repo,
                account=str(args.account),
                deal_ids=list(args.deal_id or []),
                apply_changes=bool(args.apply),
                expected_payload_hash=args.expected_payload_hash,
                reason=str(args.compensation_reason),
            )
        except (TypeError, ValueError) as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "status": "preflight_failed",
                        "error": f"{type(exc).__name__}: {exc}",
                        "dry_run": not bool(args.apply),
                        "write_applied": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        result["runtime_root"] = str(runtime_root)
        result["runtime_root_source"] = runtime_resolution.source
        result = attach_write_contract(
            result,
            dry_run=not bool(args.apply),
            write_applied=bool(result.get("write_applied")),
            rollback_hint=(
                "receipt compensation records suppress duplicate delivery; "
                "do not delete or replay a non-confirmed record"
            ),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if bool(result.get("ok")) else 2
    if args.reconcile_state:
        if args.apply:
            _data_config, repo = open_position_ledger_from_runtime_config(base=runtime_root, cfg=cfg, data_config=args.data_config)
        else:
            repo = open_trade_reconciliation_evidence_repo(resolve_position_ledger_sqlite_path(
                base=runtime_root, cfg=cfg, data_config=args.data_config,
            ))
        result = _reconcile_intake_sources(
            sources=sources,
            repo=repo,
            account=args.account,
            deal_ids=list(args.deal_id or []),
            apply_changes=bool(args.apply),
            runtime_root=runtime_root,
            runtime_root_source=runtime_resolution.source,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.once and not args.deal_json:
        _log(
            json.dumps(
                {
                    "ok": True,
                    "runtime_root": str(runtime_root),
                    "runtime_root_source": runtime_resolution.source,
                    "mode": intake_cfg["mode"],
                    "enabled": bool(intake_cfg["enabled"]),
                    "state_path": str(state_path),
                    "audit_path": str(audit_path),
                    "status_path": str(status_path),
                    "receipt": dict(intake_cfg["receipt"]),
                    "backfill": dict(intake_cfg["backfill"]),
                    "portfolio_management": dict(
                        cfg.get("portfolio_management") or {}
                    ),
                    "mapped_accounts": sorted(intake_cfg["account_mapping"].values()),
                    "sources": [_source_status_payload(source) for source in sources],
                },
                ensure_ascii=False,
            )
        )
        return 0

    if (args.execution_file or args.inbox_id) and args.mode is None:
        intake_cfg["mode"] = "dry-run"
    apply_changes = intake_cfg["mode"] == "apply"
    control = write_control(
        apply=apply_changes,
        confirm=bool(args.confirm),
        yes=bool(args.yes),
        high_risk=True,
    )
    if apply_changes and control["confirmation_required"]:
        print(
            "trade-intake apply mode writes trade_events, "
            "and may send receipts; use --confirm or --yes"
        )
        return 2
    if args.recover_skipped and apply_changes and (
        not str(args.actor or "").strip() or not args.writers_stopped
        or not str(args.expected_recovery_hash or "").strip()
    ):
        print("skipped recovery apply requires --actor, --writers-stopped and --expected-recovery-hash")
        return 2
    if args.execution_file:
        from src.application.trades.file_intake import run_execution_file
        if apply_changes:
            _data_config, repo = open_position_ledger_from_runtime_config(base=runtime_root, cfg=cfg, data_config=args.data_config)
        else:
            try:
                repo = open_option_execution_preview_repo(resolve_position_ledger_sqlite_path(
                    base=runtime_root, cfg=cfg, data_config=args.data_config))
            except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                print(json.dumps({"status": "unresolved", "reason": "ledger_preview_unavailable",
                                  "error": str(exc)}, ensure_ascii=False))
                return 2
        bindings = [
            {"broker_id": "futu", "external_account_id": physical, "environment": "REAL",
             "broker_account_id": f"futu:REAL:{physical}", "account_label": label}
            for physical, label in intake_cfg["account_mapping"].items()
        ]
        file_sources: dict[int, dict[str, Any]] = {}
        file_errors: dict[int, str] = {}
        def process_file_row(payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            index = payload["_trade_intake_file_evidence"]["line_number"]
            if index in file_errors:
                return {"status": "rejected", "reason": file_errors[index]}
            selected = file_sources[index]
            return _process_payload(
                payload, repo=repo, state_path=Path(selected["state_path"]),
                inbox_path=Path(selected["inbox_path"]), audit_path=Path(selected["audit_path"]),
                account_mapping=intake_cfg["account_mapping"],
                futu_account_ids=list(selected.get("futu_account_ids") or []),
                host=str(selected.get("host") or "127.0.0.1"), port=int(selected.get("port") or 11111),
                config=cfg, config_path=cfg_path, runtime_root=runtime_root, **kwargs,
            )
        def prepare_file_rows(payloads: list[dict[str, Any]]) -> None:
            if not apply_changes:
                repo.inference_pending_payloads = payloads
            for payload in payloads:
                index = payload["_trade_intake_file_evidence"]["line_number"]
                try:
                    selected = (sources[0] if payload.get("_trade_intake_file_errors") else
                        _select_source_for_payload(sources, payload=payload,
                            account_mapping=intake_cfg["account_mapping"], require_match=bool(apply_changes)))
                except ValueError as exc:
                    file_errors[index] = str(exc)
                    continue
                file_sources[index] = selected
                if not apply_changes:
                    continue
                key = "" if payload.get("_trade_intake_file_identity_unbound") else broker_deal_key_from_payload(
                    payload, account_mapping=intake_cfg["account_mapping"])
                enqueue_trade_payload(resolve_execution_inbox_path(repo, Path(selected["inbox_path"])),
                    payload=payload, source="file", broker_deal_key=key, repo=repo,
                    adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["file"])
        try:
            result = run_execution_file(args.execution_file, process_payload_fn=process_file_row,
                prepare_payloads_fn=prepare_file_rows, configured_accounts=bindings, dry_run=not apply_changes)
        except ValueError as exc:
            print(json.dumps({"status": "rejected", "reason": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    saved_inbox = None
    if args.inbox_id:
        ledger_path = resolve_position_ledger_sqlite_path(
            base=runtime_root, cfg=cfg, data_config=args.data_config,
        )
        try:
            inbox_paths = {
                resolve_execution_inbox_path(SimpleNamespace(db_path=ledger_path), item["inbox_path"])
                for item in sources
            }
        except ValueError as exc:
            print(str(exc))
            return 2
        matches = [(path, read_trade_payload(path, inbox_id=args.inbox_id, read_only=True))
                   for path in sorted(inbox_paths)]
        matches = [(path, saved) for path, saved in matches if saved is not None]
        if len(matches) != 1:
            print("saved Inbox entry must resolve to exactly one configured source")
            return 2
        saved_inbox_path, saved_inbox = matches[0]
        if args.recover_skipped and not apply_changes:
            try:
                selected = _select_source_for_payload(
                    sources, payload=saved_inbox["payload"],
                    account_mapping=intake_cfg["account_mapping"], require_match=True,
                )
                preview = _skipped_recovery_snapshot(
                    inbox_path=saved_inbox_path, inbox_id=args.inbox_id,
                    state_path=Path(selected["state_path"]), ledger_path=ledger_path,
                    account_mapping=dict(selected.get("account_mapping") or intake_cfg["account_mapping"]),
                )
            except (ValueError, OSError, sqlite3.DatabaseError) as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                return 2
            print(json.dumps({"ok": True, **preview}, ensure_ascii=False, indent=2))
            return 0
        saved_execution = saved_inbox["payload"].get("execution_input") or saved_inbox["payload"]
        if not apply_changes and (saved_execution.get("instrument_ref") or {}).get("asset_type") == "stock":
            from src.application.notification_delivery_adapter import notification_target_reference
            preview = dict(saved_inbox)
            receipt = dict(preview.get("receipt") or {})
            if isinstance(receipt.get("route"), dict):
                receipt["route"] = {**receipt["route"], "target": notification_target_reference(receipt["route"].get("target"))}
            preview["receipt"] = receipt
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0
    if args.deal_json or saved_inbox:
        payload = saved_inbox["payload"] if saved_inbox else json.loads(Path(args.deal_json).read_text(encoding="utf-8"))
        try:
            manual_source = _select_source_for_payload(
                sources,
                payload=payload,
                account_mapping=intake_cfg["account_mapping"],
                require_match=bool(apply_changes),
            )
        except ValueError as exc:
            print(str(exc))
            return 2
        manual_host = str(args.host or manual_source.get("host") or "127.0.0.1")
        manual_port = int(args.port or manual_source.get("port") or 11111)
        manual_account_mapping = dict(manual_source.get("account_mapping") or intake_cfg["account_mapping"])
        manual_futu_account_ids = list(manual_source.get("futu_account_ids") or intake_cfg["futu_account_ids"])
        manual_state_path = Path(manual_source.get("state_path") or state_path)
        manual_audit_path = Path(manual_source.get("audit_path") or audit_path)
        manual_status_path = Path(manual_source.get("status_path") or status_path)
        if apply_changes:
            _data_config, repo = open_position_ledger_from_runtime_config(base=runtime_root, cfg=cfg, data_config=args.data_config)
        else:
            try:
                repo = open_option_execution_preview_repo(resolve_position_ledger_sqlite_path(
                    base=runtime_root, cfg=cfg, data_config=args.data_config))
            except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                print(json.dumps({"status": "unresolved", "reason": "ledger_preview_unavailable",
                                  "error": str(exc)}, ensure_ascii=False))
                return 2
        with contextlib.redirect_stdout(sys.stderr), (
            with_sqlite_repo_writer_lock(repo) if args.recover_skipped and apply_changes
            else contextlib.nullcontext()
        ):
            if args.recover_skipped:
                try:
                    latest = _skipped_recovery_snapshot(
                        inbox_path=saved_inbox_path, inbox_id=args.inbox_id,
                        state_path=manual_state_path,
                        ledger_path=Path(getattr(repo, "db_path")),
                        account_mapping=manual_account_mapping,
                    )
                    if latest["recovery_hash"] != args.expected_recovery_hash:
                        raise ValueError("recovery preview hash changed; review a fresh preview")
                    if not resume_skipped_trade_payload(
                        saved_inbox_path, inbox_id=args.inbox_id, operator=args.actor,
                        economic_payload_hash=latest["economic_payload_hash"], repo=repo,
                    ):
                        raise ValueError("skipped Inbox source changed before reclaim")
                except (ValueError, OSError, sqlite3.DatabaseError) as exc:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                    return 2
            receipt_callback = _build_receipt_callback(
                base=base,
                cfg=cfg,
                receipt_config=intake_cfg["receipt"],
                repo=repo,
            )
            result = _process_payload(
                payload,
                repo=repo,
                state_path=manual_state_path,
                inbox_path=saved_inbox_path if saved_inbox else manual_source.get("inbox_path"),
                audit_path=manual_audit_path,
                account_mapping=manual_account_mapping,
                futu_account_ids=manual_futu_account_ids,
                apply_changes=apply_changes,
                host=manual_host,
                port=manual_port,
                config=cfg,
                config_path=cfg_path,
                runtime_root=runtime_root,
                on_result_fn=None if args.recover_skipped else receipt_callback,
                retry_failed_deal=bool(args.retry_failed or (args.inbox_id and not args.recover_skipped)),
                recover_skipped=bool(args.recover_skipped),
                source=str(saved_inbox["source"]) if saved_inbox else "manual",
                allow_external_lookup=bool(apply_changes and not args.inbox_id),
            )
        if saved_inbox and not apply_changes:
            result.update(inbox_id=saved_inbox["inbox_id"], delivery_purpose=saved_inbox["delivery_purpose"])
        if apply_changes:
            _write_listener_status(
                manual_status_path,
                status_base,
                status="once",
                stage="deal_json_processed",
                last_deal_result=_result_summary(result),
                last_receipt_result=_receipt_summary(result.get("receipt")),
            )
        result = attach_write_contract(
            result,
            dry_run=not apply_changes,
            write_applied=apply_changes and str(result.get("status") or "") == "applied",
            rollback_hint="void created trade events or restore option_positions SQLite from backup",
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return (0 if not args.recover_skipped or result.get("status") == "applied"
                or (result.get("action") in {"assignment", "exercise"}
                    and result.get("reason") in {"ledger_recorded", "lifecycle_already_written_v2"})
                else 2)

    _data_config, repo = open_position_ledger_from_runtime_config(base=runtime_root, cfg=cfg, data_config=args.data_config)
    receipt_callback = _build_receipt_callback(
        base=base,
        cfg=cfg,
        receipt_config=intake_cfg["receipt"],
        repo=repo,
    )

    if not bool(intake_cfg["enabled"]):
        for source in sources:
            _write_listener_status(
                source["status_path"],
                _status_base_for_source(
                    cfg_path=cfg_path,
                    intake_cfg=intake_cfg,
                    source=source,
                    runtime_root=runtime_root,
                    runtime_root_source=runtime_resolution.source,
                ),
                status="error",
                stage="config",
                last_error="trade_intake.enabled=false",
            )
        raise SystemExit("trade_intake.enabled=false; refusing to start listener")

    process_lock = threading.RLock()
    lifecycle_receipt_dispatcher: (
        LifecycleReceiptBatchDispatcher | None
    ) = None
    stop_event = _SignalSafeStopEvent()
    previous_sigterm = None
    installed_sigterm = False
    sigterm_handled = False

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        nonlocal sigterm_handled
        if not sigterm_handled:
            sigterm_handled = True
            stop_event.set()

    try:
        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True
    except ValueError:
        pass
    try:
        (
            lifecycle_receipt_dispatcher,
            lifecycle_dispatcher_status_fn,
        ) = _build_lifecycle_receipt_batch_dispatcher(
            repo=repo,
            base=base,
            cfg=cfg,
            intake_cfg=intake_cfg,
            apply_changes=apply_changes,
        )
        if lifecycle_receipt_dispatcher is not None:
            lifecycle_receipt_dispatcher.start()
        lifecycle_dispatcher_wakeup_fn = (
            getattr(lifecycle_receipt_dispatcher, "wakeup", None)
            if lifecycle_receipt_dispatcher is not None
            else None
        )
        if len(sources) == 1:
            rc = _run_listener_source_loop(
                source=sources[0],
                repo=repo,
                cfg=cfg,
                cfg_path=cfg_path,
                runtime_root=runtime_root,
                runtime_root_source=runtime_resolution.source,
                intake_cfg=intake_cfg,
                apply_changes=apply_changes,
                receipt_callback=receipt_callback,
                process_lock=process_lock,
                stop_event=stop_event,
                lifecycle_dispatcher_status_fn=(
                    lifecycle_dispatcher_status_fn
                ),
                lifecycle_dispatcher_wakeup_fn=(
                    lifecycle_dispatcher_wakeup_fn
                ),
            )
        else:
            rc = _coordinate_listener_sources(
                sources,
                stop_event=stop_event,
                run_source=lambda source, stop_event: _run_listener_source_loop(
                    source=source,
                    repo=repo,
                    cfg=cfg,
                    cfg_path=cfg_path,
                    runtime_root=runtime_root,
                    runtime_root_source=runtime_resolution.source,
                    intake_cfg=intake_cfg,
                    apply_changes=apply_changes,
                    receipt_callback=receipt_callback,
                    process_lock=process_lock,
                    stop_event=stop_event,
                    lifecycle_dispatcher_status_fn=(
                        lifecycle_dispatcher_status_fn
                    ),
                    lifecycle_dispatcher_wakeup_fn=(
                        lifecycle_dispatcher_wakeup_fn
                    ),
                ),
            )
        if rc == 0 and sigterm_handled:
            supervised_code = _SUPERVISED_SIGTERM_EXIT_CODE.get()
            if supervised_code is not None:
                return supervised_code
        return rc
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        if lifecycle_receipt_dispatcher is not None:
            lifecycle_receipt_dispatcher.close()


def _build_receipt_callback(
    *,
    base: Path,
    cfg: dict[str, Any],
    receipt_config: dict[str, Any],
    repo: Any,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def _callback(context: dict[str, Any]) -> dict[str, Any]:
        result = dict(context.get("result") or {})
        claimed_outbox_ids = _claimed_lifecycle_notification_outbox_ids(
            result
        )
        if claimed_outbox_ids:
            return _lifecycle_outbox_receipt_result(
                repo=repo,
                receipt_config=receipt_config,
                outbox_ids=claimed_outbox_ids,
            )

        if _lifecycle_notification_is_outbox_owned(context):
            status = str(result.get("status") or "").strip().lower()
            reason = str(result.get("reason") or "").strip().lower()
            missing_outbox_is_error = (
                status == "applied"
                or (status == "skipped" and reason != "duplicate_deal_id")
            )
            return {
                "enabled": bool(receipt_config.get("enabled", True)),
                "status": (
                    "failed"
                    if missing_outbox_is_error
                    else "skipped"
                ),
                "reason": (
                    "lifecycle_outbox_missing"
                    if missing_outbox_is_error
                    else (
                        "skipped_duplicate_lifecycle_outbox_owned"
                        if status == "skipped"
                        and reason == "duplicate_deal_id"
                        else "lifecycle_outbox_not_created"
                    )
                ),
                "delivery_confirmed": False,
                "message_id": None,
                "error_code": (
                    "LIFECYCLE_OUTBOX_MISSING"
                    if missing_outbox_is_error
                    else None
                ),
            }

        return send_trade_intake_receipt(
            base=base,
            config=cfg,
            receipt_config=receipt_config,
            apply_changes=bool(context.get("apply_changes")),
            state=(
                context.get("state")
                if isinstance(context.get("state"), dict)
                else {}
            ),
            deal=context.get("deal"),
            result=result,
            inbox_path=context.get("inbox_path"),
            inbox_id=context.get("inbox_id"),
            inbox_claim=context.get("inbox_claim"),
            payload=(
                context.get("effective_payload")
                if isinstance(context.get("effective_payload"), dict)
                else {}
            ),
        )

    return _callback


def _claimed_lifecycle_notification_outbox_ids(
    result: dict[str, Any],
) -> list[str]:
    outbox_ids: list[str] = []

    def _append(value: object) -> None:
        if not isinstance(value, dict):
            return
        outbox_id = str(value.get("notification_outbox_id") or "").strip()
        if outbox_id and outbox_id not in outbox_ids:
            outbox_ids.append(outbox_id)

    operations = result.get("operations")
    if isinstance(operations, list):
        for operation in operations:
            if isinstance(operation, dict):
                _append(operation.get("result"))

    diagnostics = result.get("diagnostics")
    if isinstance(diagnostics, dict):
        _append(diagnostics.get("ledger_result"))
        lifecycle_v2 = diagnostics.get("lifecycle_v2")
        if isinstance(lifecycle_v2, dict):
            _append(lifecycle_v2.get("ledger_result"))
    return outbox_ids


def _lifecycle_notification_is_outbox_owned(
    context: dict[str, Any],
) -> bool:
    result = (
        context.get("result")
        if isinstance(context.get("result"), dict)
        else {}
    )
    diagnostics = result.get("diagnostics")
    if (
        isinstance(diagnostics, dict)
        and str(diagnostics.get("notification_authority") or "").strip()
        == "lifecycle_outbox"
    ):
        return True
    deal = context.get("deal")
    position_effect = str(
        getattr(deal, "position_effect", "") or ""
    ).strip().lower()
    status = str(result.get("status") or "").strip().lower()
    return position_effect == "close" and status in {"applied", "skipped"}


def _lifecycle_outbox_receipt_result(
    *,
    repo: Any,
    receipt_config: dict[str, Any],
    outbox_ids: list[str],
) -> dict[str, Any]:
    getter = getattr(repo, "get_trade_lifecycle_notification", None)
    if not callable(getter):
        return {
            "enabled": bool(receipt_config.get("enabled", True)),
            "status": "failed",
            "reason": "lifecycle_outbox_readback_unavailable",
            "delivery_confirmed": False,
            "message_id": None,
            "error_code": "LIFECYCLE_OUTBOX_READBACK_UNAVAILABLE",
            "claimed_outbox_ids": list(outbox_ids),
        }

    rows: list[dict[str, Any]] = []
    missing_ids: list[str] = []
    try:
        for outbox_id in outbox_ids:
            row = getter(outbox_id)
            if (
                isinstance(row, dict)
                and str(row.get("outbox_id") or "").strip() == outbox_id
            ):
                rows.append(dict(row))
            else:
                missing_ids.append(outbox_id)
    except Exception as exc:
        return {
            "enabled": bool(receipt_config.get("enabled", True)),
            "status": "failed",
            "reason": "lifecycle_outbox_readback_failed",
            "delivery_confirmed": False,
            "message_id": None,
            "error_code": "LIFECYCLE_OUTBOX_READBACK_FAILED",
            "claimed_outbox_ids": list(outbox_ids),
            "send_message": f"{type(exc).__name__}: {exc}",
        }
    if missing_ids:
        return {
            "enabled": bool(receipt_config.get("enabled", True)),
            "status": "failed",
            "reason": "lifecycle_outbox_readback_missing",
            "delivery_confirmed": False,
            "message_id": None,
            "error_code": "LIFECYCLE_OUTBOX_READBACK_MISSING",
            "claimed_outbox_ids": list(outbox_ids),
            "missing_outbox_ids": missing_ids,
        }

    delivery_confirmed = all(
        str(row.get("status") or "").strip().lower() == "confirmed"
        for row in rows
    )
    message_id = (
        str(rows[0].get("provider_message_id") or "").strip() or None
        if len(rows) == 1
        else None
    )
    return {
        "enabled": bool(receipt_config.get("enabled", True)),
        "status": "outbox_managed",
        "reason": "transactional_outbox",
        "delivery_confirmed": delivery_confirmed,
        "message_id": message_id,
        "outbox_id": outbox_ids[0],
        "outbox_ids": list(outbox_ids),
        "outbox_readback_confirmed": True,
    }


def _build_lifecycle_receipt_batch_dispatcher(
    *,
    repo: Any,
    base: Path,
    cfg: dict[str, Any],
    intake_cfg: dict[str, Any],
    apply_changes: bool,
) -> tuple[
    LifecycleReceiptBatchDispatcher | None,
    Callable[[], dict[str, Any]],
]:
    scope = resolve_lifecycle_receipt_dispatch_scope(intake_cfg)
    allowed_accounts = list(scope["allowed_accounts"])
    if not apply_changes:
        status = lifecycle_receipt_dispatcher_status(
            status="disabled",
            reason="dry_run",
            allowed_accounts=allowed_accounts,
        )
        return None, lambda: dict(status)
    if not allowed_accounts:
        status = lifecycle_receipt_dispatcher_status(
            status="disabled",
            reason="receipt_disabled",
        )
        return None, lambda: dict(status)

    route = resolve_trade_lifecycle_notification_batch_route(
        config=cfg,
        base=base,
    )
    if not bool(route.get("route_available")):
        status = lifecycle_receipt_dispatcher_status(
            status="unavailable",
            reason="route_unavailable",
            allowed_accounts=allowed_accounts,
            route=route,
        )
        return None, lambda: dict(status)

    receipt_config = dict(scope["receipt_config"])
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=route,
        allowed_accounts=allowed_accounts,
        send_fn=lambda frozen_payload: (
            send_trade_lifecycle_outbox_payload(
                base=base,
                config=cfg,
                receipt_config=receipt_config,
                payload=frozen_payload,
            )
        ),
        poll_interval_sec=1.0,
        log_fn=_log,
        authorize_account=(None if route.get("provider") == "fanout" else
            lambda account: trade_receipt_delivery_is_current(base=base, config=cfg, account=account, route=route)),
    )
    return dispatcher, dispatcher.snapshot


def _select_source_for_payload(
    sources: list[dict[str, Any]],
    *,
    payload: dict[str, Any],
    account_mapping: dict[str, str],
    require_match: bool,
) -> dict[str, Any]:
    if not sources:
        return {}
    if len(sources) == 1:
        return sources[0]

    execution = payload.get("execution_input") if isinstance(payload.get("execution_input"), dict) else payload
    account_ref = execution.get("broker_account_ref") or {}
    futu_account_id = str(account_ref.get("external_account_id") or extract_primary_account_id(payload) or "")
    account = str(account_ref.get("account_label") or payload.get("account") or payload.get("internal_account") or "").strip().lower()
    mapped_account = str(account_mapping.get(futu_account_id) or "").strip().lower() if futu_account_id else ""
    if account and mapped_account and account != mapped_account:
        raise ValueError("deal-json payload account conflicts with futu_account_id mapping; pass a consistent payload or --host/--port")
    if not account and mapped_account:
        account = mapped_account

    matches: list[dict[str, Any]] = []
    for source in sources:
        source_account = str(source.get("account") or "").strip().lower()
        source_account_ids = {str(item or "").strip() for item in list(source.get("futu_account_ids") or [])}
        account_matches = bool(account and source_account and account == source_account)
        futu_account_matches = bool(futu_account_id and futu_account_id in source_account_ids)
        if account and futu_account_id:
            if account_matches and futu_account_matches:
                matches.append(source)
            continue
        if account_matches:
            matches.append(source)
            continue
        if futu_account_matches:
            matches.append(source)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("deal-json payload matches multiple trade-intake sources; pass --host/--port explicitly")
    if require_match:
        raise ValueError("deal-json apply mode with multiple trade-intake sources requires payload futu_account_id/account or explicit --host/--port")
    return sources[0]


def _legacy_override_sources(intake_cfg: dict[str, Any], *, host: str | None, port: int | None) -> list[dict[str, Any]]:
    state_path = Path(intake_cfg["state_path"])
    return [
        {
            "id": "legacy",
            "account": None,
            "enabled": bool(intake_cfg.get("enabled", True)),
            "mode": str(intake_cfg.get("mode") or "dry-run"),
            "host": str(host or "127.0.0.1"),
            "port": int(port or 11111),
            "state_path": intake_cfg["state_path"],
            "audit_path": intake_cfg["audit_path"],
            "status_path": intake_cfg["status_path"],
            "inbox_path": state_path.with_name("trade_intake_inbox.sqlite3"),
            "backfill_checkpoint_path": state_path.with_name(
                "trade_intake_backfill_checkpoint.json"
            ),
            "reconnect_sec": int(intake_cfg.get("reconnect_sec") or 5),
            "receipt": dict(intake_cfg.get("receipt") or {}),
            "backfill": dict(intake_cfg.get("backfill") or {}),
            "settlement_observation": dict(
                intake_cfg.get("settlement_observation") or {}
            ),
            "account_mapping": dict(intake_cfg.get("account_mapping") or {}),
            "futu_account_ids": list(intake_cfg.get("futu_account_ids") or []),
        }
    ]


def _resolve_source_paths(source: dict[str, Any], *, runtime_root: Path) -> dict[str, Any]:
    out = dict(source)
    for key in (
        "state_path",
        "audit_path",
        "status_path",
        "inbox_path",
        "backfill_checkpoint_path",
    ):
        path = out.get(key)
        resolved = path if isinstance(path, Path) else Path(str(path or ""))
        if not resolved.is_absolute():
            resolved = (runtime_root / resolved).resolve()
        out[key] = resolved
    return out


def _reconcile_source_completion(
    *, source: dict[str, Any], repo: Any, deal_ids: list[str] | None = None,
    apply_changes: bool,
) -> dict[str, Any]:
    """Close Inbox first, then conditionally update source state; never replay a trade."""
    state_path = Path(source["state_path"])
    inbox_path = resolve_execution_inbox_path(
        repo, source.get("inbox_path") or state_path.with_name("trade_intake_inbox.sqlite3"),
    )
    mapping = dict(source.get("account_mapping") or {})
    deferred: list[dict[str, str]] = []
    inbox_updated = 0

    def settle_inbox(state, proposed, actions):
        nonlocal inbox_updated
        allowed = []
        cached_ledger_events: list[dict[str, Any]] | None = None

        def _ledger_events() -> list[dict[str, Any]]:
            nonlocal cached_ledger_events
            if cached_ledger_events is None:
                cached_ledger_events = repo.list_trade_events()
            return cached_ledger_events

        for action in actions:
            if not action.get("write_state"):
                continue
            key = str(action["deal_id"])
            original = (state.get(action["from_bucket"]) or {}).get(key) or {}
            if action["reason"] == "not_option_deal":
                allowed.append(key)
                continue
            source_deal_id = str(original.get("source_deal_id") or "")
            identity_key = key
            if not key.startswith(("futu:", "execution:")):
                identity_key = str(action.get("source_key") or "")
                physical = str(original.get("futu_account_id") or "")
                account = str(original.get("account") or "")
                if (not physical or mapping.get(physical) != account
                        or identity_key != f"futu:{account}:{physical}:{key}"):
                    deferred.append({"deal_id": key, "reason": "source_identity_unproven"})
                    continue
            lookup_keys = [key, identity_key]
            if not source_deal_id and identity_key.startswith("futu:") and len(identity_key.split(":")) == 4:
                source_deal_id = identity_key.split(":")[-1]
            if identity_key.startswith("futu:") and len(identity_key.split(":")) == 4:
                _, account, physical, legacy_id = identity_key.split(":")
                if mapping.get(physical) == account:
                    # The existing legacy key contract denotes REAL Futu deals.
                    lookup_keys.append(broker_deal_key_from_payload({
                        "deal_id": legacy_id, "futu_account_id": physical,
                        "environment": "REAL", "external_id_namespace": "futu.deal",
                    }, account_mapping=mapping))
            rows = read_trade_payloads_for_reconciliation(
                inbox_path, deal_ids=[*lookup_keys, source_deal_id],
            )
            matches = []
            reason = None
            row_evidence_error = False
            for row in rows:
                try:
                    payload = row["payload"]
                    execution = payload.get("execution_input") or payload
                    physical = str((execution.get("broker_account_ref") or {}).get("external_account_id")
                                   or extract_primary_account_id(payload) or "")
                    if physical and physical not in mapping:
                        # A shared Inbox can contain the other configured account's same deal ID.
                        if row.get("broker_deal_key") in lookup_keys:
                            reason = "inbox_account_mapping_unproven"
                            break
                        continue
                    deal = normalize_trade_deal(
                        payload, futu_account_mapping=mapping, allow_opend_refresh=False,
                    )
                    if not physical or not deal.internal_account:
                        reason = "inbox_identity_unproven"
                        break
                    if identity_key not in {broker_deal_key(deal), broker_external_event_key(deal)}:
                        if row.get("broker_deal_key") in lookup_keys:
                            reason = "inbox_identity_conflict"
                            break
                        continue
                    if (deal.internal_account != original.get("account")
                            or (source.get("account") and deal.internal_account != source["account"])):
                        reason = "inbox_account_conflict"
                        break
                    if row.get("_reconciliation_evidence_error"):
                        reason = row["_reconciliation_evidence_error"]
                        break
                    if (row.get("identity_status") != "bound" or row["status"] not in {"pending", "handled"}
                            or (row.get("claim_id") and int(row.get("claim_until_ms") or 0) > int(time.time() * 1000))):
                        reason = "inbox_claim_or_review_pending"
                        break
                    completed_events: list[dict[str, Any]] | None = None
                    if action["reason"] == "ledger_event_already_recorded":
                        completed_events = completed_ledger_execution_events(_ledger_events(), deal)
                        proven = bool(completed_events)
                    else:
                        proven = reconciled_source_matches_deal(action, deal)
                    if not proven:
                        reason = "inbox_economic_evidence_unproven"
                        break
                    matches.append((row, deal, completed_events))
                except Exception as exc:
                    row_evidence_error = True
                    deferred.append({"deal_id": key, "reason": "inbox_row_evidence_error",
                                     "error": f"{type(exc).__name__}: {exc}"})
                    continue
            if reason:
                deferred.append({"deal_id": key, "reason": reason})
                continue
            # The repo lock prevents new economic claims while each Inbox observation is checked.
            try:
                if apply_changes:
                    for row, deal, completed_events in matches:
                        result = {
                            "status": "applied", "reason": action["reason"],
                            "account": deal.internal_account, "deal_id": deal.deal_id,
                            "action": action.get("execution_action") or action.get("lifecycle_decision_type") or action.get("ledger_event_type") or "assigned_stock_sale",
                            "diagnostics": {"reconciled_source_key": broker_deal_key(deal), **{
                                name: action[name] for name in ("lifecycle_case_id", "terminal_event_ids", "lifecycle_terminal_types",
                                    "source_payload_hash", "ledger_event_id", "assigned_stock_event_id")
                                if name in action
                            }},
                        }
                        if action["reason"] == "ledger_event_already_recorded":
                            complete = (
                                completed_events
                                if completed_events is not None
                                else completed_ledger_execution_events(_ledger_events(), deal)
                            )
                            # Reconciliation proof must survive order metadata enrichment.
                            # Identity/quantity live on the operation; mutable source evidence
                            # is revalidated above rather than frozen into this retry result.
                            result["operations"] = [
                                {key: value for key, value in op.to_payload().items() if key != "result"}
                                for op in recorded_trade_operations(complete)
                            ]
                        inbox_updated += int(settle_reconciled_trade_payload(
                            inbox_path, observed=row, result=result,
                        ))
            except TradePayloadClaimLost:
                deferred.append({"deal_id": key, "reason": "inbox_observation_changed"})
                continue
            if not row_evidence_error:
                allowed.append(key)
        return allowed

    # Serializes evidence, Inbox settlement and state write against every economic writer.
    with with_sqlite_repo_writer_lock(repo) if apply_changes else contextlib.nullcontext():
        result = reconcile_trade_intake_state(
            state_path=state_path, audit_path=source.get("audit_path"), repo=repo,
            deal_ids=deal_ids, apply_changes=apply_changes, before_state_update=settle_inbox,
        )
    result.update(inbox_updated_count=inbox_updated, deferred=deferred)
    return result


def _reconcile_intake_sources(
    *,
    sources: list[dict[str, Any]],
    repo: Any,
    account: str | None,
    deal_ids: list[str],
    apply_changes: bool,
    runtime_root: Path,
    runtime_root_source: str,
) -> dict[str, Any]:
    requested_account = str(account or "").strip().lower()
    selected = [
        source
        for source in sources
        if not requested_account
        or str(source.get("account") or "").strip().lower() == requested_account
    ]
    if requested_account and not selected:
        configured = sorted(
            {
                str(source.get("account") or "").strip().lower()
                for source in sources
                if str(source.get("account") or "").strip()
            }
        )
        raise SystemExit(
            f"unknown trade-intake account={requested_account}; configured={','.join(configured) or '-'}"
        )
    if not selected:
        raise SystemExit("no configured trade-intake sources to reconcile")

    results: list[dict[str, Any]] = []
    for source in selected:
        state_path = Path(source["state_path"])
        audit_path = Path(source["audit_path"])
        item = _reconcile_source_completion(
            source=source, repo=repo,
            deal_ids=list(deal_ids),
            apply_changes=apply_changes,
        )
        item.update(
            {
                "source_id": source.get("id"),
                "account": source.get("account"),
                "state_path": str(state_path),
                "audit_path": str(audit_path),
            }
        )
        results.append(item)

    backup_paths = [
        str(item.get("backup_path"))
        for item in results
        if str(item.get("backup_path") or "").strip()
    ]
    out = {
        "runtime_root": str(runtime_root),
        "runtime_root_source": str(runtime_root_source),
        "account": requested_account or None,
        "source_count": len(results),
        "planned_count": sum(int(item.get("planned_count") or 0) for item in results),
        "applied_count": sum(int(item.get("applied_count") or 0) for item in results),
        "inbox_updated_count": sum(int(item.get("inbox_updated_count") or 0) for item in results),
        "sources": results,
        "backup_paths": backup_paths,
    }
    return attach_write_contract(
        out,
        dry_run=not apply_changes,
        write_applied=apply_changes and (int(out["applied_count"]) > 0 or int(out["inbox_updated_count"]) > 0),
        backup_path=backup_paths[0] if len(backup_paths) == 1 else None,
        rollback_hint=(
            "retry reconciliation against current evidence to complete pending source updates; "
            "restoring source state backups does not undo Inbox completion or receipt suppression"
        ),
    )


def _source_status_payload(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": source.get("id"),
        "account": source.get("account"),
        "enabled": bool(source.get("enabled", True)),
        "host": source.get("host"),
        "port": source.get("port"),
        "state_path": str(source.get("state_path")),
        "audit_path": str(source.get("audit_path")),
        "status_path": str(source.get("status_path")),
        "inbox_path": str(source.get("inbox_path")),
        "backfill_checkpoint_path": str(source.get("backfill_checkpoint_path")),
        "mapped_accounts": sorted(dict(source.get("account_mapping") or {}).values()),
        "futu_account_ids": list(source.get("futu_account_ids") or []),
        "combo_reconciliation_mode": str(
            source.get("combo_reconciliation_mode") or "off"
        ),
        "settlement_observation": dict(
            source.get("settlement_observation") or {}
        ),
    }


def _status_base_for_source(
    *,
    cfg_path: Path,
    intake_cfg: dict[str, Any],
    source: dict[str, Any],
    runtime_root: Path,
    runtime_root_source: str,
) -> dict[str, Any]:
    source_cfg = dict(intake_cfg)
    source_state_path = Path(source["state_path"])
    inbox_path = source.get("inbox_path") or source_state_path.with_name(
        "trade_intake_inbox.sqlite3"
    )
    backfill_checkpoint_path = source.get(
        "backfill_checkpoint_path"
    ) or source_state_path.with_name("trade_intake_backfill_checkpoint.json")
    source_cfg["account_mapping"] = dict(source.get("account_mapping") or {})
    source_cfg["futu_account_ids"] = list(source.get("futu_account_ids") or [])
    source_cfg["receipt"] = dict(source.get("receipt") or intake_cfg.get("receipt") or {})
    source_cfg["backfill"] = dict(source.get("backfill") or intake_cfg.get("backfill") or {})
    source_cfg["settlement_observation"] = dict(
        source.get("settlement_observation")
        or intake_cfg.get("settlement_observation")
        or {}
    )
    out = _status_base_payload(
        cfg_path=cfg_path,
        intake_cfg=source_cfg,
        state_path=source["state_path"],
        audit_path=source["audit_path"],
        status_path=source["status_path"],
        host=str(source.get("host") or "127.0.0.1"),
        port=int(source.get("port") or 11111),
        runtime_root=runtime_root,
        runtime_root_source=runtime_root_source,
    )
    out["source_id"] = source.get("id")
    out["combo_reconciliation_mode"] = str(
        source.get("combo_reconciliation_mode") or "off"
    )
    out["inbox_path"] = str(inbox_path)
    out["backfill_checkpoint_path"] = str(
        backfill_checkpoint_path
    )
    out["inbox"] = trade_inbox_summary(inbox_path)
    if source.get("account"):
        out["account"] = source.get("account")
    return out


def _run_listener_source_loop(
    *,
    source: dict[str, Any],
    repo: Any,
    cfg: dict[str, Any],
    cfg_path: Path,
    runtime_root: Path,
    runtime_root_source: str,
    intake_cfg: dict[str, Any],
    apply_changes: bool,
    receipt_callback: Callable[[dict[str, Any]], dict[str, Any]],
    process_lock: threading.RLock,
    stop_event: threading.Event | None = None,
    lifecycle_dispatcher_status_fn: (
        Callable[[], dict[str, Any]] | None
    ) = None,
    lifecycle_dispatcher_wakeup_fn: Callable[[], None] | None = None,
) -> int:
    state_path = source["state_path"]
    audit_path = source["audit_path"]
    status_path = source["status_path"]
    inbox_path = source.get("inbox_path") or Path(state_path).with_name(
        "trade_intake_inbox.sqlite3"
    )
    if apply_changes:
        inbox_path = resolve_execution_inbox_path(repo, inbox_path)
    source = {**source, "inbox_path": inbox_path}
    backfill_checkpoint_path = source.get(
        "backfill_checkpoint_path"
    ) or Path(state_path).with_name("trade_intake_backfill_checkpoint.json")
    host = str(source.get("host") or "127.0.0.1")
    port = int(source.get("port") or 11111)
    account_mapping = dict(source.get("account_mapping") or {})
    futu_account_ids = list(source.get("futu_account_ids") or [])
    settlement_observation = source.get("settlement_observation")
    settlement_observation_enabled = (
        bool(settlement_observation.get("enabled", True))
        if isinstance(settlement_observation, dict)
        else True
    )
    status_state = _status_base_for_source(
        cfg_path=cfg_path,
        intake_cfg=intake_cfg,
        source=source,
        runtime_root=runtime_root,
        runtime_root_source=runtime_root_source,
    )
    status_state["execution_inbox_path"] = str(inbox_path)
    inbox_summary_cache: dict[str, Any] = {}
    lifecycle_delivery_snapshot_cache: dict[str, Any] = {}

    inbox_wakeup = threading.Event()
    fee_target_queue: queue.SimpleQueue[_QueuedFeeTarget] = queue.SimpleQueue()
    try:
        previous_status = json.loads(Path(status_path).read_text(encoding="utf-8"))
        status_state["fee_recovery_cursors"] = dict(previous_status.get("fee_recovery_cursors") or {})
    except (OSError, ValueError, AttributeError):
        pass
    last_fee_recovery_monotonic = None

    def _enqueue_fee_target(target: tuple[str, str, str, str]) -> None:
        fee_target_queue.put(_QueuedFeeTarget(target, fee_clock_sample()))

    def current_inbox_summary() -> dict[str, Any]:
        return _cached_trade_inbox_summary(
            inbox_path,
            cache=inbox_summary_cache,
        )

    status_state["inbox"] = current_inbox_summary()
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account=str(source.get("account") or ""),
        dispatcher_status_fn=lifecycle_dispatcher_status_fn,
        snapshot_cache=lifecycle_delivery_snapshot_cache,
    )
    stop = stop_event or threading.Event()
    quote_route = project_market_quote_route_offline(cfg) if settlement_observation_enabled else None
    quote_dependency_error = (
        None
        if (quote_route is None or quote_route.ok)
        else "; ".join(quote_route.errors)
        or f"canonical Futu quote route is {quote_route.status}"
    )
    settlement_trade_history_port = None
    settlement_portfolio_port = None
    settlement_quote_port = None
    settlement_quote_session = None
    settlement_collector = None
    checkpoint_seal_pending = True
    checkpoint_reason = "process_startup"

    def _settlement_seal_sink(payload: dict[str, Any]) -> None:
        append_trade_intake_audit(audit_path, payload, durable=True)

    def _persist_checkpoint_if_pending() -> None:
        nonlocal checkpoint_reason
        nonlocal checkpoint_seal_pending
        if not checkpoint_seal_pending:
            return
        try:
            append_lifecycle_attempt_checkpoint_seal(
                audit_path,
                repo,
                account=str(source.get("account") or ""),
                source_id=str(source.get("id") or source.get("account") or ""),
                completed_at_ms=max(1, int(time.time() * 1000)),
                reason=checkpoint_reason,
            )
        except Exception:
            checkpoint_reason = "prior_seal_persist_failed"
            raise
        checkpoint_seal_pending = False

    def _open_settlement_quote_session() -> Any:
        nonlocal settlement_quote_session
        if settlement_quote_session is not None:
            return settlement_quote_session
        if settlement_quote_port is None or quote_route is None or not quote_route.ok:
            return None
        opened = settlement_quote_port.open_session(
            quote_route,
            chain_cache=False,
        )
        settlement_quote_session = opened
        return settlement_quote_session

    def _close_resource_best_effort(label: str, resource: Any) -> None:
        if resource is None:
            return
        try:
            resource.close()
        except Exception as exc:
            _log(
                f"[WARN] listener cleanup failed source={source.get('id')} "
                f"resource={label} error={type(exc).__name__}: {exc}"
            )

    def _close_settlement_gateways() -> None:
        nonlocal settlement_trade_history_port
        nonlocal settlement_portfolio_port
        nonlocal settlement_quote_port
        nonlocal settlement_quote_session
        nonlocal settlement_collector
        trade_history_port = settlement_trade_history_port
        settlement_trade_history_port = None
        portfolio_port = settlement_portfolio_port
        settlement_portfolio_port = None
        quote_session = settlement_quote_session
        settlement_quote_session = None
        settlement_quote_port = None
        settlement_collector = None
        _close_resource_best_effort("settlement_trade_history_port", trade_history_port)
        _close_resource_best_effort("settlement_portfolio_port", portfolio_port)
        _close_resource_best_effort("settlement_quote_session", quote_session)

    def _ensure_settlement_gateways() -> None:
        nonlocal settlement_trade_history_port
        nonlocal settlement_portfolio_port
        nonlocal settlement_quote_port
        nonlocal settlement_quote_session
        nonlocal quote_dependency_error
        _persist_checkpoint_if_pending()
        if settlement_trade_history_port is not None:
            return
        try:
            settlement_trade_history_port, settlement_portfolio_port = open_broker_settlement_ports(
                cfg,
                account=str(source.get("account") or "") or None,
                broker_id="futu",
                route_binding={"host": host, "port": port},
                eager_receipt_gateway=True,
            )
            if quote_route is not None and quote_route.ok:
                try:
                    settlement_quote_port = require_market_quote_port(cfg)
                except PluginUnavailableError as exc:
                    quote_dependency_error = str(exc)
                    settlement_quote_port = None
                    settlement_quote_session = None
        except BaseException:
            _close_settlement_gateways()
            raise

    def _settlement_collector_factory():
        nonlocal settlement_collector
        _ensure_settlement_gateways()
        if settlement_collector is None:
            settlement_collector = build_settlement_observation_collector(
                repo=repo,
                trade_history_port=settlement_trade_history_port,
                portfolio_port=settlement_portfolio_port,
                quote_port=settlement_quote_port,
                quote_session=settlement_quote_session,
                quote_session_opener=(
                    _open_settlement_quote_session
                    if (settlement_quote_port is not None and quote_route is not None and quote_route.ok)
                    else None
                ),
                quote_dependency_error=quote_dependency_error,
                futu_account_ids=list(
                    source.get("futu_account_ids") or []
                ),
                trd_env="REAL",
                now_ms_fn=lambda: int(time.time() * 1000),
                source_id=str(source.get("id") or "settlement"),
            )
        return settlement_collector
    settlement_process_metrics = {
        "collector_attempt_count": 0,
        "semantic_admission_count": 0,
        "semantic_duplicate_count": 0,
    }

    def _process_payload_with_lifecycle_runtime(
        payload: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        preparation_error = None
        if apply_changes:
            try:
                _persist_checkpoint_if_pending()
                if settlement_observation_enabled:
                    _ensure_settlement_gateways()
            except CALLER_CONTROL_EXCEPTIONS:
                raise
            except Exception as exc:
                preparation_error = {
                    "status": "needs_review",
                    "reason_codes": ["settlement_gateway_unavailable" if not checkpoint_seal_pending
                                     else "checkpoint_seal_pending"],
                    "error": f"{type(exc).__name__}: {exc}",
                }
                status_state["last_lifecycle_intake_error"] = {
                    **preparation_error, "deal_id": payload_deal_id(payload),
                }
        result = _process_payload(
            payload,
            **kwargs,
        )
        if preparation_error is not None:
            result["lifecycle_timing"] = preparation_error
            return result
        if not apply_changes or not settlement_observation_enabled:
            return result
        try:
            timing = ensure_lifecycle_timing_after_intake(
                repo,
                payload=payload,
                result=result,
                quote_port=settlement_quote_port,
                quote_session=settlement_quote_session,
                quote_session_opener=(
                    _open_settlement_quote_session
                    if (settlement_quote_port is not None and quote_route is not None and quote_route.ok)
                    else None
                ),
                quote_dependency_error=quote_dependency_error,
                now_ms=int(time.time() * 1000),
                apply_changes=True,
                wheel_start_enabled=bool(
                    resolve_wheel_config(
                        cfg,
                        str(source.get("account") or ""),
                    ).get("enabled_for_new_lifecycle")
                ),
            )
            if timing is not None:
                result["lifecycle_timing"] = timing
        except CALLER_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            result["lifecycle_timing"] = {
                "status": "needs_review",
                "reason_codes": [
                    "lifecycle_timing_runtime_error"
                ],
                "error": f"{type(exc).__name__}: {exc}",
            }
        return result

    def _process_inbox_payload(
        payload: dict[str, Any],
        *,
        inbox_id: str,
        intake_source: str,
    ) -> dict[str, Any]:
        with process_lock:
            result = _process_payload_with_lifecycle_runtime(
                payload,
                repo=repo,
                state_path=state_path,
                inbox_path=Path(inbox_path),
                audit_path=audit_path,
                account_mapping=account_mapping,
                futu_account_ids=futu_account_ids,
                apply_changes=apply_changes,
                host=host,
                port=port,
                config=cfg,
                config_path=cfg_path,
                runtime_root=runtime_root,
                on_result_fn=receipt_callback,
                source=intake_source,
            )
        if apply_changes:
            if lifecycle_dispatcher_wakeup_fn is not None:
                lifecycle_dispatcher_wakeup_fn()
            fee_target = _durable_fee_target(
                payload=payload,
                result=result,
                state=(load_trade_intake_state(state_path)
                       if str(result.get("status") or "").strip().lower() != "applied"
                       and fee_target_from_trusted_payload(payload) is not None else {}),
                account_mapping=account_mapping,
            )
            if fee_target is not None:
                _enqueue_fee_target(fee_target)
        return result

    def _on_deal(payload: dict[str, Any]) -> None:
        push_received_at = utc_now()
        try:
            if not payload.get("_trade_intake_source_identity_errors"):
                payload = _bind_push_payload_to_source(
                    payload, source=source, received_at_utc=push_received_at,
                )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            append_trade_intake_audit(
                audit_path,
                {
                    "phase": "push_source_identity_rejected",
                    "source": "push",
                    "source_id": source.get("id"),
                    "account": source.get("account"),
                    "opend_process": "FutuOpenD",
                    "opend_host": host,
                    "opend_port": port,
                    "received_at_utc": push_received_at,
                    "deal_id": payload_deal_id(payload) or None,
                    "error": error,
                    "payload": payload,
                },
            )
            status_state.update(
                {
                    "last_error": error,
                    "last_error_at": utc_now(),
                    "last_push_received_utc": push_received_at,
                    "last_push_deal_id": payload_deal_id(payload) or None,
                }
            )
            _write_listener_status(
                status_path,
                status_state,
                status="listening",
                stage="push_source_identity_rejected",
            )
            _log(
                f"[WARN] trade push rejected before inbox source={source.get('id')} "
                f"deal_id={payload_deal_id(payload) or '-'} error={error}"
            )
            return
        inbox_id = None
        try:
            canonical_deal_key = ("" if payload.get("_trade_intake_source_identity_errors") else
                                  broker_deal_key_from_payload(payload, account_mapping=account_mapping))
            inbox_id = enqueue_trade_payload(
                inbox_path,
                payload=payload,
                source="push",
                broker_deal_key=canonical_deal_key,
                repo=repo,
                adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["push"],
            )
            if not canonical_deal_key:
                append_trade_intake_audit(
                    audit_path,
                    {
                        "phase": "push_identity_needs_review",
                        "source": "push",
                        "source_id": source.get("id"),
                        "account": source.get("account"),
                        "opend_process": "FutuOpenD",
                        "opend_host": host,
                        "opend_port": port,
                        "received_at_utc": push_received_at,
                        "deal_id": payload_deal_id(payload) or None,
                        "inbox_id": inbox_id,
                        "reason": "canonical_broker_identity_missing",
                    },
                )
                status_state.update(
                    {
                        "last_push_received_utc": push_received_at,
                        "last_push_deal_id": payload_deal_id(payload) or None,
                        "inbox": current_inbox_summary(),
                    }
                )
                _write_listener_status(
                    status_path,
                    status_state,
                    status="listening",
                    stage="push_identity_needs_review",
                )
                _log(
                    f"[WARN] TRADE_INTAKE_IDENTITY_REVIEW_REQUIRED inbox_id={inbox_id} "
                    "reason=canonical_broker_identity_missing retryable=false "
                    "next_action=verify_broker_identity_before_replay"
                )
                return
            inbox_wakeup.set()
            status_state.update({"last_push_received_utc": push_received_at,
                                 "last_push_deal_id": payload_deal_id(payload) or None})
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            status_state.update(last_error=error, last_error_at=utc_now(),
                                last_push_received_utc=push_received_at,
                                last_push_deal_id=payload_deal_id(payload) or None)
            try:
                append_trade_intake_audit(audit_path, {
                    "phase": "push_enqueue_failed", "source": "push",
                    "source_id": source.get("id"), "account": source.get("account"),
                    "deal_id": payload_deal_id(payload) or None, "inbox_id": inbox_id,
                    "received_at_utc": push_received_at, "error": error,
                })
            except Exception as audit_exc:
                _log(f"[WARN] trade push failure audit unavailable: {audit_exc}")
            try:
                _write_listener_status(status_path, status_state, status="listening",
                                       stage="push_enqueue_failed")
            except Exception as status_exc:
                _log(f"[WARN] trade push failure status unavailable: {status_exc}")
            _log(f"[WARN] trade push enqueue failed source={source.get('id')} "
                 f"deal_id={payload_deal_id(payload) or '-'} error={error}")
            return

    # ponytail: probe one distinct order per account per 30s; batch if measured push volume outgrows this.
    order_hints: dict[str, dict[str, None]] = {}
    order_hints_lock = threading.Lock()
    order_probe_attempts: dict[str, float] = {}

    def _on_order_hint(hint: dict[str, str]) -> None:
        physical = str(hint.get("futu_account_id") or "")
        market = str(hint.get("market") or "").upper()
        generated = cfg.get("_generated")
        configured_market = str(
            (generated.get("market") if isinstance(generated, dict) else None)
            or cfg.get("market") or ""
        ).upper()
        if (physical not in futu_account_ids or physical not in account_mapping
                or hint.get("environment") != "REAL"
                or (configured_market and market != configured_market)):
            return
        order_id = str(hint.get("order_id") or "").strip()
        if order_id:
            with order_hints_lock:
                order_hints.setdefault(physical, {})[order_id] = None

    listener = None
    history_client = None

    def _close_all_listener_resources() -> None:
        nonlocal listener, history_client
        current_listener = listener
        listener = None
        current_history_client = history_client
        history_client = None
        _close_resource_best_effort("listener", current_listener)
        _close_resource_best_effort("history_client", current_history_client)
        _close_settlement_gateways()

    try:
        listener = open_broker_trade_push_port(
            cfg,
            account=str(source.get("account") or "") or None,
            broker_id="futu",
            route_binding={"host": host, "port": port},
            on_deal=_on_deal,
            on_order_hint=_on_order_hint,
        )
        history_client = open_broker_trade_history_port(
            cfg,
            account=str(source.get("account") or "") or None,
            broker_id="futu",
            route_binding={"host": host, "port": port},
        )
    except BaseException:
        _close_all_listener_resources()
        raise
    restart_count = 0
    last_backfill_monotonic: float | None = None
    last_history_activity: float | None = None
    last_heartbeat_monotonic: float | None = None
    last_inbox_retry_monotonic: float | None = None
    last_lifecycle_due_monotonic: float | None = None
    backfill_cfg = dict(source.get("backfill") or intake_cfg.get("backfill") or {})
    reconnect_floor_sec = max(1, int(source.get("reconnect_sec") or intake_cfg.get("reconnect_sec") or 5))
    reconnect_delay_sec = reconnect_floor_sec
    last_local_recovery_monotonic = None
    attribution_operation_cursor = ""

    def _recover_local_intake_if_due() -> None:
        nonlocal last_local_recovery_monotonic, attribution_operation_cursor
        now = time.monotonic()
        if (not apply_changes or stop.is_set() or (last_local_recovery_monotonic is not None
                and now - last_local_recovery_monotonic < 60)):
            return
        last_local_recovery_monotonic = now
        try:
            with process_lock:
                status_state["last_intake_state_reconciliation"] = _reconcile_source_completion(
                    source=source, repo=repo, apply_changes=True,
                )
            status_state.pop("last_intake_state_reconciliation_error", None)
            status_state["inbox"] = current_inbox_summary()
        except Exception as exc:
            status_state["last_intake_state_reconciliation_error"] = f"{type(exc).__name__}: {exc}"
        try:
            with process_lock:
                status_state["receipt_recovery"] = recover_trade_intake_receipts(
                    repo=repo, source=source, receipt_callback=receipt_callback, stop_event=stop)
        except Exception as exc:
            status_state["receipt_recovery"] = {"error": f"{type(exc).__name__}: {exc}"}
        if not stop.is_set():
            try:
                from src.application.bot.control.attribution_operations import recover_attribution_operations
                from src.application.bot.control.operation_store import InboundOperationStore
                recovered = recover_attribution_operations(
                    config_key=None, config_path=str(cfg_path), store=InboundOperationStore(),
                    stop_event=stop, cursor=attribution_operation_cursor)
                attribution_operation_cursor = recovered["next_cursor"]
                status_state["attribution_operation_recovery"] = recovered
            except Exception as exc:
                status_state["attribution_operation_recovery"] = {"error": f"{type(exc).__name__}: {exc}"}
        if not stop.is_set():
            from src.application.trades.attribution import reconcile_trade_attribution_source
            cursors = status_state.setdefault("attribution_cursors", {})
            try:
                status_state["attribution_recovery"] = reconcile_trade_attribution_source(
                    repo, config=cfg, accounts=sorted(set(account_mapping.values())),
                    runtime_root=runtime_root, inbox_path=inbox_path,
                    cursors=cursors, stop_event=stop)
            except Exception as exc:
                status_state["attribution_recovery"] = {"error": f"{type(exc).__name__}: {exc}"}
        _write_listener_status(status_path, status_state, status=str(status_state.get("status") or "starting"),
                               stage="receipt_recovery")

    while not stop.is_set():
        try:
            if restart_count == 0:
                # Publish this generation before synchronous startup recovery can block.
                _write_listener_status(status_path, status_state, status="starting", stage="listener_boot",
                                       restart_count=restart_count, listener_connection_state="starting")
            _recover_local_intake_if_due()
            _write_listener_status(status_path, status_state, status="starting", stage="listener_start", restart_count=restart_count,
                                   listener_connection_state="starting")
            listener.start(cancel_event=stop, on_wait=_recover_local_intake_if_due)
            _log(f"[OK] auto trade intake listener started source={source.get('id')} {host}:{port}")
            if status_state.get("last_error"):
                status_state["recovered_at"] = utc_now()
            status_state.pop("last_error", None)
            _write_listener_status(status_path, status_state, status="listening", stage="listener_started", restart_count=restart_count)
            if bool(backfill_cfg.get("enabled", True)) and not bool(backfill_cfg.get("startup_check", True)) and last_backfill_monotonic is None:
                last_backfill_monotonic = time.monotonic()
            while not stop.is_set():
                _recover_local_intake_if_due()
                listener.check_health()
                if status_state.get("listener_connection_state") != "ready":
                    _write_listener_status(status_path, status_state, status="listening", stage="listener_health_confirmed",
                                           restart_count=restart_count, listener_connection_state="ready")
                reconnect_delay_sec = reconnect_floor_sec
                now_mono = time.monotonic()
                fee_queue_times = _drain_fee_target_queue(fee_target_queue)
                fee_targets = list(fee_queue_times)
                if apply_changes and (last_fee_recovery_monotonic is None
                                      or now_mono - last_fee_recovery_monotonic >= 60):
                    cursors = status_state.setdefault("fee_recovery_cursors", {})
                    try:
                        recovery_accounts = sorted(set(account_mapping.values()))
                        history = preload_fee_selection(repo) if len(recovery_accounts) > 1 else {}
                        for recovery_account in recovery_accounts:
                            recovery = recover_order_fee_targets(
                                repo, account=recovery_account, allowed_futu_account_ids=futu_account_ids,
                                selection_after=cursors.get(recovery_account), max_orders=20, **history,
                            )
                            fee_targets = sorted(set(fee_targets) | set(recovery["targets"]))
                            cursors[recovery_account] = recovery["selection_cursor"]["after"]
                            status_state.setdefault("fee_recovery", {})[recovery_account] = {
                                key: recovery[key] for key in ("candidate_count", "issues")}
                    except Exception as exc:
                        status_state["last_fee_recovery_error"] = f"{type(exc).__name__}: {exc}"
                    finally:
                        history = {}
                    last_fee_recovery_monotonic = now_mono
                if fee_targets:
                    fee_status, fee_receipts = _run_fee_sync_cycle(
                        repo=repo,
                        provider=history_client,
                        targets=fee_targets,
                        apply_changes=apply_changes,
                        observed_at_ms=int(time.time() * 1000),
                        enqueued_times=fee_queue_times,
                    )
                    last_history_activity = time.monotonic()
                    status_state["last_fee_sync"] = fee_status
                    for fee_receipt in fee_receipts:
                        append_trade_intake_audit(
                            audit_path,
                            {
                                "phase": "auto_order_fee_attempt",
                                "source": "auto",
                                "source_id": source.get("id"),
                                "account": source.get("account"),
                                **_fee_attempt_audit_summary(fee_receipt),
                            },
                        )
                    _write_listener_status(
                        status_path,
                        status_state,
                        status="listening",
                        stage="fee_sync",
                        restart_count=restart_count,
                    )
                inbox_retry_due = (
                    inbox_wakeup.is_set()
                    or last_inbox_retry_monotonic is None
                    or now_mono - last_inbox_retry_monotonic >= 60
                )
                if inbox_retry_due:
                    inbox_wakeup.clear()
                    retry_rows = list_retryable_trade_payloads(
                        inbox_path,
                        retry_delay_sec=60,
                        account_ids=futu_account_ids,
                    )
                    for retry_row in retry_rows:
                        try:
                            result = _process_inbox_payload(
                                dict(retry_row["payload"]),
                                inbox_id=str(retry_row["inbox_id"]),
                                intake_source=str(retry_row.get("source") or "inbox_retry"),
                            )
                            status_state["last_deal_result"] = _result_summary(result)
                            status_state["last_receipt_result"] = _receipt_summary(result.get("receipt"))
                            _log(_format_result_summary(result))
                        except CALLER_CONTROL_EXCEPTIONS:
                            raise
                        except Exception as exc:
                            status_state["last_inbox_retry_error"] = (
                                f"{type(exc).__name__}: {exc}"
                            )
                            _log(f"[WARN] inbox retry failed source={source.get('id')} error={type(exc).__name__}")
                            break
                    last_inbox_retry_monotonic = now_mono
                    status_state["inbox"] = current_inbox_summary()
                    if (
                        int(status_state["inbox"].get("pending_count") or 0) == 0
                        and status_state.get("last_error")
                    ):
                        status_state["recovered_at"] = utc_now()
                        status_state.pop("last_error", None)
                    if int(status_state["inbox"].get("pending_count") or 0) == 0:
                        status_state.pop("last_inbox_retry_error", None)
                lifecycle_due = (
                    bool(apply_changes)
                    and (
                        last_lifecycle_due_monotonic is None
                        or now_mono
                        - last_lifecycle_due_monotonic
                        >= 60
                    )
                )
                if lifecycle_due:
                    checkpoint_completed = False
                    try:
                        _persist_checkpoint_if_pending()
                        checkpoint_completed = True
                        if settlement_observation_enabled:
                            _ensure_settlement_gateways()
                        with process_lock:
                            due_result = (
                                reconcile_due_lifecycle_cases_for_source(
                                    repo,
                                    source=source,
                                    trade_history_port=settlement_trade_history_port,
                                    portfolio_port=settlement_portfolio_port,
                                    quote_port=settlement_quote_port,
                                    quote_session=settlement_quote_session,
                                    quote_session_opener=(
                                        _open_settlement_quote_session
                                        if (settlement_quote_port is not None and quote_route is not None and quote_route.ok)
                                        else None
                                    ),
                                    quote_dependency_error=quote_dependency_error,
                                    trd_env="REAL",
                                    now_ms=int(time.time() * 1000),
                                    apply_changes=True,
                                    settlement_collector_factory=(
                                        _settlement_collector_factory
                                        if settlement_observation_enabled
                                        else None
                                    ),
                                    process_metrics=(
                                        settlement_process_metrics
                                    ),
                                    seal_sink=_settlement_seal_sink,
                                    wheel_start_enabled=bool(
                                        resolve_wheel_config(
                                            cfg,
                                            str(source.get("account") or ""),
                                        ).get("enabled_for_new_lifecycle")
                                    ),
                                )
                            )
                        status_state[
                            "last_lifecycle_due_reconciliation"
                        ] = due_result
                        local_reconciliation = due_result.get(
                            "local_reconciliation"
                        )
                        if lifecycle_dispatcher_wakeup_fn is not None and (
                            (
                                isinstance(local_reconciliation, dict)
                                and int(
                                    local_reconciliation.get("case_count") or 0
                                )
                                > 0
                            )
                            or bool(due_result.get("provider_results"))
                        ):
                            lifecycle_dispatcher_wakeup_fn()
                        append_settlement_observation_failures(
                            audit_path,
                            source_id=str(source.get("id") or ""),
                            account=str(source.get("account") or ""),
                            provider_results=due_result.get("provider_results", []),
                        )
                        status_state.pop(
                            "last_lifecycle_due_error",
                            None,
                        )
                        if due_result.get("seal_status") == (
                            "seal_persist_failed"
                        ):
                            checkpoint_seal_pending = True
                            checkpoint_reason = (
                                "prior_seal_persist_failed"
                            )
                    except CALLER_CONTROL_EXCEPTIONS:
                        raise
                    except Exception as exc:
                        if checkpoint_completed:
                            checkpoint_seal_pending = True
                            checkpoint_reason = (
                                "prior_seal_persist_failed"
                            )
                        else:
                            status_state[
                                "last_lifecycle_due_reconciliation"
                            ] = {
                                "schema_version": (
                                    "settlement_due_runtime.v1"
                                ),
                                "account": source.get("account"),
                                "source_id": source.get("id"),
                                "seal_status": "seal_persist_failed",
                                "seal_error_class": type(exc).__name__,
                            }
                        status_state[
                            "last_lifecycle_due_error"
                        ] = f"{type(exc).__name__}: {exc}"
                    last_lifecycle_due_monotonic = now_mono
                should_backfill = bool(backfill_cfg.get("enabled", True))
                if should_backfill:
                    interval_sec = int(backfill_cfg.get("interval_sec") or 300)
                    startup_check = bool(backfill_cfg.get("startup_check", True))
                    with order_hints_lock:
                        pending_hints = {
                            physical: next(iter(order_ids))
                            for physical, order_ids in order_hints.items() if order_ids
                        }
                    probe_hints = {
                        physical: order_id for physical, order_id in pending_hints.items()
                        if now_mono - order_probe_attempts.get(physical, float("-inf")) >= 30
                    }
                    due = (last_backfill_monotonic is None and startup_check) or (
                        last_backfill_monotonic is not None and now_mono - last_backfill_monotonic >= interval_sec
                    ) or bool(probe_hints)
                    if due:
                        successful_order_probes: set[str] = set()
                        for physical, order_id in probe_hints.items():
                            if stop.is_set():
                                break
                            order_probe_attempts[physical] = time.monotonic()
                            try:
                                status_state["last_order_hint_probe"] = {
                                    "futu_account_id": physical,
                                    **history_client.probe_order_hint(
                                        physical_account_id=physical, order_id=order_id,
                                    ),
                                }
                                successful_order_probes.add(physical)
                                status_state.pop("last_order_hint_error", None)
                            except CALLER_CONTROL_EXCEPTIONS:
                                raise
                            except Exception as exc:
                                status_state["last_order_hint_error"] = (
                                    f"{type(exc).__name__}: {exc}"
                                )
                        if stop.is_set():
                            break
                        try:
                            result = run_history_backfill(
                                repo=repo,
                                state_path=state_path,
                                audit_path=audit_path,
                                account_mapping=account_mapping,
                                futu_account_ids=futu_account_ids,
                                apply_changes=apply_changes,
                                host=host,
                                port=port,
                                config=cfg,
                                config_path=cfg_path,
                                runtime_root=runtime_root,
                                backfill_config=backfill_cfg,
                                on_result_fn=receipt_callback,
                                process_payload_fn=(
                                    _process_payload_with_lifecycle_runtime
                                ),
                                process_lock=process_lock,
                                inbox_path=inbox_path,
                                checkpoint_path=backfill_checkpoint_path,
                                history_deals_fn=lambda **kw: history_client.fetch_history_deals(
                                    physical_account_ids=kw.get("futu_account_ids")
                                    or kw.get("physical_account_ids")
                                    or [],
                                    lookback_hours=kw["lookback_hours"],
                                    now=kw.get("now"),
                                    targeted_deals=kw.get("targeted_deals"),
                                ),
                                enqueue_fee_target_fn=_enqueue_fee_target,
                            )
                        except CALLER_CONTROL_EXCEPTIONS:
                            raise
                        except Exception as exc:
                            result = {
                                "ok": False,
                                "finished_at_utc": utc_now(),
                                "deal_count": 0,
                                "applied_count": 0,
                                "skipped_duplicate_count": 0,
                                "failed_count": 1,
                                "unresolved_count": 0,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                            append_trade_intake_audit(
                                audit_path,
                                {
                                    "phase": "backfill_failed",
                                    "source": "backfill",
                                    "finished_at_utc": result["finished_at_utc"],
                                    "error": result["error"],
                                },
                            )
                        last_backfill_monotonic = time.monotonic()
                        last_history_activity = last_backfill_monotonic
                        if result.get("ok"):
                            with order_hints_lock:
                                for physical in successful_order_probes:
                                    order_id = probe_hints[physical]
                                    if order_id in order_hints.get(physical, {}):
                                        order_hints[physical].pop(order_id)
                                    if not order_hints.get(physical):
                                        order_hints.pop(physical, None)
                        if (
                            apply_changes
                            and lifecycle_dispatcher_wakeup_fn is not None
                            and int(result.get("applied_count") or 0) > 0
                        ):
                            lifecycle_dispatcher_wakeup_fn()
                        status_state.update(_update_status_from_backfill(status_state, result))
                        _write_listener_status(status_path, status_state, status="listening", stage="backfill_check", restart_count=restart_count)
                # The history query worker is independent of the push listener.
                # Keep it through a fee recovery interval, then release it on idle.
                if last_history_activity is not None and now_mono - last_history_activity >= _QUERY_IDLE_SECONDS:
                    history_client.close()
                    last_history_activity = None
                for resource in (
                    settlement_trade_history_port,
                    settlement_portfolio_port,
                    settlement_quote_session,
                ):
                    if resource is not None:
                        resource.release_idle(idle_before=now_mono - _QUERY_IDLE_SECONDS)
                if last_heartbeat_monotonic is None or now_mono - last_heartbeat_monotonic >= 60:
                    _refresh_lifecycle_delivery_status(
                        status_state,
                        repo=repo,
                        account=str(source.get("account") or ""),
                        dispatcher_status_fn=(
                            lifecycle_dispatcher_status_fn
                        ),
                        snapshot_cache=(
                            lifecycle_delivery_snapshot_cache
                        ),
                    )
                    _write_listener_status(status_path, status_state, status="listening", stage="heartbeat", restart_count=restart_count)
                    last_heartbeat_monotonic = now_mono
                if stop.is_set():
                    break
                inbox_wakeup.wait(0.2)
                if stop.wait(0):
                    break
        except CALLER_CONTROL_EXCEPTIONS:
            _close_all_listener_resources()
            raise
        except KeyboardInterrupt:
            stop.set()
            _close_all_listener_resources()
            _write_listener_status(status_path, status_state, status="stopped", stage="keyboard_interrupt", restart_count=restart_count,
                                   listener_connection_state="stopped")
            return 0
        except PortCancelledError:
            _close_all_listener_resources()
            _write_listener_status(
                status_path,
                status_state,
                status="stopped",
                stage="start_cancelled",
                listener_connection_state="stopped",
                restart_count=restart_count,
            )
            return 0
        except PortAuthRequiredError as exc:
            _close_all_listener_resources()
            stop.set()
            status_state["last_error"] = str(exc)
            status_state["last_error_at"] = utc_now()
            _write_listener_status(
                status_path,
                status_state,
                status="blocked",
                stage="auth_required",
                listener_connection_state="blocked",
                restart_count=restart_count,
                last_error=str(exc),
                error_code=exc.error_code,
                reason_code=exc.error_code,
                error_message=exc.message,
            )
            _log(f"[ERROR] listener source={source.get('id')} blocked: {exc}")
            return TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE
        except Exception as exc:
            listener.close()
            restart_count += 1
            status_state["last_error"] = f"{type(exc).__name__}: {exc}"
            status_state["last_error_at"] = utc_now()
            _write_listener_status(
                status_path,
                status_state,
                status="reconnecting",
                stage="listener_exception",
                listener_connection_state="reconnecting",
                restart_count=restart_count,
                last_error=f"{type(exc).__name__}: {exc}",
                reconnect_delay_sec=reconnect_delay_sec,
            )
            _log(f"[WARN] listener source={source.get('id')} exited: {exc}; retry in {reconnect_delay_sec} sec")
            reconnect_until = time.monotonic() + reconnect_delay_sec
            while not stop.is_set() and time.monotonic() < reconnect_until:
                _recover_local_intake_if_due()
                stop.wait(min(1, max(0, reconnect_until - time.monotonic())))
            reconnect_delay_sec = min(reconnect_delay_sec * 2, 60)
    _close_all_listener_resources()
    _write_listener_status(status_path, status_state, status="stopped", stage="stop_event", restart_count=restart_count,
                           listener_connection_state="stopped")
    return 0


def _status_base_payload(
    *,
    cfg_path: Path,
    intake_cfg: dict[str, Any],
    state_path: Path,
    audit_path: Path,
    status_path: Path,
    host: str,
    port: int,
    runtime_root: Path,
    runtime_root_source: str,
) -> dict[str, Any]:
    return {
        "pid": os.getpid(),
        "config_path": str(cfg_path),
        "runtime_root": str(runtime_root),
        "runtime_root_source": str(runtime_root_source),
        "mode": intake_cfg["mode"],
        "enabled": bool(intake_cfg["enabled"]),
        "state_path": str(state_path),
        "audit_path": str(audit_path),
        "status_path": str(status_path),
        "host": str(host),
        "port": int(port),
        "mapped_accounts": sorted(intake_cfg["account_mapping"].values()),
        "receipt": dict(intake_cfg.get("receipt") or {}),
        "backfill": dict(intake_cfg.get("backfill") or {}),
        "settlement_observation": dict(
            intake_cfg.get("settlement_observation") or {}
        ),
        "combo_reconciliation": dict(
            intake_cfg.get("combo_reconciliation") or {}
        ),
        "started_at_utc": utc_now(),
    }


def _lifecycle_delivery_status(
    repo: Any,
    *,
    account: str,
    now_ms: int,
) -> dict[str, Any]:
    return _render_lifecycle_delivery_status(
        _build_lifecycle_delivery_status_snapshot(
            repo,
            account=account,
        ),
        now_ms=now_ms,
    )


def _build_lifecycle_delivery_status_snapshot(
    repo: Any,
    *,
    account: str,
) -> dict[str, Any]:
    account_value = str(account or "").strip().lower()
    if not account_value:
        raise ValueError("lifecycle delivery status requires account")
    cases = [
        dict(item)
        for item in repo.list_trade_lifecycle_cases(
            account=account_value
        )
        if isinstance(item, dict)
    ]
    case_ids = {
        str(item.get("case_id") or "").strip()
        for item in cases
        if str(item.get("case_id") or "").strip()
    }
    reason_states: Counter[str] = Counter()
    pending_cases: list[dict[str, Any]] = []
    for lifecycle_case in cases:
        summary = (
            dict(lifecycle_case.get("derived_summary") or {})
            if isinstance(
                lifecycle_case.get("derived_summary"),
                dict,
            )
            else {}
        )
        persisted_status = str(
            lifecycle_case.get("status") or ""
        ).strip().lower()
        reason_state = str(
            summary.get("reason_state") or ""
        ).strip().lower()
        if not reason_state:
            reason_state = {
                "waiting_settlement_evidence": "cause_pending",
                "closure_observed": "cause_pending",
                "needs_review": "needs_review",
                "conflict": "conflict",
                "ledger_written": "resolved",
            }.get(persisted_status, persisted_status or "unknown")
        reason_states[reason_state] += 1
        if reason_state == "cause_pending":
            case_id = str(
                lifecycle_case.get("case_id") or ""
            ).strip()
            timing_policy = (
                repo.get_trade_lifecycle_timing_policy(case_id)
                if case_id
                else None
            )
            deadline_ms = int(
                summary.get("settlement_deadline_ms")
                or (
                    timing_policy.get("settlement_deadline_ms")
                    if isinstance(timing_policy, dict)
                    else 0
                )
                or 0
            )
            pending_cases.append(
                {
                    "case_id": case_id,
                    "symbol": lifecycle_case.get("symbol"),
                    "expiration_ymd": lifecycle_case.get(
                        "expiration_ymd"
                    ),
                    "settlement_deadline_ms": deadline_ms or None,
                }
            )

    evidence = [
        dict(item)
        for item in repo.list_trade_lifecycle_evidence(
            account=account_value
        )
        if isinstance(item, dict)
    ]
    source_key_counts = Counter(
        source_key
        for item in evidence
        for source_key in [
            str(item.get("source_event_id") or "").strip()
        ]
        if _is_canonical_broker_source_key(source_key)
    )
    observation_incomplete_reasons: Counter[str] = Counter()
    for item in evidence:
        observation = item.get("observation")
        if not isinstance(observation, dict):
            continue
        for reason in observation.get("incomplete_reason_codes") or []:
            reason_value = str(reason or "").strip()
            if reason_value:
                observation_incomplete_reasons[reason_value] += 1

    notifications = [
        dict(item)
        for item in repo.list_trade_lifecycle_notifications()
        if isinstance(item, dict)
        and (
            str(item.get("case_id") or "").strip() in case_ids
            or str(
                (item.get("payload") or {}).get("account") or ""
            ).strip().lower()
            == account_value
        )
    ]
    outbox_states = Counter(
        str(item.get("status") or "").strip().lower() or "unknown"
        for item in notifications
    )
    unbound_retry_rows = [
        item
        for item in notifications
        if not str(item.get("delivery_batch_id") or "").strip()
        and str(item.get("status") or "").strip().lower()
        in {"pending", "explicit_failed"}
        and int(item.get("attempt_count") or 0) < MAX_ATTEMPTS
    ]
    unbound_retry_rows.sort(
        key=lambda item: (
            int(item.get("created_at_ms") or 0),
            str(item.get("outbox_id") or ""),
        )
    )
    delivery_batch_ids = {
        str(item.get("delivery_batch_id") or "").strip()
        for item in notifications
        if str(item.get("delivery_batch_id") or "").strip()
    }
    all_batches = (
        repo.list_trade_lifecycle_notification_batches()
        if callable(
            getattr(
                repo,
                "list_trade_lifecycle_notification_batches",
                None,
            )
        )
        else []
    )
    delivery_batches = [
        dict(item)
        for item in all_batches
        if isinstance(item, dict)
        and str(item.get("batch_id") or "").strip()
        in delivery_batch_ids
    ]
    batch_states = Counter(
        str(item.get("status") or "").strip().lower() or "unknown"
        for item in delivery_batches
    )
    unknown_batches = [
        item
        for item in delivery_batches
        if str(item.get("status") or "").strip().lower()
        == "unknown"
    ]
    unknown_batches.sort(
        key=lambda item: (
            int(item.get("created_at_ms") or 0),
            str(item.get("batch_id") or ""),
        )
    )
    messages_avoided_by_status = {
        status: sum(
            max(int(item.get("member_count") or 0) - 1, 0)
            for item in delivery_batches
            if str(item.get("status") or "").strip().lower()
            == status
        )
        for status in ("confirmed", "accepted")
    }
    unknown_rows = [
        item
        for item in notifications
        if str(item.get("status") or "").strip().lower()
        == "unknown"
    ]
    receipts = (
        repo.list_trade_lifecycle_migration_receipts()
        if callable(
            getattr(
                repo,
                "list_trade_lifecycle_migration_receipts",
                None,
            )
        )
        else []
    )
    account_receipts = [
        item
        for item in receipts
        if isinstance(item, dict)
        and (
            str(item.get("target_key") or "").strip()
            in {f"lifecycle:{case_id}" for case_id in case_ids}
            or str(item.get("target_key") or "").strip().startswith(
                f"close:futu:{account_value}:"
            )
        )
    ]
    reason_state_counts = {
        name: int(reason_states.get(name, 0))
        for name in (
            "not_started",
            "cause_pending",
            "partially_resolved",
            "resolved",
            "needs_review",
            "conflict",
        )
    }
    reason_state_counts.update(
        {
            name: int(count)
            for name, count in reason_states.items()
            if name not in reason_state_counts
        }
    )
    outbox_status_counts = {
        name: int(outbox_states.get(name, 0))
        for name in (
            "pending",
            "claimed",
            "send_started",
            "accepted",
            "confirmed",
            "explicit_failed",
            "unknown",
            "batched",
            "suppressed",
        )
    }
    batch_status_counts = {
        name: int(batch_states.get(name, 0))
        for name in (
            "pending",
            "claimed",
            "send_started",
            "accepted",
            "confirmed",
            "explicit_failed",
            "unknown",
        )
    }
    pending_cases.sort(
        key=lambda item: (
            int(item.get("settlement_deadline_ms") or 2**63 - 1),
            str(item.get("case_id") or ""),
        )
    )
    unknown_rows.sort(
        key=lambda item: (
            int(item.get("created_at_ms") or 0),
            str(item.get("outbox_id") or ""),
        )
    )
    return {
        "account": account_value,
        "lifecycle_case_count": len(cases),
        "reason_state_counts": reason_state_counts,
        "pending_cases": pending_cases,
        "observation_incomplete_reason_counts": dict(
            sorted(observation_incomplete_reasons.items())
        ),
        "duplicate_canonical_broker_evidence_count": sum(
            count - 1
            for count in source_key_counts.values()
            if count > 1
        ),
        "outbox_status_counts": outbox_status_counts,
        "unbound_retry_rows": unbound_retry_rows,
        "batch_status_counts": batch_status_counts,
        "delivery_batch_count": len(delivery_batches),
        "batched_member_count": len(
            [
                item
                for item in notifications
                if str(item.get("delivery_batch_id") or "").strip()
            ]
        ),
        "active_batched_member_count": int(
            outbox_states.get("batched", 0)
        ),
        "oldest_unknown_batch": (
            {
                "batch_id": unknown_batches[0].get("batch_id"),
                "provider": unknown_batches[0].get("provider"),
                "channel": unknown_batches[0].get("channel"),
                "route_fingerprint": unknown_batches[0].get(
                    "route_fingerprint"
                ),
                "target_fingerprint": unknown_batches[0].get(
                    "target_fingerprint"
                ),
                "member_count": unknown_batches[0].get(
                    "member_count"
                ),
                "created_at_ms": unknown_batches[0].get(
                    "created_at_ms"
                ),
            }
            if unknown_batches
            else None
        ),
        "messages_avoided": {
            "scope": "full_delivery_batches_touching_account",
            **messages_avoided_by_status,
            "total": sum(messages_avoided_by_status.values()),
        },
        "oldest_unknown_outbox": (
            {
                "outbox_id": unknown_rows[0].get("outbox_id"),
                "case_id": unknown_rows[0].get("case_id"),
                "created_at_ms": unknown_rows[0].get(
                    "created_at_ms"
                ),
            }
            if unknown_rows
            else None
        ),
        "migration_receipt_count": len(account_receipts),
        "last_migration_receipt_target": (
            sorted(
                str(item.get("target_key") or "")
                for item in account_receipts
            )[-1]
            if account_receipts
            else None
        ),
    }


def _render_lifecycle_delivery_status(
    snapshot: dict[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    observed_at_ms = int(now_ms)
    pending_cases = [
        {
            **dict(item),
            "overdue": bool(
                item.get("settlement_deadline_ms")
                and observed_at_ms
                >= int(item["settlement_deadline_ms"])
            ),
        }
        for item in snapshot.get("pending_cases") or []
        if isinstance(item, dict)
    ]
    eligible_unbound_rows = [
        dict(item)
        for item in snapshot.get("unbound_retry_rows") or []
        if isinstance(item, dict)
        and (
            item.get("next_attempt_at_ms") is None
            or int(item.get("next_attempt_at_ms") or 0)
            <= observed_at_ms
        )
    ]
    eligible_unbound_rows.sort(
        key=lambda item: (
            int(item.get("created_at_ms") or 0),
            str(item.get("outbox_id") or ""),
        )
    )
    return {
        "schema_version": "trade_lifecycle_delivery_status.v2",
        "status": "ok",
        "account": snapshot.get("account"),
        "observed_at_ms": observed_at_ms,
        "lifecycle_case_count": int(
            snapshot.get("lifecycle_case_count") or 0
        ),
        "reason_state_counts": dict(
            snapshot.get("reason_state_counts") or {}
        ),
        "oldest_pending_case": pending_cases[0] if pending_cases else None,
        "overdue_pending_count": sum(
            1 for item in pending_cases if item["overdue"]
        ),
        "observation_incomplete_reason_counts": dict(
            snapshot.get("observation_incomplete_reason_counts") or {}
        ),
        "duplicate_canonical_broker_evidence_count": int(
            snapshot.get("duplicate_canonical_broker_evidence_count") or 0
        ),
        "outbox_status_counts": dict(
            snapshot.get("outbox_status_counts") or {}
        ),
        "unbound_eligible_count": len(eligible_unbound_rows),
        "oldest_unbound_eligible": (
            {
                "outbox_id": eligible_unbound_rows[0].get("outbox_id"),
                "case_id": eligible_unbound_rows[0].get("case_id"),
                "created_at_ms": eligible_unbound_rows[0].get(
                    "created_at_ms"
                ),
                "age_ms": max(
                    0,
                    observed_at_ms
                    - int(
                        eligible_unbound_rows[0].get("created_at_ms") or 0
                    ),
                ),
            }
            if eligible_unbound_rows
            else None
        ),
        "batch_status_counts": dict(
            snapshot.get("batch_status_counts") or {}
        ),
        "delivery_batch_count": int(
            snapshot.get("delivery_batch_count") or 0
        ),
        "batched_member_count": int(
            snapshot.get("batched_member_count") or 0
        ),
        "active_batched_member_count": int(
            snapshot.get("active_batched_member_count") or 0
        ),
        "oldest_unknown_batch": snapshot.get("oldest_unknown_batch"),
        "messages_avoided": dict(snapshot.get("messages_avoided") or {}),
        "oldest_unknown_outbox": snapshot.get("oldest_unknown_outbox"),
        "migration_receipt_count": int(
            snapshot.get("migration_receipt_count") or 0
        ),
        "last_migration_receipt_target": snapshot.get(
            "last_migration_receipt_target"
        ),
    }


def _refresh_lifecycle_delivery_status(
    status_state: dict[str, Any],
    *,
    repo: Any,
    account: str,
    dispatcher_status_fn: (
        Callable[[], dict[str, Any]] | None
    ) = None,
    snapshot_cache: dict[str, Any] | None = None,
) -> None:
    dispatcher_status: dict[str, Any] | None = None
    if dispatcher_status_fn is not None:
        try:
            value = dispatcher_status_fn()
            if isinstance(value, dict):
                dispatcher_status = dict(value)
        except Exception as exc:
            dispatcher_status = lifecycle_receipt_dispatcher_status(
                status="unavailable",
                reason="status_snapshot_failed",
            )
            dispatcher_status["error"] = (
                f"{type(exc).__name__}: {exc}"
            )
    account_value = str(account or "").strip().lower()
    revision_reader = getattr(
        repo,
        "get_trade_lifecycle_delivery_status_revision",
        None,
    )
    revision_before: int | None = None
    snapshot: dict[str, Any] | None = None
    try:
        if snapshot_cache is not None and callable(revision_reader):
            revision_before = int(revision_reader())
            cached_entry = snapshot_cache.get("entry")
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("token")
                == (account_value, revision_before)
                and isinstance(cached_entry.get("snapshot"), dict)
            ):
                snapshot = dict(cached_entry["snapshot"])
        if snapshot is None:
            snapshot = _build_lifecycle_delivery_status_snapshot(
                repo,
                account=account_value,
            )
            if snapshot_cache is not None and revision_before is not None:
                revision_after = int(revision_reader())
                if revision_after == revision_before:
                    snapshot_cache["entry"] = {
                        "token": (account_value, revision_after),
                        "snapshot": dict(snapshot),
                    }
                else:
                    snapshot_cache.clear()
        status_state["lifecycle_delivery"] = (
            _render_lifecycle_delivery_status(
                snapshot,
                now_ms=int(time.time() * 1000),
            )
        )
    except Exception as exc:
        if snapshot_cache is not None:
            snapshot_cache.clear()
        status_state["lifecycle_delivery"] = {
            "schema_version": "trade_lifecycle_delivery_status.v2",
            "status": "unavailable",
            "account": str(account or "").strip().lower() or None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if dispatcher_status is not None:
        status_state["lifecycle_delivery"]["dispatcher"] = (
            dispatcher_status
        )


def _cached_trade_inbox_summary(
    path: Path,
    *,
    cache: dict[str, Any],
) -> dict[str, Any]:
    path_key = str(path)
    revision_before = trade_inbox_revision(path)
    cached_entry = cache.get("entry")
    if (
        isinstance(cached_entry, dict)
        and cached_entry.get("token") == (path_key, revision_before)
        and isinstance(cached_entry.get("summary"), dict)
    ):
        return dict(cached_entry["summary"])
    summary = trade_inbox_summary(path)
    revision_after = trade_inbox_revision(path)
    if revision_after == revision_before:
        cache["entry"] = {
            "token": (path_key, revision_after),
            "summary": dict(summary),
        }
    else:
        cache.clear()
    return summary


def _is_canonical_broker_source_key(value: str) -> bool:
    parts = str(value or "").split(":", 3)
    return (
        len(parts) == 4
        and parts[0].lower() == "futu"
        and all(parts[1:])
    )


def _write_listener_status(path: Path, base_payload: dict[str, Any], *, status: str, stage: str, **extra: Any) -> None:
    connection = extra.get("listener_connection_state")
    if connection is not None and connection != base_payload.get("listener_connection_state"):
        extra["listener_connection_changed_at_utc"] = utc_now()
    payload = dict(base_payload)
    payload.update(
        {
            "status": str(status),
            "stage": str(stage),
            "last_heartbeat_utc": utc_now(),
        }
    )
    payload.update({key: value for key, value in extra.items() if value is not None})
    atomic_write_json(path, payload)
    # Callers hold one base_payload across iterations and carry the current status
    # forward rather than naming one (the receipt-recovery hook does), so the state
    # they hold has to mirror what was just written.
    base_payload["status"] = payload["status"]
    base_payload["stage"] = payload["stage"]
    for field in ("restart_count", "listener_connection_state", "listener_connection_changed_at_utc"):
        if field in payload:
            base_payload[field] = payload[field]


def _update_status_from_backfill(status_state: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
    out = dict(status_state)
    out.update(
        {
            "last_backfill_check_utc": result.get("finished_at_utc"),
            "last_backfill_window_start_utc": diagnostics.get("window_start_utc"),
            "last_backfill_window_end_utc": diagnostics.get("window_end_utc"),
            "last_backfill_configured_lookback_hours": diagnostics.get(
                "configured_lookback_hours"
            ),
            "last_backfill_effective_lookback_hours": diagnostics.get(
                "effective_lookback_hours"
            ),
            "last_backfill_checkpoint_advanced": diagnostics.get(
                "checkpoint_advanced"
            ),
            "last_backfill_deal_count": result.get("deal_count"),
            "last_backfill_applied_count": result.get("applied_count"),
            "last_backfill_skipped_duplicate_count": result.get("skipped_duplicate_count"),
            "last_backfill_failed_count": result.get("failed_count"),
            "last_backfill_unresolved_count": result.get("unresolved_count"),
            "last_backfill_result": result.get("last_result"),
            "last_backfill_error": result.get("error"),
        }
    )
    prior = int(out.get("missed_push_backfill_count") or 0)
    out["missed_push_backfill_count"] = prior + int(result.get("applied_count") or 0)
    return out


class _QueuedFeeTarget(NamedTuple):
    target: tuple[str, str, str, str]
    clock: ClockSample


def _drain_fee_target_queue(
    target_queue: queue.SimpleQueue[_QueuedFeeTarget],
) -> dict[tuple[str, str, str, str], ClockSample]:
    targets: dict[tuple[str, str, str, str], ClockSample] = {}
    while True:
        try:
            item = target_queue.get_nowait()
        except queue.Empty:
            return targets
        prior = targets.get(item.target)
        # Concurrent producers may put an earlier sample after a later one.
        if prior is None or (item.clock[1] is not None and prior[1] is not None
                             and item.clock[1] < prior[1]):
            targets[item.target] = item.clock


def _durable_fee_target(
    *,
    payload: dict[str, Any],
    result: dict[str, Any],
    state: dict[str, Any],
    account_mapping: dict[str, str],
) -> tuple[str, str, str, str] | None:
    target = fee_target_from_trusted_payload(payload)
    if target is None:
        return None
    if str(result.get("status") or "").strip().lower() == "applied":
        return target
    deal_key = broker_deal_key_from_payload(
        payload,
        account_mapping=account_mapping,
    )
    return target if is_durable_processed_deal(state, deal_key) else None


def _run_fee_sync_cycle(
    *,
    repo: Any,
    provider: Any,
    targets: list[tuple[str, str, str, str]],
    apply_changes: bool,
    observed_at_ms: int,
    sync_fn: Callable[..., dict[str, Any]] = sync_order_fees,
    enqueued_times: Mapping[tuple[str, str, str, str], ClockSample] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    receipts: list[dict[str, Any]] = []
    unique_targets = sorted(set(targets))
    preloaded_kwargs: dict[str, Any] = {}
    if sync_fn is sync_order_fees and len(unique_targets) > 1:
        try:
            preloaded_kwargs = preload_fee_selection(repo)
        except Exception:
            preloaded_kwargs = {}
    for target in unique_targets:
        queued = (enqueued_times or {}).get(target)
        timing: dict[str, Any] = {
            "queue_source": "enqueue" if queued is not None else "recovery",
            "enqueued_at_ms": queued[0] if queued is not None else None,
            "queue_wait_ms": None,
        }
        try:
            with fee_timing_phase(timing, "processing") as started:
                if queued is not None:
                    timing["queue_wait_ms"] = fee_elapsed_ms(queued[1], started[1])
                receipt = sync_fn(
                    repo,
                    account=target[1],
                    futu_account_id=target[2],
                    provider=provider,
                    apply=apply_changes,
                    observed_at_ms=int(observed_at_ms),
                    target_identity=target,
                    timing=timing,
                    **preloaded_kwargs,
                )
        except Exception as exc:
            receipt = {
                "schema_version": "order_fee_sync_receipt.v1",
                "account": target[1],
                "futu_account_id": target[2],
                "target_identity_sha256": hashlib.sha256(
                    chr(31).join(target).encode()
                ).hexdigest(),
                "reason": "fee_sync_failed",
                "error_type": type(exc).__name__,
                "reason_counts": {"fee_sync_failed": 1},
            }
        receipt["timing"] = fee_timing_audit_summary(timing)
        receipts.append(receipt)

    counts = {
        "actual_count": 0,
        "already_actual_count": 0,
        "pending_count": 0,
        "failed_count": 0,
    }
    reason_counts: Counter[str] = Counter()
    last_error: dict[str, str] | None = None
    for receipt in receipts:
        reasons = {
            str(key): int(value or 0)
            for key, value in dict(receipt.get("reason_counts") or {}).items()
        }
        reason_counts.update(reasons)
        statuses = {
            str(key): int(value or 0)
            for key, value in dict(
                (receipt.get("migration") or {}).get("status_counts") or {}
            ).items()
        }
        if statuses.get("committed") or statuses.get("no_op"):
            counts["actual_count"] += 1
        elif reasons.get("already_actual"):
            counts["already_actual_count"] += 1
        elif any(
            reasons.get(reason)
            for reason in ("terminal_pending", "terminal_order_missing", "fee_pending")
        ):
            counts["pending_count"] += 1
        else:
            counts["failed_count"] += 1
            issue = next(
                (
                    item
                    for item in receipt.get("issues") or []
                    if isinstance(item, dict) and item.get("reason")
                ),
                None,
            )
            reason = str(
                (issue or {}).get("reason")
                or receipt.get("reason")
                or next(iter(reasons), "fee_sync_failed")
            )
            last_error = {
                "reason": reason,
                "error_type": str(
                    (issue or {}).get("error_type")
                    or receipt.get("error_type")
                    or ""
                ),
            }
    return (
        {
            "attempted_at_ms": int(observed_at_ms),
            "target_count": len(receipts),
            **counts,
            "reason_counts": dict(sorted(reason_counts.items())),
            "last_error": last_error["reason"] if last_error else None,
            "last_error_type": last_error["error_type"] if last_error else None,
        },
        receipts,
    )


def _fee_attempt_audit_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    error_types = {
        str(item.get("error_type"))
        for item in receipt.get("issues") or []
        if isinstance(item, dict) and item.get("error_type")
    }
    if receipt.get("error_type"):
        error_types.add(str(receipt["error_type"]))
    return {
        "identity_sha256": receipt.get("target_identity_sha256"),
        "reason_counts": dict(receipt.get("reason_counts") or {}),
        "status_counts": dict(
            (receipt.get("migration") or {}).get("status_counts") or {}
        ),
        "error_types": sorted(error_types),
        "timing": fee_timing_audit_summary(receipt.get("timing")),
    }


def _result_summary(result: dict[str, Any] | None) -> dict[str, Any]:
    data = result if isinstance(result, dict) else {}
    return {
        "status": data.get("status"),
        "action": data.get("action"),
        "reason": data.get("reason"),
        "deal_id": data.get("deal_id"),
        "account": data.get("account"),
    }


def _receipt_summary(receipt: object) -> dict[str, Any] | None:
    if not isinstance(receipt, dict):
        return None
    summary = {
        "status": receipt.get("status"),
        "reason": receipt.get("reason"),
        "delivery_confirmed": bool(receipt.get("delivery_confirmed")),
        "message_id": receipt.get("message_id"),
        "error_code": receipt.get("error_code"),
    }
    outbox_id = str(receipt.get("outbox_id") or "").strip()
    if outbox_id:
        summary["outbox_id"] = outbox_id
        summary["outbox_readback_confirmed"] = bool(
            receipt.get("outbox_readback_confirmed")
        )
    return summary


def _format_result_summary(result: dict[str, Any]) -> str:
    summary = _result_summary(result)
    receipt = _receipt_summary(result.get("receipt"))
    failed = summary.get("status") in {"failed", "unresolved", "blocked"} or (
        receipt is not None and (
            receipt.get("status") in {"failed", "unconfirmed", "unresolved"}
            or receipt.get("reason") == "skipped_no_route"
        )
    )
    parts = [
        "[WARN] AUTO_TRADE_INTAKE" if failed else "AUTO_TRADE_INTAKE",
        f"status={summary.get('status')}",
        f"action={summary.get('action')}",
        f"account={summary.get('account')}",
        f"deal_id={summary.get('deal_id')}",
        f"reason={summary.get('reason')}",
    ]
    if receipt is not None:
        parts.append(f"receipt={receipt.get('status')}")
        parts.append(f"receipt_confirmed={str(bool(receipt.get('delivery_confirmed'))).lower()}")
    return " ".join(parts)


if __name__ == "__main__":
    raise SystemExit(main())
