from src.application.wheel.config import resolve_wheel_config

__all__ = [
    "build_wheel_read_model",
    "build_wheel_read_model_from_rows",
    "cancel_wheel_intent",
    "cancel_wheel_call_intent",
    "change_wheel_activation",
    "create_wheel_intent",
    "create_wheel_call_intent",
    "decide_wheel_branch",
    "end_wheel_lifecycle",
    "load_wheel_candidate_snapshot",
    "load_wheel_scan_recommendation_evidence",
    "reject_wheel_linkage",
    "reject_wheel_call_linkage",
    "resolve_wheel_config",
    "run_wheel_call_scan",
    "run_wheel_put_scan",
    "build_shared_cash_capacity_fact",
    "build_shared_coverage_facts",
    "finalize_wheel_capacity",
    "finalize_wheel_put_capacity",
    "seal_wheel_candidate_snapshot",
    "validate_wheel_candidate_snapshot",
]
from src.application.wheel.candidate_snapshot import (
    load_wheel_candidate_snapshot,
    load_wheel_scan_recommendation_evidence,
    seal_wheel_candidate_snapshot,
    validate_wheel_candidate_snapshot,
)


_WORKFLOW_EXPORTS = {
    "cancel_wheel_intent",
    "cancel_wheel_call_intent",
    "change_wheel_activation",
    "create_wheel_intent",
    "create_wheel_call_intent",
    "decide_wheel_branch",
    "end_wheel_lifecycle",
    "reject_wheel_linkage",
    "reject_wheel_call_linkage",
}


_SCAN_EXPORTS = {"run_wheel_call_scan", "run_wheel_put_scan"}


_READ_MODEL_EXPORTS = {"build_wheel_read_model", "build_wheel_read_model_from_rows"}
_CAPACITY_EXPORTS = {
    "build_shared_cash_capacity_fact",
    "build_shared_coverage_facts",
    "finalize_wheel_capacity",
    "finalize_wheel_put_capacity",
}


def __getattr__(name: str):
    if name in _SCAN_EXPORTS:
        from src.application.wheel import scanning as owner
    elif name in _WORKFLOW_EXPORTS:
        from src.application.wheel import workflows as owner
    elif name in _READ_MODEL_EXPORTS:
        from src.application.wheel import read_model as owner
    elif name in _CAPACITY_EXPORTS:
        from src.application.wheel import capacity as owner
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    value = getattr(owner, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()).union(__all__))
