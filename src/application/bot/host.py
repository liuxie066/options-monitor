"""OM Bot session/lane slots; legacy model host execution retired in Stage 0b."""
from __future__ import annotations

from contextlib import contextmanager
from threading import Lock
from typing import Any

from src.application.bot.contracts import AppResult, ExecutionContract, new_id
from src.application.analysis_routing import PROMPT_NOT_OPEN_TEXT
from src.application.bot.host_store import BotHostStore


_SESSION_LOCK = Lock()
_RUNNING_SESSIONS: set[str] = set()


@contextmanager
def session_run_slot(
    session_key: str,
    *,
    host_store: BotHostStore | None = None,
    ttl_seconds: int = 300,
    deadline_monotonic: float | None = None,
):
    if host_store is not None:
        lease_id = new_id("lease")
        entered = host_store.acquire_session_run(
            session_key,
            lease_id,
            ttl_seconds=ttl_seconds,
            deadline_monotonic=deadline_monotonic,
        )
        try:
            yield entered
        finally:
            if entered:
                host_store.release_session_run(session_key, lease_id)
        return
    with _SESSION_LOCK:
        if session_key in _RUNNING_SESSIONS:
            yield False
            return
        _RUNNING_SESSIONS.add(session_key)
    try:
        yield True
    finally:
        with _SESSION_LOCK:
            _RUNNING_SESSIONS.discard(session_key)


@contextmanager
def host_lane_slot(
    lane: str,
    *,
    host_store: BotHostStore | None,
    limit: int,
    ttl_seconds: int,
    deadline_monotonic: float | None = None,
):
    if host_store is None:
        yield True
        return
    lease_id = new_id("lane")
    entered = host_store.acquire_lane(
        lane,
        lease_id,
        limit=limit,
        ttl_seconds=ttl_seconds,
        deadline_monotonic=deadline_monotonic,
    )
    try:
        yield entered
    finally:
        if entered:
            host_store.release_lane(lane, lease_id)


def run_contract(
    contract: ExecutionContract,
    *,
    model_settings: Any = None,
    debug: Any = None,
    process_environ: Any = None,
    is_cancelled: Any = None,
    fixture_observations_loader: Any = None,
    host_store: BotHostStore | None = None,
    session_key: str | None = None,
    control_preview_specs: Any = (),
    reply_builder: Any = None,
    model_request: Any = None,
) -> AppResult:
    """Legacy Bot model host execution path retired in Stage 0b."""
    del (
        model_settings,
        debug,
        process_environ,
        is_cancelled,
        fixture_observations_loader,
        host_store,
        session_key,
        control_preview_specs,
        reply_builder,
        model_request,
    )
    return AppResult(
        status="not_ready",
        user_response=PROMPT_NOT_OPEN_TEXT,
        error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_bot_host_disabled"},
        request_id=contract.request_id,
        contract_id=contract.contract_id,
        decision_trace={"legacy_model_disabled": True},
        ok=False,
    )


__all__ = ["host_lane_slot", "run_contract", "session_run_slot"]
