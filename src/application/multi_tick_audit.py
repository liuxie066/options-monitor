from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, process_time
from typing import Any, Callable


SCHEMA_VALIDATION_ERROR_CODE = "SCHEMA_VALIDATION_FAILED"


def _safe_emit(
    runlog: Any,
    event_name: str,
    status: str,
    *,
    data: dict[str, Any],
    duration_ms: int | None = None,
) -> None:
    try:
        runlog.safe_event(event_name, status, data=data, duration_ms=duration_ms)
    except Exception:
        pass


def _safe_clock(clock_fn: Callable[[], float]) -> float | None:
    try:
        return clock_fn()
    except Exception:
        return None


def _elapsed_ms(clock_fn: Callable[[], float], started: float | None) -> int | None:
    if started is None:
        return None
    ended = _safe_clock(clock_fn)
    return max(0, int((ended - started) * 1000)) if ended is not None else None


@contextmanager
def _timed_phase(
    runlog: Any,
    event_name: str,
    base_data: dict[str, Any],
    *,
    measure_cpu: bool = False,
) -> Iterator[None]:
    started = _safe_clock(monotonic)
    cpu_started = _safe_clock(process_time) if measure_cpu else None
    _safe_emit(runlog, event_name, "start", data=dict(base_data))
    outcome = "ok"
    error_type: str | None = None
    try:
        yield
    except BaseException as exc:
        outcome = "error"
        error_type = type(exc).__name__
        raise
    finally:
        terminal = {**base_data, "outcome": outcome}
        if measure_cpu:
            # Inclusive current-process CPU, including other Python threads, not subprocesses.
            terminal["process_cpu_ms"] = _elapsed_ms(process_time, cpu_started)
        if error_type is not None:
            terminal["error_type"] = error_type
        _safe_emit(runlog, event_name, outcome, data=terminal, duration_ms=_elapsed_ms(monotonic, started))


def record_tick_latency(
    *,
    runlog: Any,
    stage: str,
    started: float,
    data: Mapping[str, Any] | None = None,
) -> int:
    duration_ms = max(0, int((monotonic() - started) * 1000))
    _safe_emit(
        runlog,
        "tick_latency",
        "ok",
        duration_ms=duration_ms,
        data={"stage": stage, **dict(data or {})},
    )
    return duration_ms


# Diagnostic context only; reset at each synchronous account preparation boundary.
_daily_brief_timing: ContextVar[tuple[Any, str, str] | None] = ContextVar(
    "daily_brief_timing", default=None,
)


@contextmanager
def daily_brief_phase(phase: str, *, operation: str, measure_cpu: bool = False) -> Iterator[None]:
    """Time an actual owner boundary only inside account preparation.

    Durations are inclusive. A start without a terminal is incomplete, not ok.
    Diagnostics must preserve the operation's result and exception.
    """
    scope = _daily_brief_timing.get()
    if scope is None:
        yield
        return
    runlog, account, market = scope
    data = {"account": account, "market": market, "phase": phase, "operation": operation}
    with _timed_phase(runlog, "daily_brief_phase", data, measure_cpu=measure_cpu):
        yield


def daily_brief_checkpoint(
    phase: str, *, operation: str, started: float | None,
) -> None:
    """Record elapsed time between two checkpoints inside an already-timed phase.

    A checkpoint is terminal-only: it pairs with the previous checkpoint (or
    the phase start), carries ``checkpoint: true`` so it is not mistaken for
    the closing event of a ``daily_brief_phase`` pair, and is a no-op outside
    account preparation. Diagnostic failures never affect the measured code.
    """
    scope = _daily_brief_timing.get()
    if scope is None:
        return
    runlog, account, market = scope
    _safe_emit(
        runlog,
        "daily_brief_phase",
        "ok",
        data={
            "account": account,
            "market": market,
            "phase": phase,
            "operation": operation,
            "outcome": "ok",
            "checkpoint": True,
        },
        duration_ms=_elapsed_ms(monotonic, started),
    )


@contextmanager
def daily_brief_timing_scope(*, runlog: Any, account: str, market: str) -> Iterator[None]:
    """Bind telemetry to one account; never retain it across preparation calls."""
    token = _daily_brief_timing.set((runlog, account, market))
    try:
        with daily_brief_phase("account_prepare", operation="prepare"):
            yield
    finally:
        _daily_brief_timing.reset(token)


_prepared_context_timing: ContextVar[Any] = ContextVar(
    "prepared_context_timing", default=None,
)


@contextmanager
def prepared_context_phase(
    phase: str, *, account: str | None = None, runlog: Any = None, measure_cpu: bool = False,
) -> Iterator[None]:
    """Inclusive execution timing; completion does not imply business readiness."""
    if runlog is None:
        runlog = _prepared_context_timing.get()
    if runlog is None:
        yield
        return
    data = {"phase": phase}
    if account is not None:
        data["account"] = account
    with _timed_phase(runlog, "prepared_context_phase", data, measure_cpu=measure_cpu):
        yield


@contextmanager
def prepared_context_timing_scope(*, runlog: Any) -> Iterator[None]:
    """Bind only the synchronous post-portfolio region; None disables diagnostics."""
    token = _prepared_context_timing.set(runlog)
    try:
        with prepared_context_phase("post_portfolio_prepare"):
            yield
    finally:
        _prepared_context_timing.reset(token)


@dataclass
class MultiTickAuditHelper:
    base: Path
    base_cfg: dict[str, Any]
    runlog: Any
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]]
    append_audit_event: Callable[..., Any]
    record_project_failure: Callable[..., dict[str, Any]]
    record_project_success: Callable[..., dict[str, Any]]
    build_failure_audit_fields: Callable[..., dict[str, Any]]
    run_id: str
    idempotency_key: str
    write_run_artifacts: bool = True
    guard_failure_recorded: bool = False

    def audit(
        self,
        event_type: str,
        action: str,
        *,
        status: str = "ok",
        run_id: str | None = None,
        account: str | None = None,
        shared_only: bool = False,
        **kwargs,
    ) -> None:
        try:
            payload = {
                "event_type": event_type,
                "action": action,
                "status": status,
                "run_id": run_id or self.run_id,
                "account": account,
                "idempotency_key": self.idempotency_key,
            }
            payload.update(kwargs)
            run_scope = (
                (run_id or self.run_id)
                if self.write_run_artifacts and not shared_only
                else None
            )
            self.append_audit_event(self.base, payload, run_id=run_scope)
        except Exception:
            pass

    def enable_run_artifacts(self) -> None:
        self.write_run_artifacts = True

    def guard_mark_failure(self, error_code: str, stage: str) -> None:
        if self.guard_failure_recorded:
            return
        try:
            result = self.record_project_failure(
                self.base,
                self.base_cfg,
                error_code=str(error_code),
                stage=str(stage),
            )
            self.runlog.safe_event(
                "project_guard",
                ("open" if bool(result.get("opened")) else "record_failure"),
                error_code=str(error_code),
                data=self.safe_data_fn(
                    {
                        "stage": str(stage),
                        "state": result.get("state"),
                        "failure_count": result.get("failure_count"),
                        "open_until_utc": result.get("open_until_utc"),
                    }
                ),
            )
        except Exception:
            pass
        self.guard_failure_recorded = True

    def guard_mark_success(self) -> None:
        if self.guard_failure_recorded:
            return
        try:
            result = self.record_project_success(self.base, self.base_cfg)
            if bool(result.get("closed")):
                self.runlog.safe_event(
                    "project_guard",
                    "closed",
                    data=self.safe_data_fn({"state": result.get("state")}),
                )
        except Exception:
            pass

    def fail_schema_validation(self, *, stage: str, exc: BaseException, run_id: str | None = None) -> None:
        msg = f"{stage}: {type(exc).__name__}: {exc}"
        self.runlog.safe_event("contract", "error", error_code=SCHEMA_VALIDATION_ERROR_CODE, message=msg)
        failure_fields = self.build_failure_audit_fields(
            failure_kind="decision_error",
            failure_stage=str(stage),
        )
        self.audit(
            "contract",
            f"validate_{stage}",
            run_id=run_id,
            status="error",
            error_code=SCHEMA_VALIDATION_ERROR_CODE,
            message=msg,
            **failure_fields,
        )
        raise SystemExit(f"[CONTRACT_ERROR] {msg}")
