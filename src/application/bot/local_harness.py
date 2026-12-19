from __future__ import annotations

from typing import Any

from src.application.bot.contracts import AppResult, BotRequest, ExecutionContract
from src.application.analysis_routing import PROMPT_NOT_OPEN_TEXT
from src.application.bot.host_store import BotHostStore


def run_local_request(
    request: BotRequest,
    *,
    reference_year: int,
    model_config_json: str | None = None,
    bot_config_path: str | None = None,
    model_turn_json: str | None = None,
    host_store: BotHostStore | None = None,
    session_key: str | None = None,
) -> AppResult:
    """Legacy local model harness entry retired in Stage 0b."""
    del reference_year, model_config_json, bot_config_path, model_turn_json, host_store, session_key
    return AppResult(
        status="not_ready",
        user_response=PROMPT_NOT_OPEN_TEXT,
        error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_local_harness_disabled"},
        request_id=request.request_id,
        decision_trace={"legacy_model_disabled": True},
        ok=False,
    )


def run_prepared_contract(
    prepared: ExecutionContract,
    *,
    model_config_json: str | None = None,
    bot_config_path: str | None = None,
    model_turn_json: str | None = None,
    host_store: BotHostStore | None = None,
    session_key: str | None = None,
    control_preview_specs: tuple[dict[str, Any], ...] = (),
    reply_builder: Any = None,
) -> AppResult:
    """Legacy prepared-contract model harness entry retired in Stage 0b."""
    del (
        model_config_json,
        bot_config_path,
        model_turn_json,
        host_store,
        session_key,
        control_preview_specs,
        reply_builder,
    )
    return AppResult(
        status="not_ready",
        user_response=PROMPT_NOT_OPEN_TEXT,
        error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_local_harness_disabled"},
        request_id=prepared.request_id,
        contract_id=prepared.contract_id,
        decision_trace={"legacy_model_disabled": True},
        ok=False,
    )


def _budget_exhausted(request_id: str) -> AppResult:
    return AppResult(
        status="failed",
        user_response="Bot 已耗尽本次总时间预算，本次未完成。",
        error={"code": "BUDGET_EXHAUSTED", "reason": "time_deadline"},
        request_id=request_id,
        decision_trace={"termination_reason": "time_deadline"},
        ok=False,
    )


__all__ = ["run_local_request", "run_prepared_contract"]
