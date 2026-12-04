from __future__ import annotations

from .writer_common import (
    opend_trade_time_evidence_requires_event_physical_account,
    project_stored_trade_events_to_position_lots,
    projection_diagnostics_summary,
    safe_int_count,
    validate_opend_trade_time_evidence,
    validate_opend_trade_time_evidence_details,
)

from .writer_decision import (
    _finish_trade_event_decision_projection,
    _lifecycle_resolution_after_allocations,
)

from .writer_trade_events import (
    _canonical_storage_event,
    _trade_event_from_normalized_deal,
    _verify_existing_normalized_open_replay_in_repo,
    persist_normalized_trade_events_atomically,
    persist_trade_event,
    persist_trade_event_object,
    persist_trade_event_objects_atomically,
    rebuild_position_lots_from_trade_events,
    trusted_symbol_aliases_scope,
    verify_existing_normalized_open_replay,
)

from .writer_lifecycle_allocation import (
    apply_lifecycle_allocation_atomically,
)

from .writer_lifecycle_evidence import (
    accept_option_close_evidence_atomically,
    record_zero_price_option_close_atomically,
    bind_lifecycle_timing_policy_atomically,
    discover_expired_lifecycle_cases_atomically,
    record_assigned_stock_event_atomically,
    record_lifecycle_attempt_audit_atomically,
    record_lifecycle_evidence_issue_atomically,
    record_lifecycle_observation_attempt_atomically,
)

from .writer_lifecycle_state import (
    advance_lifecycle_case_state_atomically,
)
