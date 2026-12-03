from __future__ import annotations

import pytest

import src.application.daily_decision_brief_repository as repo
import src.application.tick_notification_flow as mod
from src.application.notification_delivery_adapter import build_notification_transport_key
from test_daily_decision_brief_notification_flow import _request, _run_flow
from test_daily_decision_brief_recovery_flow import _day, _recovery, recovery
from test_daily_decision_brief_recovery_repository import SCOPE, identity
from test_daily_decision_brief_repository_v2 import _prepare


@pytest.mark.parametrize("ambiguous", [True, False], ids=["ambiguous", "pending"])
def test_delivery_only_prioritizes_unknown_candidate_over_unrendered_supplement(
    recovery,
    monkeypatch,
    tmp_path,
    ambiguous,
):
    clock, _, calls, _ = recovery
    renderer = mod.select_daily_brief_notification

    def crash_render(*args, **kwargs):
        raise RuntimeError("render crash")

    monkeypatch.setattr(mod, "select_daily_brief_notification", crash_render)
    with pytest.raises(RuntimeError, match="render crash"):
        _run_flow(_request(tmp_path, run_id="bound", fixed=False).request)
    bound = _recovery(tmp_path)
    assert not bound.get("rendered_message")
    # Rendering failed before candidate observation. Register the committed source
    # through its owner before constructing the independent candidate obligation.
    observed = repo.record_daily_decision_brief_candidates(
        base=tmp_path,
        **SCOPE,
        revision=bound["revision"],
        brief_digest=bound["source_digest"],
        candidate_identities=bound["candidate_identities"],
        observed_at_utc=clock["now"],
    )
    assert observed["applied"] is True
    assert observed["pending_candidate_identities"] == bound["candidate_identities"]
    candidate = _prepare(
        tmp_path,
        run_id="candidate-before-rebuild",
        delivery_kind="candidate_alert",
        source_kind="successful_brief",
        revision=bound["revision"],
        source_digest=bound["source_digest"],
        candidate_identities=bound["candidate_identities"],
        rendered_message="# 原候选消息\n保留这份精确正文。",
        prepared_at_utc=clock["now"],
    )["envelope"]
    if ambiguous:
        repo.record_daily_decision_brief_delivery_attempt(
            **identity(tmp_path, candidate),
            ambiguous=True,
            attempted_at_utc=clock["now"],
        )
    frozen = _day(tmp_path)["candidate_delivery"]
    retry = repo.read_retryable_daily_decision_brief_delivery(base=tmp_path, **SCOPE, now_utc=clock["now"])
    assert retry["envelope"] == frozen
    assert retry["reason"] == ("ambiguous" if ambiguous else "pending_candidates")

    monkeypatch.setattr(mod, "select_daily_brief_notification", renderer)

    def forbid_scan(**kwargs):
        raise AssertionError("delivery-only must not scan")

    monkeypatch.setattr("src.application.tick_brief_preparation.assemble_daily_decision_briefs", forbid_scan)
    clock["now"] = "2026-07-21T14:40:30+00:00"
    request = _request(tmp_path, run_id="retry-priority", delivery_only=True)
    assert _run_flow(request.request) == 0
    assert not request.commits
    assert len(calls) == 2
    if ambiguous:
        assert calls[-1]["idempotency_key"] == build_notification_transport_key(frozen["delivery_key"])
        assert calls[-1]["message"] == frozen["rendered_message"]
        assert _day(tmp_path)["candidate_delivery"]["status"] == "confirmed"
        assert _recovery(tmp_path) == bound
    else:
        supplement = _recovery(tmp_path)
        assert supplement["status"] == "confirmed"
        assert calls[-1]["idempotency_key"] == build_notification_transport_key(supplement["delivery_key"])
        assert calls[-1]["message"] == supplement["rendered_message"]
        assert "恢复补报" in calls[-1]["message"]
        assert _day(tmp_path)["candidate_delivery"] == frozen
