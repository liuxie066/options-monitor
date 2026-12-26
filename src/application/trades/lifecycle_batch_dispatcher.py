from __future__ import annotations

import copy
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from src.application.trades.lifecycle_outbox import (
    dispatch_notification_batch_once,
)


DISPATCHER_STATUS_SCHEMA = "trade_lifecycle_batch_dispatcher_status.v1"
_ORIGINAL_DISPATCH_ONCE = dispatch_notification_batch_once
_IDLE_RECHECK_INTERVAL_SEC = 60.0
_IDLE_MTIME_SETTLE_NS = 1_000_000_000


def _sqlite_files_stamp(db_path: Path) -> tuple[tuple[int, int, int, int] | None, ...] | None:
    """Stat db + WAL/journal sidecars to detect any committed SQLite write cheaply."""
    base = str(db_path)
    stamps: list[tuple[int, int, int, int] | None] = []
    for candidate in (base, f"{base}-wal", f"{base}-journal"):
        try:
            info = os.stat(candidate)
        except FileNotFoundError:
            stamps.append(None)
        except OSError:
            return None
        else:
            stamps.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(stamps) if stamps[0] is not None else None


def resolve_lifecycle_receipt_dispatch_scope(
    intake_config: dict[str, Any],
) -> dict[str, Any]:
    """Resolve the accounts one process-level receipt owner may deliver."""

    fallback_receipt = (
        dict(intake_config.get("receipt") or {})
        if isinstance(intake_config.get("receipt"), dict)
        else {}
    )
    accounts: set[str] = set()
    enabled_receipt_config: dict[str, Any] | None = None
    for raw_source in intake_config.get("sources") or []:
        if not isinstance(raw_source, dict) or not bool(
            raw_source.get("enabled", True)
        ):
            continue
        source_receipt = (
            dict(raw_source.get("receipt") or {})
            if isinstance(raw_source.get("receipt"), dict)
            else fallback_receipt
        )
        if not bool(source_receipt.get("enabled", True)):
            continue
        if enabled_receipt_config is None:
            enabled_receipt_config = source_receipt
        account = str(raw_source.get("account") or "").strip().lower()
        if account:
            accounts.add(account)
        mapping = raw_source.get("account_mapping")
        if isinstance(mapping, dict):
            accounts.update(
                str(value or "").strip().lower()
                for value in mapping.values()
                if str(value or "").strip()
            )
    return {
        "allowed_accounts": sorted(accounts),
        "receipt_config": dict(
            enabled_receipt_config
            if enabled_receipt_config is not None
            else fallback_receipt
        ),
    }


def lifecycle_receipt_dispatcher_status(
    *,
    status: str,
    reason: str,
    allowed_accounts: list[str] | tuple[str, ...] | set[str] = (),
    route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    route_value = dict(route or {})
    return {
        "schema_version": DISPATCHER_STATUS_SCHEMA,
        "status": str(status),
        "reason": str(reason),
        "allowed_accounts": sorted(
            {
                str(account or "").strip().lower()
                for account in allowed_accounts
                if str(account or "").strip()
            }
        ),
        "provider": str(route_value.get("provider") or "") or None,
        "channel": str(route_value.get("channel") or "") or None,
        "target_fingerprint": (
            str(route_value.get("target_fingerprint") or "") or None
        ),
        "route_fingerprint": (
            str(route_value.get("route_fingerprint") or "") or None
        ),
    }


def _batch_summary(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    keys = (
        "batch_id",
        "status",
        "provider",
        "channel",
        "target_fingerprint",
        "route_fingerprint",
        "member_count",
        "attempt_count",
        "next_attempt_at_ms",
        "send_started_at_ms",
        "confirmed_at_ms",
        "provider_message_id",
    )
    return {key: value.get(key) for key in keys}


def _planning_summary(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    keys = (
        "status",
        "reason",
        "candidate_count",
        "quiet_ready_at_ms",
        "max_wait_at_ms",
        "next_attempt_at_ms",
    )
    return {key: value.get(key) for key in keys if key in value}


def _dispatch_result_summary(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": str(result.get("status") or "unknown"),
        "reason": result.get("reason"),
        "planning": _planning_summary(result.get("planning")),
        "recovery": (
            dict(result["recovery"])
            if isinstance(result.get("recovery"), dict)
            else None
        ),
        "batch": _batch_summary(result.get("batch")),
    }


class LifecycleReceiptBatchDispatcher:
    """One process-level owner for durable lifecycle receipt batches."""

    def __init__(
        self,
        *,
        repo: Any,
        route: dict[str, Any],
        allowed_accounts: list[str] | tuple[str, ...] | set[str],
        send_fn: Callable[[dict[str, Any]], dict[str, Any]],
        poll_interval_sec: float = 1.0,
        now_ms_fn: Callable[[], int] | None = None,
        log_fn: Callable[[str], None] | None = None,
        authorize_account: Callable[[str], bool] | None = None,
    ) -> None:
        accounts = sorted(
            {
                str(account or "").strip().lower()
                for account in allowed_accounts
                if str(account or "").strip()
            }
        )
        if not accounts:
            raise ValueError(
                "lifecycle receipt batch dispatcher requires allowed accounts"
            )
        if float(poll_interval_sec) <= 0:
            raise ValueError("dispatcher poll_interval_sec must be > 0")
        self._repo = repo
        self._route = dict(route)
        self._allowed_accounts = tuple(accounts)
        self._send_fn = send_fn
        self._poll_interval_sec = float(poll_interval_sec)
        self._now_ms_fn = now_ms_fn or (
            lambda: int(time.time() * 1000)
        )
        self._log_fn = log_fn
        self._authorize_account = authorize_account
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._idle_stamp: dict[str, Any] | None = None
        self._wake_generation = 0
        self._state = {
            **lifecycle_receipt_dispatcher_status(
                status="initialized",
                reason="ready",
                allowed_accounts=accounts,
                route=self._route,
            ),
            "poll_interval_sec": self._poll_interval_sec,
            "poll_count": 0,
            "provider_attempt_count": 0,
            "last_result": None,
            "last_error": None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return copy.deepcopy(self._state)

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None:
                raise RuntimeError(
                    "lifecycle receipt batch dispatcher already started"
                )
            if self._stop_event.is_set():
                raise RuntimeError(
                    "lifecycle receipt batch dispatcher already closed"
                )
            started_at_ms = int(self._now_ms_fn())
            self._state.update(
                {
                    "status": "running",
                    "reason": "started",
                    "started_at_ms": started_at_ms,
                }
            )
            thread = threading.Thread(
                target=self._run,
                name="lifecycle-receipt-batch-dispatcher",
                daemon=True,
            )
            self._thread = thread
        try:
            thread.start()
        except Exception:
            with self._state_lock:
                self._thread = None
                self._state.update(
                    {
                        "status": "start_failed",
                        "reason": "thread_start_failed",
                    }
                )
            raise

    def run_once(self) -> dict[str, Any]:
        with self._poll_lock:
            return self._run_once_locked()

    def _try_fast_idle_result(self, accounts: tuple[str, ...]) -> dict[str, Any] | None:
        with self._state_lock:
            stamp = self._idle_stamp
        if (
            stamp is None
            or dispatch_notification_batch_once is not _ORIGINAL_DISPATCH_ONCE
            or stamp["accounts"] != accounts
        ):
            return None
        now_mono = time.monotonic()
        if now_mono - stamp["checked_mono"] >= _IDLE_RECHECK_INTERVAL_SEC:
            with self._state_lock:
                if self._idle_stamp is stamp:
                    self._idle_stamp = None
            return None
        if time.time_ns() - stamp["max_mtime_ns"] < _IDLE_MTIME_SETTLE_NS:
            return None
        current_files = _sqlite_files_stamp(stamp["db_path"])
        if current_files is None or current_files != stamp["files"]:
            with self._state_lock:
                if self._idle_stamp is stamp:
                    self._idle_stamp = None
            return None
        return {
            "status": "idle",
            "reason": "no_eligible_unbound_intents",
            "planning": {
                "status": "idle",
                "reason": "no_eligible_unbound_intents",
                "batch": None,
                "candidate_count": 0,
            },
            "recovery": {
                "reclaimed_claimed_count": 0,
                "frozen_unknown_count": 0,
            },
            "batch": None,
        }

    def _record_idle_stamp_if_empty(
        self,
        result: dict[str, Any],
        accounts: tuple[str, ...],
        *,
        expected_generation: int,
    ) -> None:
        with self._state_lock:
            self._idle_stamp = None
        if (
            dispatch_notification_batch_once is not _ORIGINAL_DISPATCH_ONCE
            or result.get("status") != "idle"
            or result.get("reason") != "no_eligible_unbound_intents"
            or not hasattr(self._repo, "has_actionable_trade_lifecycle_notification_work")
            or not hasattr(self._repo, "db_path")
        ):
            return
        db_path = Path(self._repo.db_path)
        before = _sqlite_files_stamp(db_path)
        if before is None:
            return
        max_mtime_before_ns = max(entry[3] for entry in before if entry is not None)
        check_wall_ns = time.time_ns()
        if check_wall_ns - max_mtime_before_ns < _IDLE_MTIME_SETTLE_NS:
            return
        if self._repo.has_actionable_trade_lifecycle_notification_work():
            return
        after = _sqlite_files_stamp(db_path)
        if after is None or after != before:
            return
        max_mtime_ns = max(entry[3] for entry in after if entry is not None)
        if check_wall_ns - max_mtime_ns < _IDLE_MTIME_SETTLE_NS:
            return
        stamp = {
            "db_path": db_path,
            "files": after,
            "max_mtime_ns": max_mtime_ns,
            "checked_mono": time.monotonic(),
            "accounts": accounts,
        }
        with self._state_lock:
            if self._wake_generation == expected_generation:
                self._idle_stamp = stamp

    def _run_once_locked(self) -> dict[str, Any]:
        attempted_at_ms = int(self._now_ms_fn())
        try:
            accounts = tuple(account for account in self._allowed_accounts
                             if self._authorize_account is None or self._authorize_account(account))
            if not accounts:
                with self._state_lock:
                    self._idle_stamp = None
                result = {"status": "idle", "reason": "delivery_authorization_closed", "batch": None}
            else:
                result = self._try_fast_idle_result(accounts)
                if result is None:
                    with self._state_lock:
                        generation = self._wake_generation
                    result = dispatch_notification_batch_once(
                        self._repo,
                        route=self._route,
                        send_fn=self._send_fn,
                        now_ms=attempted_at_ms,
                        allowed_accounts=accounts,
                    )
                    self._record_idle_stamp_if_empty(
                        result,
                        accounts,
                        expected_generation=generation,
                    )
        except Exception as exc:
            with self._state_lock:
                self._idle_stamp = None
            error = f"{type(exc).__name__}: {exc}"
            with self._state_lock:
                previous_error = self._state.get("last_error")
                self._state.update(
                    {
                        "poll_count": int(
                            self._state.get("poll_count") or 0
                        )
                        + 1,
                        "last_poll_at_ms": attempted_at_ms,
                        "last_error": error,
                    }
                )
            if (
                self._log_fn is not None
                and previous_error != error
            ):
                self._log_fn(
                    "[WARN] lifecycle receipt batch dispatcher error: "
                    + error
                )
            return {
                "status": "error",
                "error": error,
                "batch": None,
            }

        summary = _dispatch_result_summary(result)
        provider_attempted = summary["status"] in {
            "confirmed",
            "accepted",
            "unknown",
            "explicit_failed",
        }
        with self._state_lock:
            self._state.update(
                {
                    "poll_count": int(
                        self._state.get("poll_count") or 0
                    )
                    + 1,
                    "provider_attempt_count": int(
                        self._state.get("provider_attempt_count") or 0
                    )
                    + int(provider_attempted),
                    "last_poll_at_ms": attempted_at_ms,
                    "last_result": summary,
                    "last_error": None,
                }
            )
        return result

    def wakeup(self) -> None:
        with self._state_lock:
            self._wake_generation += 1
            self._idle_stamp = None
        self._wake_event.set()

    def close(self, *, timeout_sec: float | None = None) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._state_lock:
            thread = self._thread
            if thread is None:
                self._state.update(
                    {
                        "status": "stopped",
                        "reason": "closed_before_start",
                        "stopped_at_ms": int(self._now_ms_fn()),
                    }
                )
                return
            if not thread.is_alive():
                self._state.update(
                    {
                        "status": "stopped",
                        "reason": "already_stopped",
                    }
                )
                return
            self._state.update(
                {
                    "status": "stopping",
                    "reason": "close_requested",
                }
            )
        if thread is threading.current_thread():
            return
        thread.join(timeout=timeout_sec)
        if thread.is_alive():
            with self._state_lock:
                self._state.update(
                    {
                        "status": "stop_timeout",
                        "reason": "dispatcher_thread_still_running",
                    }
                )
            raise TimeoutError(
                "lifecycle receipt batch dispatcher did not stop"
            )

    def _run(self) -> None:
        try:
            while not self._stop_event.is_set():
                self._wake_event.clear()
                self.run_once()
                if self._stop_event.is_set():
                    break
                self._wake_event.wait(self._poll_interval_sec)
        finally:
            with self._state_lock:
                self._state.update(
                    {
                        "status": "stopped",
                        "reason": "stop_requested",
                        "stopped_at_ms": int(self._now_ms_fn()),
                    }
                )
