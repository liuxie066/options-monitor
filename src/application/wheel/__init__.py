from __future__ import annotations

from importlib import import_module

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

_LAZY_EXPORT_MODULES = {
    "src.application.wheel.config": ("resolve_wheel_config",),
    "src.application.wheel.read_model": (
        "build_wheel_read_model",
        "build_wheel_read_model_from_rows",
    ),
    "src.application.wheel.scanning": (
        "run_wheel_call_scan",
        "run_wheel_put_scan",
    ),
    "src.application.wheel.capacity": (
        "build_shared_cash_capacity_fact",
        "build_shared_coverage_facts",
        "finalize_wheel_capacity",
        "finalize_wheel_put_capacity",
    ),
    "src.application.wheel.candidate_snapshot": (
        "load_wheel_candidate_snapshot",
        "load_wheel_scan_recommendation_evidence",
        "seal_wheel_candidate_snapshot",
        "validate_wheel_candidate_snapshot",
    ),
    "src.application.wheel.workflows": (
        "cancel_wheel_intent",
        "cancel_wheel_call_intent",
        "change_wheel_activation",
        "create_wheel_intent",
        "create_wheel_call_intent",
        "decide_wheel_branch",
        "end_wheel_lifecycle",
        "reject_wheel_linkage",
        "reject_wheel_call_linkage",
    ),
}
_LAZY_EXPORTS = {
    name: module for module, names in _LAZY_EXPORT_MODULES.items() for name in names
}


def __getattr__(name: str):
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()).union(__all__))
