"""Read-only Futu assignment & withdrawal reserve verification and sanitized mismatch logging.

Owned inside ``src.application.ledger`` so both ``wheel_capacity`` (intra-package) and
external callers via ``src.application.ledger.api`` / ``assignment_cash_reserve_bridge``
share one canonical verifier without introducing circular module dependencies.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Mapping

from src.application.assignment_cash_reserve import (
    database_path as assignment_database_path,
    persisted_state_fingerprint_for_row,
    read_state as read_assignment_reserve_state,
    transaction as assignment_reserve_transaction,
    verify_current_assignment_reserves_local,
)
from src.application.ledger.assignment_snapshot import (
    read_coherent_ledger_assignment_snapshot,
    read_ledger_generation_watermark_readonly,
)
from src.application.ledger.store_resolution import LEDGER_DB_RELATIVE_PATH
from src.application.withdrawal_reserve import verify_current_withdrawal_state_local


class ReserveVerificationDriftError(ValueError):
    """ValueError carrying internal structured drift sub-cause for diagnostic logs."""

    def __init__(
        self,
        message: str,
        *,
        drift_source: str,
        sub_reason: str,
        expected_fp: str | None = None,
        observed_fp: str | None = None,
        bound_inbox_fp: str | None = None,
        live_inbox_fp: str | None = None,
    ) -> None:
        super().__init__(message)
        self.drift_source = drift_source
        self.sub_reason = sub_reason
        self.expected_fp = expected_fp
        self.observed_fp = observed_fp
        self.bound_inbox_fp = bound_inbox_fp
        self.live_inbox_fp = live_inbox_fp


_HEX_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{12,128}$")
_ALLOWED_DRIFT_SOURCES = frozenset(
    {
        "inbox",
        "ledger",
        "assignment_reserve",
        "withdrawal_reserve",
        "unknown",
    }
)
_ALLOWED_SUB_REASONS = frozenset(
    {
        "reserve_runtime_root_mismatch",
        "withdrawal_reserve_unavailable",
        "withdrawal_evidence_missing",
        "withdrawal_runtime_root_missing",
        "withdrawal_state_missing",
        "withdrawal_binding_changed",
        "withdrawal_state_changed",
        "withdrawal_verification_failed",
        "bound_decision_fingerprint_mismatch",
        "assignment_ledger_missing_on_recheck",
        "assignment_binding_changed",
        "assignment_ledger_untrusted",
        "inbox_source_unstable",
        "inbox_state_fingerprint_drifted",
        "assignment_ledger_fingerprint_drifted",
        "assignment_reserve_unavailable",
        "assignment_reserve_state_changed",
        "assignment_reserve_verification_failed",
        "attach_expected_decision_fingerprint_mismatch",
        "brief_position_snapshot_fingerprint_drifted",
        "assignment_reserve_option_fingerprint_mismatch",
        "sqlite_operational_error",
        "verification_failed",
    }
)
_CONTROLLED_FP_SENTINELS = frozenset({"missing", "unreadable"})


def _fp_prefix(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).strip()
    if not text:
        return "-"
    if text in _CONTROLLED_FP_SENTINELS:
        return text
    if _HEX_DIGEST_RE.fullmatch(text):
        return text[:12].lower()
    return "<non_hex_fingerprint>"


def _account_fp(account: str | None) -> str:
    """One-way truncated SHA-256 digest of account identifier; never echoes raw account strings."""
    norm = str(account or "").strip().lower()
    if not norm:
        return "none"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def _classify_withdrawal_sub_reason(exc: BaseException) -> str:
    text = str(exc or "").strip().lower()
    if "unavailable" in text:
        return "withdrawal_reserve_unavailable"
    if "evidence missing" in text:
        return "withdrawal_evidence_missing"
    if "runtime_root" in text:
        return "withdrawal_runtime_root_missing"
    if "durable withdrawal state missing" in text:
        return "withdrawal_state_missing"
    if "binding changed" in text:
        return "withdrawal_binding_changed"
    if "state changed" in text:
        return "withdrawal_state_changed"
    return "withdrawal_verification_failed"


def _classify_assignment_sub_reason(exc: BaseException) -> str:
    text = str(exc or "").strip().lower()
    if "binding" in text:
        return "assignment_binding_changed"
    if "unavailable" in text:
        return "assignment_reserve_unavailable"
    if "changed" in text or "drift" in text or "mismatch" in text:
        return "assignment_reserve_state_changed"
    return "assignment_reserve_verification_failed"


def _classify_mismatch_exception(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, ReserveVerificationDriftError):
        src = exc.drift_source if exc.drift_source in _ALLOWED_DRIFT_SOURCES else "unknown"
        reason = exc.sub_reason if exc.sub_reason in _ALLOWED_SUB_REASONS else "verification_failed"
        return src, reason
    if isinstance(exc, sqlite3.OperationalError):
        return "unknown", "sqlite_operational_error"
    text = str(exc or "").strip().lower()
    if "withdrawal" in text:
        return "withdrawal_reserve", _classify_withdrawal_sub_reason(exc)
    if "inbox" in text or "trade_source" in text:
        return "inbox", "inbox_state_fingerprint_drifted"
    if "assignment_ledger" in text or "ledger" in text or "fingerprint" in text:
        return "ledger", "assignment_ledger_fingerprint_drifted"
    if (
        "assignment" in text
        or "reserve" in text
        or "binding" in text
        or "runtime_root" in text
    ):
        return "assignment_reserve", _classify_assignment_sub_reason(exc)
    return "unknown", "verification_failed"


def log_cash_position_snapshot_mismatch(
    logger: logging.Logger,
    *,
    consumer: str,
    account: str | None = None,
    exc: BaseException | None = None,
    drift_source: str | None = None,
    sub_reason: str | None = None,
    expected_fp: str | None = None,
    observed_fp: str | None = None,
    bound_inbox_fp: str | None = None,
    live_inbox_fp: str | None = None,
) -> None:
    """Emit internal structured diagnostics for cash_position_snapshot_mismatch.

    Never changes external error codes or customer-facing copy, never echoes arbitrary
    exception text or non-hex strings, and never logs secrets.
    """
    inferred_source = drift_source
    inferred_reason = sub_reason
    error_type = type(exc).__name__ if exc is not None else "SnapshotMismatch"
    if exc is not None:
        exc_source, exc_reason = _classify_mismatch_exception(exc)
        inferred_source = inferred_source or exc_source
        inferred_reason = inferred_reason or exc_reason
        if isinstance(exc, ReserveVerificationDriftError):
            expected_fp = expected_fp or exc.expected_fp
            observed_fp = observed_fp or exc.observed_fp
            bound_inbox_fp = bound_inbox_fp or exc.bound_inbox_fp
            live_inbox_fp = live_inbox_fp or exc.live_inbox_fp
    safe_source = (
        inferred_source if inferred_source in _ALLOWED_DRIFT_SOURCES else "unknown"
    )
    safe_reason = (
        inferred_reason
        if inferred_reason in _ALLOWED_SUB_REASONS
        else "verification_failed"
    )
    logger.warning(
        "cash_position_snapshot_mismatch consumer=%s account_fp=%s drift_source=%s "
        "error_type=%s sub_reason=%s expected_fp=%s observed_fp=%s "
        "bound_inbox_fp=%s live_inbox_fp=%s",
        consumer,
        _account_fp(account),
        safe_source,
        error_type,
        safe_reason,
        _fp_prefix(expected_fp),
        _fp_prefix(observed_fp),
        _fp_prefix(bound_inbox_fp),
        _fp_prefix(live_inbox_fp),
    )


def verify_current_futu_reserves_readonly(
    *,
    account: str,
    context: Mapping[str, Any],
    runtime_root: str | Path,
    decision_state_fingerprint: str | None = None,
    ledger_sqlite_path: str | Path | None = None,
    trade_events: Any | None = None,
    read_coherent_snapshot_fn: Callable[..., dict[str, Any]] | None = None,
    read_watermark_fn: Callable[..., dict[str, Any]] | None = None,
    assignment_reserve_transaction_fn: Callable[..., Any] | None = None,
    read_assignment_reserve_state_fn: Callable[..., Any] | None = None,
    assignment_database_path_fn: Callable[..., Path] | None = None,
    persisted_state_fingerprint_fn: Callable[..., Any] | None = None,
    verify_withdrawal_fn: Callable[..., Any] | None = None,
    verify_assignment_fn: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Unified caller-root-authoritative mode=ro verifier for Futu assignment + withdrawal reserves.

    - Strictly enforces caller runtime_root == context.reserve_runtime_root when bound.
    - Re-reads live read-only ledger events when bound to a ledger watermark or existing ledger DB,
      so uninitialized read-only projections (no assignment_cash_reserves.sqlite3 yet) match
      themselves while any ledger disappearance, untrusted snapshot, new backfill, or reserve
      confirm/undo drift fails closed immediately.
    """
    if context.get("portfolio_source_name") != "futu":
        return None
    account_norm = str(account or "").strip().lower()
    if not account_norm:
        raise ValueError("account is required for reserve verification")
    live_root = Path(runtime_root).resolve()
    bound_root = context.get("reserve_runtime_root")
    if bound_root is not None and Path(str(bound_root)).resolve() != live_root:
        raise ReserveVerificationDriftError(
            "reserve runtime_root mismatch; repreview required",
            drift_source="assignment_reserve",
            sub_reason="reserve_runtime_root_mismatch",
        )

    _read_coherent = read_coherent_snapshot_fn or read_coherent_ledger_assignment_snapshot
    _read_watermark = read_watermark_fn or read_ledger_generation_watermark_readonly
    _reserve_tx = assignment_reserve_transaction_fn or assignment_reserve_transaction
    _read_reserve_state = read_assignment_reserve_state_fn or read_assignment_reserve_state
    _reserve_db_path = assignment_database_path_fn or assignment_database_path
    _persisted_fp = persisted_state_fingerprint_fn or persisted_state_fingerprint_for_row
    _verify_withdrawal = verify_withdrawal_fn or verify_current_withdrawal_state_local
    _verify_assignment = verify_assignment_fn or verify_current_assignment_reserves_local

    withdrawal = context.get("withdrawal_reserve")
    if isinstance(withdrawal, Mapping) and withdrawal.get("state_fingerprint"):
        try:
            _verify_withdrawal(
                account=account_norm,
                context=context,
                runtime_root=live_root,
            )
        except ValueError as exc:
            raise ReserveVerificationDriftError(
                str(exc),
                drift_source="withdrawal_reserve",
                sub_reason=_classify_withdrawal_sub_reason(exc),
            ) from exc

    asgn = context.get("assignment_cash_reserve")
    if not (bound_root is not None or (isinstance(asgn, Mapping) and asgn.get("state_fingerprint"))):
        return None

    wm = (
        asgn.get("ledger_watermark")
        if isinstance(asgn, Mapping) and isinstance(asgn.get("ledger_watermark"), Mapping)
        else {}
    )
    bound_fp = str(wm.get("decision_state_fingerprint") or "").strip() or None
    bound_sg = wm.get("source_generation")
    bound_dg = wm.get("decision_input_generation")
    bound_lg = wm.get("lots_generation")
    bound_phs = wm.get("projection_head_status")
    bound_db_identity = wm.get("ledger_db_identity")
    bound_inbox_fp = wm.get("inbox_state_fingerprint")
    bound_persisted_fp = (
        str(asgn.get("persisted_state_fingerprint") or "").strip() or None
        if isinstance(asgn, Mapping)
        else None
    )
    if decision_state_fingerprint and bound_fp and decision_state_fingerprint != bound_fp:
        raise ReserveVerificationDriftError(
            "assignment_ledger_fingerprint_drifted",
            drift_source="ledger",
            sub_reason="bound_decision_fingerprint_mismatch",
            expected_fp=decision_state_fingerprint,
            observed_fp=bound_fp,
            bound_inbox_fp=str(bound_inbox_fp or "") or None,
        )

    effective_events = trade_events
    effective_fp = decision_state_fingerprint
    ledger_gen_changed = False
    db_identity_changed = False
    inbox_changed = False
    live_inbox_fp_observed: str | None = None

    if effective_events is None:
        candidate_db = (
            Path(ledger_sqlite_path).resolve()
            if ledger_sqlite_path is not None
            else (live_root / LEDGER_DB_RELATIVE_PATH).resolve()
        )
        must_read_ledger = (
            ledger_sqlite_path is not None
            or bound_fp is not None
            or candidate_db.is_file()
        )
        if must_read_ledger:
            if not candidate_db.is_file():
                raise ReserveVerificationDriftError(
                    "assignment_ledger_missing_on_recheck",
                    drift_source="ledger",
                    sub_reason="assignment_ledger_missing_on_recheck",
                    expected_fp=decision_state_fingerprint,
                    bound_inbox_fp=str(bound_inbox_fp or "") or None,
                )
            # O(1) fast path: prove ALL mutable inputs (exact physical ledger DB identity,
            # main ledger source/decision/lots generations, sibling trade intake inbox state,
            # and raw persisted reserve row) are unchanged before skipping full trade_events
            # replay. Any cross-DB substitution, atomic file replacement, or change in inbox,
            # ledger, projection head, or reserve DB triggers full verification / fails closed.
            inputs_unchanged = False
            if (
                bound_fp is not None
                and bound_sg is not None
                and bound_dg is not None
                and bound_lg is not None
                and bound_phs is not None
                and bound_db_identity is not None
                and bound_db_identity != "unreadable"
                and bound_inbox_fp is not None
                and bound_inbox_fp != "unreadable"
            ):
                live_gen = _read_watermark(
                    candidate_db,
                    account=account_norm,
                )
                live_db_identity = live_gen.get("ledger_db_identity")
                live_inbox_fp = live_gen.get("inbox_state_fingerprint")
                live_inbox_fp_observed = str(live_inbox_fp or "") or None
                db_identity_changed = not (
                    live_db_identity is not None
                    and live_db_identity != "unreadable"
                    and live_db_identity == bound_db_identity
                )
                ledger_unchanged = bool(
                    live_gen.get("has_source_state")
                    and not db_identity_changed
                    and int(live_gen["source_generation"]) == int(bound_sg)
                    and int(live_gen["decision_input_generation"]) == int(bound_dg)
                    and int(live_gen.get("lots_generation") or 0) == int(bound_lg)
                    and str(live_gen.get("projection_head_status") or "") == str(bound_phs)
                )
                inbox_unchanged = bool(
                    live_inbox_fp is not None
                    and live_inbox_fp != "unreadable"
                    and live_inbox_fp == bound_inbox_fp
                )
                ledger_gen_changed = not ledger_unchanged
                inbox_changed = not inbox_unchanged
                inputs_unchanged = ledger_unchanged and inbox_unchanged
            if inputs_unchanged and bound_persisted_fp is not None:
                authority = (
                    context.get("capacity_authority")
                    if isinstance(context.get("capacity_authority"), Mapping)
                    else {}
                )
                expected_binding = str(
                    (asgn.get("binding") if isinstance(asgn, Mapping) else "")
                    or (
                        f"futu:{authority.get('trd_env')}:{authority.get('futu_account_id')}"
                        if authority.get("futu_account_id")
                        else ""
                    )
                ).strip()
                with _reserve_tx(
                    _reserve_db_path(live_root),
                    persist=False,
                ) as conn:
                    stored_row = _read_reserve_state(conn, account_norm)
                if stored_row is not None and expected_binding and stored_row.get("binding") != expected_binding:
                    raise ReserveVerificationDriftError(
                        "assignment cash reserve physical binding changed; repreview required",
                        drift_source="assignment_reserve",
                        sub_reason="assignment_binding_changed",
                        expected_fp=decision_state_fingerprint,
                        bound_inbox_fp=str(bound_inbox_fp or "") or None,
                        live_inbox_fp=live_inbox_fp_observed,
                    )
                live_persisted_fp = _persisted_fp(stored_row)
                if live_persisted_fp == bound_persisted_fp:
                    return dict(asgn)
                # Raw persisted row changed (e.g. periodic sync caught up to the same projection,
                # OR a real confirm/undo occurred): fall through to full coherent re-check so
                # equivalent sync catch-up succeeds while genuine reserve drift still fails closed.
            # Ledger, inbox, or persisted_state_fingerprint metadata changed/absent -> full coherent read!
            coherent = _read_coherent(
                candidate_db,
                account=account_norm,
                use_writer_lock=False,
            )
            coherent_inbox_fp = (
                str((coherent.get("ledger_watermark") or {}).get("inbox_state_fingerprint") or "")
                or live_inbox_fp_observed
            )
            if not coherent.get("trusted"):
                inbox_unstable = coherent.get("error") == "trade_source_inbox_unstable"
                untrusted_source = (
                    "inbox"
                    if (inbox_unstable or (inbox_changed and not ledger_gen_changed))
                    else "ledger"
                )
                raise ReserveVerificationDriftError(
                    "assignment_ledger_untrusted_on_recheck",
                    drift_source=untrusted_source,
                    sub_reason=(
                        "inbox_source_unstable"
                        if inbox_unstable
                        else "assignment_ledger_untrusted"
                    ),
                    expected_fp=decision_state_fingerprint,
                    bound_inbox_fp=str(bound_inbox_fp or "") or None,
                    live_inbox_fp=coherent_inbox_fp,
                )
            effective_events = list(coherent["trade_events"])
            live_fp = str((coherent.get("ledger_watermark") or {}).get("decision_state_fingerprint") or "").strip() or None
            expected_fp_check = (
                decision_state_fingerprint
                or (bound_fp if db_identity_changed else None)
            )
            if expected_fp_check and live_fp and live_fp != expected_fp_check:
                fp_drift_source = "inbox" if (inbox_changed and not ledger_gen_changed) else "ledger"
                raise ReserveVerificationDriftError(
                    "assignment_ledger_fingerprint_drifted",
                    drift_source=fp_drift_source,
                    sub_reason=(
                        "inbox_state_fingerprint_drifted"
                        if fp_drift_source == "inbox"
                        else "assignment_ledger_fingerprint_drifted"
                    ),
                    expected_fp=expected_fp_check,
                    observed_fp=live_fp,
                    bound_inbox_fp=str(bound_inbox_fp or "") or None,
                    live_inbox_fp=coherent_inbox_fp,
                )
            effective_fp = live_fp or effective_fp

    try:
        return _verify_assignment(
            account=account_norm,
            context=context,
            runtime_root=live_root,
            trade_events=effective_events,
            decision_state_fingerprint=effective_fp,
        )
    except ValueError as exc:
        raise ReserveVerificationDriftError(
            str(exc),
            drift_source="assignment_reserve",
            sub_reason=_classify_assignment_sub_reason(exc),
            expected_fp=decision_state_fingerprint,
            observed_fp=effective_fp,
            bound_inbox_fp=str(bound_inbox_fp or "") or None,
            live_inbox_fp=live_inbox_fp_observed,
        ) from exc


__all__ = [
    "ReserveVerificationDriftError",
    "log_cash_position_snapshot_mismatch",
    "verify_current_futu_reserves_readonly",
]
