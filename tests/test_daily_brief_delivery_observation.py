from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from decision_history_fixtures import delete_history_revision, replace_history_payload
from src.application import daily_decision_brief_repository as repo
from test_daily_decision_brief_repository_v2 import (
    MARKET_DATE, _confirmed_repeated_source, _read_state, _prepare,
)


def test_unchanged_day_reuses_validation_but_observes_sources_every_time(tmp_path):
    _confirmed_repeated_source(tmp_path)
    normalizer = repo._normalize_delivery_state
    batch_rows = repo.DecisionHistoryStore.get_rows_batch
    batch_verify = repo.DecisionHistoryStore.verify_payload_hashes_batch
    cold_batches = []
    warm_batches = []

    def track_rows(store, *, account, market, keys, conn=None):
        key_list = list(keys)
        cold_batches.append((account, market, key_list))
        return batch_rows(store, account=account, market=market, keys=key_list, conn=conn)

    def track_verify(store, *, account, market, keys, conn=None):
        key_list = list(keys)
        warm_batches.append((account, market, key_list))
        return batch_verify(store, account=account, market=market, keys=key_list, conn=conn)

    with (
        patch.object(repo, "_normalize_delivery_state", wraps=normalizer) as normalized,
        patch.object(repo.DecisionHistoryStore, "get_rows_batch", autospec=True, side_effect=track_rows),
        patch.object(repo.DecisionHistoryStore, "verify_payload_hashes_batch", autospec=True, side_effect=track_verify),
    ):
        with repo.daily_brief_delivery_validation_scope():
            first = _read_state(tmp_path)
            first["state"]["days"].clear()
            assert cold_batches == [("lx", "US", [(MARKET_DATE, 0)])]
            assert warm_batches == []
            second = _read_state(tmp_path)
        assert second["available"] and MARKET_DATE in second["state"]["days"]
        assert normalized.call_count == 1
        assert warm_batches == [("lx", "US", [(MARKET_DATE, 0)])]
        with repo.daily_brief_delivery_validation_scope():
            assert _read_state(tmp_path)["available"]
        assert normalized.call_count == 2


def test_delivery_observation_reuses_decoded_payload_hash_but_decodes_again(tmp_path, monkeypatch):
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore

    _confirmed_repeated_source(tmp_path)
    original_hash = repo.content_hash
    repeated_payloads = []

    def counted(value):
        if isinstance(value, dict) and {"run_id", "candidates", "revision"} <= value.keys():
            repeated_payloads.append(value)
        return original_hash(value)

    monkeypatch.setattr(repo, "content_hash", counted)
    with patch.object(DecisionHistoryStore, "decode", wraps=DecisionHistoryStore.decode) as decoded:
        with repo.daily_brief_delivery_validation_scope():
            first = _read_state(tmp_path)
            assert first["available"]
            assert _read_state(tmp_path) == first
        assert decoded.call_count == 2
    assert repeated_payloads == []


def test_nested_delivery_scope_reuses_validation_and_reobserves_sources(tmp_path):
    _confirmed_repeated_source(tmp_path)
    batch_rows = repo.DecisionHistoryStore.get_rows_batch
    batch_verify = repo.DecisionHistoryStore.verify_payload_hashes_batch
    cold_batches = []
    warm_batches = []

    def track_rows(store, *, account, market, keys, conn=None):
        key_list = list(keys)
        cold_batches.append((account, market, key_list))
        return batch_rows(store, account=account, market=market, keys=key_list, conn=conn)

    def track_verify(store, *, account, market, keys, conn=None):
        key_list = list(keys)
        warm_batches.append((account, market, key_list))
        return batch_verify(store, account=account, market=market, keys=key_list, conn=conn)

    with (
        patch.object(repo, "_normalize_delivery_state", wraps=repo._normalize_delivery_state) as normalized,
        patch.object(repo.DecisionHistoryStore, "get_rows_batch", autospec=True, side_effect=track_rows),
        patch.object(repo.DecisionHistoryStore, "verify_payload_hashes_batch", autospec=True, side_effect=track_verify),
        repo.daily_brief_delivery_validation_scope(),
    ):
        with repo.daily_brief_delivery_validation_scope():
            first = _read_state(tmp_path)
        assert first["available"]
        assert cold_batches == [("lx", "US", [(MARKET_DATE, 0)])]
        assert warm_batches == []
        assert _read_state(tmp_path) == first
        assert normalized.call_count == 1
        assert warm_batches == [("lx", "US", [(MARKET_DATE, 0)])]


@pytest.mark.parametrize("changed", [False, True])
def test_unregistered_source_copy_cannot_borrow_observed_payload_hash(tmp_path, monkeypatch, changed):
    _confirmed_repeated_source(tmp_path)
    original = repo._history_raw

    def copied(**kwargs):
        value = deepcopy(original(**kwargs))
        if changed:
            value["strategy_summary"] = "different source content"
        return value

    monkeypatch.setattr(repo, "_history_raw", copied)
    result = _read_state(tmp_path)
    assert result["available"] is not changed
    if changed:
        assert result["reason"] == "state_invalid"


@pytest.mark.parametrize("column,value", [
    ("payload_hash", "tampered"), ("payload_json", "{}"),
    ("input_hash", "tampered"), ("input_json", "{}"),
])
def test_next_observation_still_rejects_storage_hash_corruption(tmp_path, column, value):
    import sqlite3

    from src.infrastructure.decision_history_sqlite import history_hash_read_scope, history_path

    _confirmed_repeated_source(tmp_path)
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["available"]
        with sqlite3.connect(history_path(tmp_path)) as connection:
            connection.execute("DROP TRIGGER decisions_no_update")
            connection.execute(f"UPDATE decisions SET {column}=?", (value,))
        result = _read_state(tmp_path)
        assert result["available"] is False
        assert result["reason"] == "state_invalid"


def test_external_process_write_is_visible_inside_read_scope(tmp_path):
    _, prepared = _confirmed_repeated_source(tmp_path)
    path = prepared
    scope = repo.DailyBriefReadScope(base=tmp_path, account="lx", market="US")
    assert _read_state(tmp_path, read_scope=scope)["available"]
    # An independent process atomically replaces the file between two observations.
    raw = json.loads(path.read_text())
    raw["days"][MARKET_DATE]["fixed_reports"].clear()
    raw["days"][MARKET_DATE]["alerted_candidates"].clear()
    code = (
        "import os, pathlib, sys; p=pathlib.Path(sys.argv[1]); "
        "q=p.with_suffix('.external'); q.write_text(sys.argv[2]); os.replace(q,p)"
    )
    subprocess.run([sys.executable, "-I", "-c", code, str(path), json.dumps(raw)], check=True)
    second = _read_state(tmp_path, read_scope=scope)
    assert second["available"] and second["state"]["days"][MARKET_DATE]["fixed_reports"] == {}


@pytest.mark.parametrize("fault", ["message", "identity", "source_changed", "source_missing", "database", "schema"])
def test_cached_day_never_authorizes_changed_or_missing_evidence(tmp_path, fault):
    persisted, prepared = _confirmed_repeated_source(tmp_path)
    path = prepared
    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["available"]
        if fault == "source_changed":
            replace_history_payload(tmp_path, {**persisted["brief"], "strategy_summary": "changed"})
        elif fault == "source_missing":
            delete_history_revision(tmp_path, revision=persisted["current_revision"])
        elif fault == "database":
            from src.infrastructure.decision_history_sqlite import history_path
            history_path(tmp_path).write_bytes(b"corrupted authoritative history")
        else:
            raw = json.loads(path.read_text())
            if fault == "identity":
                raw["account"] = "other"
            elif fault == "schema":
                raw["schema_version"] = "invalid"
            else:
                next(iter(raw["days"][MARKET_DATE]["fixed_reports"].values()))["rendered_message"] = "tampered"
            path.write_text(json.dumps(raw))
        rejected = _read_state(tmp_path)
        assert rejected["available"] is False and rejected["reason"] == "state_invalid"


def test_failed_validation_can_recover_without_leaking_prior_mutation(tmp_path):
    _, prepared = _confirmed_repeated_source(tmp_path)
    path = prepared
    original = path.read_bytes()
    with repo.daily_brief_delivery_validation_scope():
        initial = deepcopy(_read_state(tmp_path))
        path.write_text('{"schema_version": "broken"}')
        assert _read_state(tmp_path)["reason"] == "state_invalid"
        path.write_bytes(original)
        assert _read_state(tmp_path) == initial


def test_writer_lock_reads_fresh_and_attempt_confirmation_are_visible(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from src.application.notification_delivery_adapter import build_notification_transport_key

    persisted, path = _confirmed_repeated_source(tmp_path)
    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["available"]
        original_lock = repo._exclusive_lock
        external_target = "2026-07-21T11:00:00-04:00"

        @contextmanager
        def replace_before_lock(lock_path):
            raw = json.loads(path.read_text())
            # Simulate a different writer that finished before this lock acquisition.
            raw["days"][MARKET_DATE]["alerted_candidates"].clear()
            path.write_text(json.dumps(raw))
            with original_lock(lock_path):
                yield

        with monkeypatch.context() as patcher:
            patcher.setattr(repo, "_exclusive_lock", replace_before_lock)
            prepared = _prepare(
                tmp_path, run_id=persisted["brief"]["run_id"], delivery_kind="fixed_report",
                source_kind="successful_brief", revision=persisted["current_revision"],
                source_digest=persisted["current_brief_digest"], rendered_message="second fixed report",
                scheduled_target_market=external_target,
                candidate_identities=persisted["current_candidate_identities"],
            )
        assert _read_state(tmp_path)["state"]["days"][MARKET_DATE]["alerted_candidates"] == {}
        envelope = prepared["envelope"]
        identity = dict(base=tmp_path, account="lx", market="US", market_trading_date=MARKET_DATE,
                        delivery_key=envelope["delivery_key"], source_digest=envelope["source_digest"],
                        message_sha256=envelope["message_sha256"],
                        transport_idempotency_key=build_notification_transport_key(envelope["delivery_key"]))
        repo.record_daily_decision_brief_delivery_attempt(**identity, ambiguous=True)
        assert _read_state(tmp_path)["state"]["days"][MARKET_DATE]["fixed_reports"][external_target]["status"] == "ambiguous"
        repo.confirm_daily_decision_brief_delivery_v2(**identity)
        confirmed = _read_state(tmp_path)["state"]["days"][MARKET_DATE]["fixed_reports"][external_target]
        assert confirmed["status"] == "confirmed"
        assert confirmed["delivery_key"] == envelope["delivery_key"]
        assert confirmed["message_sha256"] == envelope["message_sha256"]


def test_notification_exception_discards_validation_scope(tmp_path, monkeypatch):
    from test_daily_decision_brief_notification_flow import _request, _run_flow

    def fail(_request, **_kwargs):
        assert repo._DELIVERY_VALIDATION.get() is not None
        raise OSError("controlled preparation failure")

    monkeypatch.setattr("src.application.multi_account_tick._prepare_daily_brief_notification", fail)
    with pytest.raises(OSError, match="controlled preparation failure"):
        _run_flow(_request(tmp_path, run_id="failed").request)
    assert repo._DELIVERY_VALIDATION.get() is None


def test_full_flow_normalizes_only_changed_days(tmp_path, monkeypatch):
    from daily_brief_history_fixtures import seed_delivery_history
    from test_daily_decision_brief_notification_flow import _patch_assembler, _patch_sender, _request, _run_flow

    seed_delivery_history(tmp_path, days=3)
    _patch_assembler(monkeypatch)
    sends = []
    _patch_sender(monkeypatch, calls=sends)
    day_counts = []
    original = repo._normalize_delivery_state

    def count(raw, **kwargs):
        day_counts.append(len(raw["days"]))
        return original(raw, **kwargs)

    monkeypatch.setattr(repo, "_normalize_delivery_state", count)
    assert _run_flow(_request(tmp_path, run_id="current").request) == 0
    assert day_counts == [3, 1, 1]
    assert len(sends) == 1
    assert repo._DELIVERY_VALIDATION.get() is None


@pytest.mark.parametrize("duplicate", [False, True])
def test_legacy_date_aliases_never_reuse_another_raw_days_hash(tmp_path, duplicate):
    persisted, path = _confirmed_repeated_source(tmp_path)
    raw = json.loads(path.read_text())
    confirmed = raw["days"].pop(MARKET_DATE)
    empty = deepcopy(confirmed)
    empty["fixed_reports"].clear()
    empty["alerted_candidates"].clear()
    if duplicate:
        raw["days"][MARKET_DATE] = empty
    raw["days"][MARKET_DATE + " "] = confirmed
    path.write_text(json.dumps(raw))
    with repo.daily_brief_delivery_validation_scope():
        first = _read_state(tmp_path)
        assert first["available"] and len(first["state"]["days"][MARKET_DATE]["fixed_reports"]) == 1
        raw["days"] = {MARKET_DATE: empty}
        path.write_text(json.dumps(raw))
        second = _read_state(tmp_path)
        assert second["available"] and second["state"]["days"][MARKET_DATE]["fixed_reports"] == {}
        target = "2026-07-21T11:00:00-04:00"
        _prepare(
            tmp_path, run_id=persisted["brief"]["run_id"], delivery_kind="fixed_report",
            source_kind="successful_brief", revision=persisted["current_revision"],
            source_digest=persisted["current_brief_digest"], rendered_message="new fixed report",
            scheduled_target_market=target,
        )
        persisted_day = json.loads(path.read_text())["days"][MARKET_DATE]
        assert set(persisted_day["fixed_reports"]) == {target}


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_legacy_render_metadata_keeps_full_validation_contract(tmp_path, number):
    import math

    persisted, _ = _confirmed_repeated_source(tmp_path)
    target = "2026-07-21T11:00:00-04:00"
    _prepare(
        tmp_path, run_id=persisted["brief"]["run_id"], delivery_kind="fixed_report",
        source_kind="successful_brief", revision=persisted["current_revision"],
        source_digest=persisted["current_brief_digest"], rendered_message="legacy metadata",
        scheduled_target_market=target, render_context={"metric": number},
    )
    with repo.daily_brief_delivery_validation_scope():
        for _ in range(2):
            result = _read_state(tmp_path)
            metric = result["state"]["days"][MARKET_DATE]["fixed_reports"][target]["render_context"]["metric"]
            assert result["available"] and not math.isfinite(metric)


def test_escaped_read_scopes_use_each_current_flow_and_leave_it_empty(tmp_path, monkeypatch):
    _confirmed_repeated_source(tmp_path)
    before = repo.DailyBriefReadScope(base=tmp_path, account="lx", market="US")
    observed = []
    original = repo._DeliveryValidation.normalize

    def normalize(self, *args, **kwargs):
        observed.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(repo._DeliveryValidation, "normalize", normalize)
    with repo.daily_brief_delivery_validation_scope():
        flow_a = repo._DELIVERY_VALIDATION.get()
        inside = repo.DailyBriefReadScope(base=tmp_path, account="lx", market="US")
        assert _read_state(tmp_path, read_scope=before)["available"]
        assert _read_state(tmp_path, read_scope=inside)["available"]
    assert flow_a._states == {}
    with repo.daily_brief_delivery_validation_scope():
        flow_b = repo._DELIVERY_VALIDATION.get()
        assert _read_state(tmp_path, read_scope=before)["available"]
        assert _read_state(tmp_path, read_scope=inside)["available"]
    assert observed == [flow_a, flow_a, flow_b, flow_b]
    assert flow_b._states == {} and before._validation._states == {} and inside._validation._states == {}


@pytest.mark.parametrize("fault", ["changed", "missing"])
def test_cached_v3_recovery_reobserves_its_successful_source(tmp_path, fault):
    from test_daily_decision_brief_recovery_repository import setup_recovery

    _, success, _ = setup_recovery(tmp_path)
    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["state"]["schema_version"].endswith("v3")
        if fault == "changed":
            replace_history_payload(tmp_path, {**success["brief"], "strategy_summary": "changed"})
        else:
            delete_history_revision(tmp_path, revision=success["current_revision"])
        assert _read_state(tmp_path)["reason"] == "state_invalid"


def test_two_populated_scopes_keep_distinct_delivery_content(tmp_path):
    from test_daily_decision_brief_repository_v2 import _brief

    scopes = [(tmp_path, "lx", "US"), (tmp_path, "sy", "US"),
              (tmp_path, "lx", "HK"), (tmp_path / "other", "lx", "US")]
    for index, (base, account, market) in enumerate(scopes):
        source = repo.persist_daily_decision_brief_success(
            base=base, brief=_brief(run_id=f"isolated-{index}", account=account, market=market),
        )
        repo.prepare_daily_decision_brief_delivery(
            base=base, account=account, market=market, market_trading_date=MARKET_DATE,
            run_id=f"isolated-{index}", delivery_kind="fixed_report", source_kind="successful_brief",
            revision=source["current_revision"], source_digest=source["current_brief_digest"],
            scheduled_target_market="2026-07-21T10:00:00-04:00", rendered_message=f"report-{index}",
        )
    with repo.daily_brief_delivery_validation_scope():
        for _ in range(2):
            for index, (base, account, market) in enumerate(scopes):
                result = _read_state(base, account=account, market=market)
                report = next(iter(result["state"]["days"][MARKET_DATE]["fixed_reports"].values()))
                assert report["rendered_message"] == f"report-{index}"


def test_cached_history_does_not_cross_base_account_or_market(tmp_path):
    _confirmed_repeated_source(tmp_path)
    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["available"]
        for overrides in ({"account": "other"}, {"market": "HK"}):
            result = _read_state(tmp_path, **overrides)
            assert result["available"] is False and result["reason"] == "not_found"
        assert _read_state(tmp_path / "other-instance")["reason"] == "not_found"
    scope = repo.DailyBriefReadScope(base=tmp_path, account="lx", market="US")
    with pytest.raises(ValueError, match="identity mismatch"):
        _read_state(tmp_path, market="HK", read_scope=scope)


def test_escape_mutations_across_readonly_and_locked_writers_never_pollute_cache_or_disk(tmp_path):
    from src.application.channels.feishu_notification_renderer import render_feishu_notification_card
    from src.application.notification_delivery_adapter import build_notification_transport_key
    from test_daily_decision_brief_recovery_repository import setup_recovery
    from test_daily_decision_brief_repository_v2 import _brief

    # Seed Day 1 (confirmed fixed with card + attribution render_context + pending recovery) and Day 2 (pending fixed).
    day1 = "2026-07-21"
    day2 = "2026-07-22"
    _failure, _success, _bound = setup_recovery(tmp_path)
    p1 = repo.persist_daily_decision_brief_success(
        base=tmp_path,
        brief={**_brief(run_id="escape-d1"), "market_trading_date": day1},
    )
    route_key = "a" * 64
    card1 = render_feishu_notification_card(
        markdown="# Day 1\n\nBody 1",
        fallback_text="# Day 1\n\nBody 1",
        fallback_open_id="ou_escape",
    )
    prep1 = repo.prepare_daily_decision_brief_delivery(
        base=tmp_path, account="lx", market="US", market_trading_date=day1,
        run_id=p1["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p1["current_revision"], source_digest=p1["current_brief_digest"],
        rendered_message="# Day 1\n\nBody 1", rendered_transport=card1,
        scheduled_target_market=f"{day1}T11:00:00-04:00",
        candidate_identities=p1["current_candidate_identities"],
        render_context={"attribution_route_key": route_key, "nested": [{"k": "v"}]},
        prepared_at_utc=f"{day1}T15:00:00+00:00",
    )
    env1 = prep1["envelope"]
    repo.confirm_daily_decision_brief_delivery_v2(
        base=tmp_path, account="lx", market="US", market_trading_date=day1,
        delivery_key=env1["delivery_key"], source_digest=env1["source_digest"],
        message_sha256=env1["message_sha256"],
        transport_idempotency_key=build_notification_transport_key(env1["delivery_key"]),
        confirmed_at_utc=f"{day1}T15:05:00+00:00",
        attribution_route_key=route_key,
    )
    p2 = repo.persist_daily_decision_brief_success(
        base=tmp_path,
        brief={**_brief(run_id="escape-d2"), "market_trading_date": day2},
    )
    card2 = render_feishu_notification_card(
        markdown="# Day 2\n\nBody 2",
        fallback_text="# Day 2\n\nBody 2",
        fallback_open_id="ou_escape",
    )
    prep2 = repo.prepare_daily_decision_brief_delivery(
        base=tmp_path, account="lx", market="US", market_trading_date=day2,
        run_id=p2["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p2["current_revision"], source_digest=p2["current_brief_digest"],
        rendered_message="# Day 2\n\nBody 2", rendered_transport=card2,
        scheduled_target_market=f"{day2}T10:00:00-04:00",
        candidate_identities=p2["current_candidate_identities"],
        render_context={"nested": ["orig"]},
        prepared_at_utc=f"{day2}T14:00:00+00:00",
    )
    env2 = prep2["envelope"]
    baseline = deepcopy(_read_state(tmp_path))

    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path) == baseline

        # 1. Mutate list_pending_legacy_daily_brief_deliveries nested fields.
        pending = repo.list_pending_legacy_daily_brief_deliveries(
            base=tmp_path, account="lx", market="US", market_trading_date=day2,
            now_utc=f"{day2}T14:05:00+00:00",
        )
        assert len(pending) == 1
        pending[0]["candidate_identities"].append("mutated")
        pending[0]["rendered_transport"]["transport"]["content"]["body"]["elements"][0]["content"] = "MUTATED"
        pending[0]["render_context"]["nested"].append("mutated")

        # 2. Mutate read_confirmed_attribution_render_context nested structures.
        ctx = repo.read_confirmed_attribution_render_context(base=tmp_path, account="lx", market="US")
        assert ctx["attribution_route_key"] == route_key
        ctx["nested"].append({"mutated": True})

        # 3. Mutate read_daily_decision_brief_recovery_report nested structures.
        rec = repo.read_daily_decision_brief_recovery_report(
            base=tmp_path, account="lx", market="US", market_trading_date=day1,
            now_utc=_bound["bound_at_utc"],
        )
        assert rec["available"] is True
        rec["recovery"]["diff"]["injected"] = True
        rec["recovery"]["render_limits"]["injected"] = True
        rec["recovery"]["candidate_identities"].append("mutated")
        rec["candidate_identities"].append("mutated")

        # 4. Mutate _locked_delivery_envelope writer return envelopes.
        id2 = dict(
            base=tmp_path, account="lx", market="US", market_trading_date=day2,
            delivery_key=env2["delivery_key"], source_digest=env2["source_digest"],
            message_sha256=env2["message_sha256"],
            transport_idempotency_key=build_notification_transport_key(env2["delivery_key"]),
        )
        validated = repo.validate_daily_decision_brief_delivery_identity(**id2)
        validated["envelope"]["rendered_transport"]["transport"]["content"]["body"]["elements"][0]["content"] = "MUTATED2"
        attempted = repo.record_daily_decision_brief_delivery_attempt(**id2, ambiguous=True, attempted_at_utc=f"{day2}T14:06:00+00:00")
        attempted["envelope"]["render_context"]["nested"].append("mutated-attempt")
        reconciled = repo.reconcile_daily_decision_brief_delivery_resolution(
            **id2, resolution="failed", resolved_at_utc=f"{day2}T14:07:00+00:00", dry_run=True,
        )
        reconciled["envelope"]["candidate_identities"].append("mutated-reconcile")

        # Same-scope re-read of Day 1 must remain completely untouched.
        reread = _read_state(tmp_path)
        assert reread["state"]["days"][day1] == baseline["state"]["days"][day1]

        # Writing Day 2 via confirm_v2 must persist untouched Day 1 bytes on disk.
        confirmed = repo.confirm_daily_decision_brief_delivery_v2(**id2, confirmed_at_utc=f"{day2}T14:08:00+00:00")
        confirmed["envelope"]["render_context"]["nested"].append("mutated-confirm")

    # Fresh scope readback must match untouched Day 1 and valid confirmed Day 2.
    fresh = _read_state(tmp_path)
    assert fresh["available"] is True
    assert fresh["state"]["days"][day1] == baseline["state"]["days"][day1]
    assert fresh["state"]["days"][day2]["fixed_reports"][f"{day2}T10:00:00-04:00"]["render_context"] == {"nested": ["orig"]}


def test_cross_schema_version_isolation_and_bidirectional_switching(tmp_path):
    from test_daily_decision_brief_recovery_repository import setup_recovery
    from test_daily_decision_brief_repository_v2 import _brief

    # Case A: Cache valid v3 with non-empty recovery_reports -> downgrade top-level to v2 -> rejected; restore v3 -> recovers.
    setup_recovery(tmp_path)
    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    original_v3 = path.read_bytes()
    with repo.daily_brief_delivery_validation_scope():
        first = _read_state(tmp_path)
        assert first["available"] and first["state"]["schema_version"] == repo.DELIVERY_STATE_V3
        downgraded = json.loads(original_v3.decode("utf-8"))
        downgraded["schema_version"] = repo.DELIVERY_STATE_SCHEMA_VERSION
        path.write_text(json.dumps(downgraded), encoding="utf-8")
        rejected = _read_state(tmp_path)
        assert rejected["available"] is False
        assert rejected["reason"] == "state_invalid"
        assert "invalid recovery collection" in rejected["error"]
        path.write_bytes(original_v3)
        recovered = _read_state(tmp_path)
        assert recovered == first

    # Case B: Cache valid v2 across 2 days -> upgrade to v3 -> all historical days receive recovery_reports: {}.
    base2 = tmp_path / "upgrade"
    day1, day2 = "2026-07-21", "2026-07-22"
    p1 = repo.persist_daily_decision_brief_success(base=base2, brief={**_brief(run_id="up-1"), "market_trading_date": day1})
    repo.prepare_daily_decision_brief_delivery(
        base=base2, account="lx", market="US", market_trading_date=day1,
        run_id=p1["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p1["current_revision"], source_digest=p1["current_brief_digest"],
        rendered_message="d1", scheduled_target_market=f"{day1}T10:00:00-04:00",
    )
    p2 = repo.persist_daily_decision_brief_success(base=base2, brief={**_brief(run_id="up-2"), "market_trading_date": day2})
    repo.prepare_daily_decision_brief_delivery(
        base=base2, account="lx", market="US", market_trading_date=day2,
        run_id=p2["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p2["current_revision"], source_digest=p2["current_brief_digest"],
        rendered_message="d2", scheduled_target_market=f"{day2}T10:00:00-04:00",
    )
    path2 = repo._delivery_path(base2.resolve(), "lx", "US")
    with repo.daily_brief_delivery_validation_scope():
        v2_state = _read_state(base2)
        assert v2_state["available"] and v2_state["state"]["schema_version"] == repo.DELIVERY_STATE_SCHEMA_VERSION
        assert "recovery_reports" not in v2_state["state"]["days"][day1]
        upgraded = json.loads(path2.read_text(encoding="utf-8"))
        upgraded["schema_version"] = repo.DELIVERY_STATE_V3
        path2.write_text(json.dumps(upgraded), encoding="utf-8")
        warm_v3 = _read_state(base2)
    cold_v3 = _read_state(base2)
    assert warm_v3 == cold_v3
    assert warm_v3["state"]["days"][day1]["recovery_reports"] == {}
    assert warm_v3["state"]["days"][day2]["recovery_reports"] == {}


def test_empty_dependencies_short_circuit_before_opening_sqlite(tmp_path, monkeypatch):
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore

    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "schema_version": repo.DELIVERY_STATE_SCHEMA_VERSION,
            "account": "lx",
            "market": "US",
            "days": {},
        }),
        encoding="utf-8",
    )
    connect_calls = []
    original_connect = DecisionHistoryStore.connect

    def tracked_connect(store, **kwargs):
        connect_calls.append(kwargs)
        return original_connect(store, **kwargs)

    monkeypatch.setattr(DecisionHistoryStore, "connect", tracked_connect)
    with repo.daily_brief_delivery_validation_scope():
        assert _read_state(tmp_path)["available"] is True
        assert _read_state(tmp_path)["available"] is True
    assert connect_calls == []


def test_combo_batch_snapshot_mode_does_not_reopen_sqlite_after_capture(tmp_path, monkeypatch):
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore

    persisted, _ = _confirmed_repeated_source(tmp_path)
    original_snapshot_rows = DecisionHistoryStore.snapshot_rows
    original_connect = DecisionHistoryStore.connect
    connect_count = 0

    def tracked_connect(store, **kwargs):
        nonlocal connect_count
        connect_count += 1
        return original_connect(store, **kwargs)

    def snapshot_then_mutate(store, *, account, market, market_dates):
        snap = original_snapshot_rows(store, account=account, market=market, market_dates=market_dates)
        # Externally mutate SQLite AFTER capture() and BEFORE batch consumption.
        replace_history_payload(tmp_path, {**persisted["brief"], "strategy_summary": "post-capture-change"})
        return snap

    monkeypatch.setattr(DecisionHistoryStore, "connect", tracked_connect)
    monkeypatch.setattr(DecisionHistoryStore, "snapshot_rows", snapshot_then_mutate)
    with repo.daily_brief_delivery_validation_scope():
        batch = repo.read_combo_candidate_exposures_batch(
            base=tmp_path, account="lx", market="US", market_trading_dates=[MARKET_DATE],
        )
    assert batch[MARKET_DATE]["complete"] is True
    assert connect_count == 1  # Only snapshot_rows opened SQLite; consumption never reopened it.

    # Next independent observation immediately observes the post-capture SQLite change.
    monkeypatch.setattr(DecisionHistoryStore, "snapshot_rows", original_snapshot_rows)
    fresh = _read_state(tmp_path)
    assert fresh["available"] is False and fresh["reason"] == "state_invalid"


def test_cold_and_warm_dual_fault_ordering_nonfinite_cutoff_and_audit_events(tmp_path):
    import sqlite3
    from contextlib import closing
    import src.application.multi_tick_audit as audit
    from src.infrastructure.decision_history_sqlite import DecisionHistoryError, history_hash_read_scope, history_path
    from test_daily_brief_phase_timing import RunLog
    from test_daily_decision_brief_repository_v2 import _brief

    day1, day2 = "2026-07-21", "2026-07-22"

    def _seed_two_days(base: Path) -> tuple[dict, dict, Path]:
        p1 = repo.persist_daily_decision_brief_success(base=base, brief={**_brief(run_id="df-1"), "market_trading_date": day1})
        p2 = repo.persist_daily_decision_brief_success(base=base, brief={**_brief(run_id="df-2"), "market_trading_date": day2})
        repo.prepare_daily_decision_brief_delivery(
            base=base, account="lx", market="US", market_trading_date=day1,
            run_id=p1["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
            revision=p1["current_revision"], source_digest=p1["current_brief_digest"],
            rendered_message="day1-msg", scheduled_target_market=f"{day1}T10:00:00-04:00",
        )
        repo.prepare_daily_decision_brief_delivery(
            base=base, account="lx", market="US", market_trading_date=day2,
            run_id=p2["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
            revision=p2["current_revision"], source_digest=p2["current_brief_digest"],
            rendered_message="day2-msg", scheduled_target_market=f"{day2}T10:00:00-04:00",
        )
        return p1, p2, repo._delivery_path(base.resolve(), "lx", "US")

    # Cold dual fault (a): Day 1 collection corrupt + Day 2 references SQLite + DB missing -> Day 1 collection error first.
    b_cold_a = tmp_path / "cold_a"
    _, _, path_a = _seed_two_days(b_cold_a)
    raw_a = json.loads(path_a.read_text(encoding="utf-8"))
    raw_a["days"][day1]["fixed_reports"] = "not-a-mapping"
    path_a.write_text(json.dumps(raw_a), encoding="utf-8")
    history_path(b_cold_a).unlink()
    res_a = _read_state(b_cold_a)
    assert res_a["reason"] == "state_invalid" and "collections are invalid" in res_a["error"]

    # Cold dual fault (b): Row 1 payload_hash corrupt + Row 2 bad UTF-8 TEXT -> Row 1 history_content_corrupt first.
    b_cold_b = tmp_path / "cold_b"
    _seed_two_days(b_cold_b)
    with closing(sqlite3.connect(history_path(b_cold_b))) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day1,))
        conn.execute("UPDATE decisions SET scope_json = CAST(x'80' AS TEXT) WHERE market_date = ?", (day2,))
        conn.commit()
    res_b = _read_state(b_cold_b)
    assert res_b["reason"] == "state_invalid" and "history_content_corrupt" in res_b["error"]

    # Warm dual fault (a): Day 1 changed collection corrupt + Day 2 unchanged SQLite corrupt -> outer delivery_observation error, zero history_validate!
    b_warm_a = tmp_path / "warm_a"
    _, _, path_wa = _seed_two_days(b_warm_a)
    log_wa = RunLog()
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b_warm_a)["available"] is True
        raw_wa = json.loads(path_wa.read_text(encoding="utf-8"))
        raw_wa["days"][day1]["fixed_reports"] = "broken-collection"
        path_wa.write_text(json.dumps(raw_wa), encoding="utf-8")
        with closing(sqlite3.connect(history_path(b_warm_a))) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day2,))
            conn.commit()
        with audit.daily_brief_timing_scope(runlog=log_wa, account="lx", market="US"):
            res_wa = _read_state(b_warm_a)
    assert res_wa["reason"] == "state_invalid" and "history_content_corrupt" in res_wa["error"]
    phases_wa = [(e["data"]["phase"], e["status"]) for e in log_wa.events]
    assert ("history_validate", "start") not in phases_wa
    assert ("delivery_observation", "error") in phases_wa

    # Warm mixed non-finite (b1): Day 1 NaN + Day 2 DB corrupt -> enters history_validate before failing!
    b_nf1 = tmp_path / "nf1"
    _, _, path_nf1 = _seed_two_days(b_nf1)
    orig_nf1_bytes = path_nf1.read_bytes()
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b_nf1)["available"] is True
        raw_nf1 = json.loads(orig_nf1_bytes.decode("utf-8"))
        raw_nf1["days"][day1]["fixed_reports"][f"{day1}T10:00:00-04:00"]["render_context"]["m"] = float("nan")
        path_nf1.write_text(json.dumps(raw_nf1), encoding="utf-8")
        with closing(sqlite3.connect(history_path(b_nf1))) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            orig_d2_hash = conn.execute("SELECT payload_hash FROM decisions WHERE market_date = ?", (day2,)).fetchone()[0]
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day2,))
            conn.commit()
        log_nf1 = RunLog()
        with audit.daily_brief_timing_scope(runlog=log_nf1, account="lx", market="US"):
            res_nf1 = _read_state(b_nf1)
        assert res_nf1["reason"] == "state_invalid" and "history_content_corrupt" in res_nf1["error"]
        obs_events = [(e["data"]["phase"], e["status"]) for e in log_nf1.events if e["data"]["phase"] in {"delivery_observation", "history_validate"}]
        assert obs_events == [
            ("delivery_observation", "start"),
            ("history_validate", "start"),
            ("history_validate", "error"),
            ("delivery_observation", "error"),
        ]

        # (b2) Overlay Day 1 rendered_message mismatch -> Day 1 message error reported FIRST (not Day 2 DB error).
        raw_nf1["days"][day1]["fixed_reports"][f"{day1}T10:00:00-04:00"]["rendered_message"] = "tampered-msg"
        path_nf1.write_text(json.dumps(raw_nf1), encoding="utf-8")
        res_nf2 = _read_state(b_nf1)
        assert res_nf2["reason"] == "state_invalid" and "message digest mismatch" in res_nf2["error"]

        # (b4) Repair DB + restore original file -> clean recovery on next read!
        with closing(sqlite3.connect(history_path(b_nf1))) as conn:
            conn.execute("UPDATE decisions SET payload_hash = ? WHERE market_date = ?", (orig_d2_hash, day2))
            conn.commit()
        path_nf1.write_bytes(orig_nf1_bytes)
        assert _read_state(b_nf1)["available"] is True

    # (b3) Reverse order: Day 1 finite reusable + Day 1 DB corrupt + Day 2 NaN -> outer delivery_observation error, zero history_validate!
    b_nf3 = tmp_path / "nf3"
    _, _, path_nf3 = _seed_two_days(b_nf3)
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b_nf3)["available"] is True
        raw_nf3 = json.loads(path_nf3.read_text(encoding="utf-8"))
        raw_nf3["days"][day2]["fixed_reports"][f"{day2}T10:00:00-04:00"]["render_context"]["m"] = float("nan")
        path_nf3.write_text(json.dumps(raw_nf3), encoding="utf-8")
        with closing(sqlite3.connect(history_path(b_nf3))) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day1,))
            conn.commit()
        log_nf3 = RunLog()
        with audit.daily_brief_timing_scope(runlog=log_nf3, account="lx", market="US"):
            res_nf3 = _read_state(b_nf3)
        assert res_nf3["reason"] == "state_invalid" and "history_content_corrupt" in res_nf3["error"]
        obs_events3 = [(e["data"]["phase"], e["status"]) for e in log_nf3.events if e["data"]["phase"] in {"delivery_observation", "history_validate"}]
        assert obs_events3 == [("delivery_observation", "start"), ("delivery_observation", "error")]

    # Warm batch fallback end-to-end: Row 1 healthy + Row 2 bad UTF-8 TEXT -> DecisionHistoryError(history_database_error), repair -> recovers!
    b_utf8 = tmp_path / "warm_utf8"
    _seed_two_days(b_utf8)
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b_utf8)["available"] is True
        with closing(sqlite3.connect(history_path(b_utf8))) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            orig_scope = conn.execute("SELECT scope_json FROM decisions WHERE market_date = ?", (day2,)).fetchone()[0]
            conn.execute("UPDATE decisions SET scope_json = CAST(x'80' AS TEXT) WHERE market_date = ?", (day2,))
            conn.commit()
        with pytest.raises(DecisionHistoryError, match="history_database_error") as exc_info:
            _read_state(b_utf8)
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
        with closing(sqlite3.connect(history_path(b_utf8))) as conn:
            conn.execute("UPDATE decisions SET scope_json = ? WHERE market_date = ?", (orig_scope, day2))
            conn.commit()
        assert _read_state(b_utf8)["available"] is True


def test_raw_payload_hash_change_revalidates_rejecting_business_change_and_passing_excluded_run_id(tmp_path):
    import sqlite3
    from contextlib import closing
    from src.infrastructure.decision_history_sqlite import canonical_json, content_hash, history_hash_read_scope, history_path

    persisted, _ = _confirmed_repeated_source(tmp_path)
    normalize_calls = []
    original_norm = repo._normalize_delivery_state

    def counted_norm(*args, **kwargs):
        normalize_calls.append(1)
        return original_norm(*args, **kwargs)

    with (
        history_hash_read_scope(),
        repo.daily_brief_delivery_validation_scope(),
        patch.object(repo, "_normalize_delivery_state", side_effect=counted_norm),
    ):
        first = _read_state(tmp_path)
        assert first["available"] is True
        assert len(normalize_calls) == 1

        # (d2) Excluded field change on ordinary fixed_report: update payload.run_id + column run_id + canonical payload_hash.
        updated_brief = {**persisted["brief"], "run_id": "run-excluded-changed"}
        encoded = canonical_json(updated_brief)
        new_hash = content_hash(updated_brief)
        with closing(sqlite3.connect(history_path(tmp_path))) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute(
                "UPDATE decisions SET run_id = ?, payload_json = ?, payload_hash = ?, input_json = ?, input_hash = ?",
                ("run-excluded-changed", encoded, new_hash, encoded, new_hash),
            )
            conn.commit()
        second = _read_state(tmp_path)
        assert second["available"] is True
        assert len(normalize_calls) == 2
        report = next(iter(second["state"]["days"][MARKET_DATE]["fixed_reports"].values()))
        assert report["source_run_id"] == "run-excluded-changed"

        # (d1) Business field change (strategy_summary): forces re-validation and rejects with source digest mismatch.
        mutated_brief = {**updated_brief, "strategy_summary": "business-field-mutated"}
        mutated_encoded = canonical_json(mutated_brief)
        mutated_hash = content_hash(mutated_brief)
        with closing(sqlite3.connect(history_path(tmp_path))) as conn:
            conn.execute(
                "UPDATE decisions SET payload_json = ?, payload_hash = ?, input_json = ?, input_hash = ?",
                (mutated_encoded, mutated_hash, mutated_encoded, mutated_hash),
            )
            conn.commit()
        third = _read_state(tmp_path)
        assert third["available"] is False
        assert third["reason"] == "state_invalid"
        assert "source digest mismatch" in third["error"]
        assert len(normalize_calls) == 3


def test_warm_unchanged_delivery_read_executes_zero_json_loads_under_hash_scope(tmp_path):
    from src.infrastructure.decision_history_sqlite import history_hash_read_scope

    _confirmed_repeated_source(tmp_path)
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        first = _read_state(tmp_path)
        assert first["available"] is True
        with patch.object(json, "loads", wraps=json.loads) as mocked_loads:
            second = _read_state(tmp_path)
        assert second == first
        assert mocked_loads.call_count == 0


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, pytest.importorskip("asyncio").CancelledError])
def test_cancellation_propagates_and_cleans_up_all_validation_and_hash_scopes(tmp_path, monkeypatch, exc_cls):
    from src.infrastructure.decision_history_sqlite import (
        _CANONICAL_HISTORY_HASHES,
        _VERIFIED_HISTORY_ROW_PROOFS,
        DecisionHistoryStore,
        history_hash_read_scope,
    )

    _confirmed_repeated_source(tmp_path)
    with pytest.raises(exc_cls):
        with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
            assert _read_state(tmp_path)["available"] is True
            monkeypatch.setattr(
                DecisionHistoryStore,
                "verify_payload_hashes_batch",
                lambda *a, **kw: (_ for _ in ()).throw(exc_cls()),
            )
            _read_state(tmp_path)

    assert repo._DELIVERY_VALIDATION.get() is None
    assert repo._BRIEF_HISTORY_OBSERVATION.get() is None
    assert _CANONICAL_HISTORY_HASHES.get() is None
    assert _VERIFIED_HISTORY_ROW_PROOFS.get() is None


def test_reverse_ordered_days_and_post_write_file_hit_preserve_file_day_order(tmp_path):
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore, history_hash_read_scope
    from test_daily_decision_brief_repository_v2 import _brief

    day1, day2 = "2026-07-21", "2026-07-22"
    p1 = repo.persist_daily_decision_brief_success(base=tmp_path, brief={**_brief(run_id="ord-1"), "market_trading_date": day1})
    p2 = repo.persist_daily_decision_brief_success(base=tmp_path, brief={**_brief(run_id="ord-2"), "market_trading_date": day2})
    repo.prepare_daily_decision_brief_delivery(
        base=tmp_path, account="lx", market="US", market_trading_date=day1,
        run_id=p1["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p1["current_revision"], source_digest=p1["current_brief_digest"],
        rendered_message="d1", scheduled_target_market=f"{day1}T10:00:00-04:00",
    )
    repo.prepare_daily_decision_brief_delivery(
        base=tmp_path, account="lx", market="US", market_trading_date=day2,
        run_id=p2["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p2["current_revision"], source_digest=p2["current_brief_digest"],
        rendered_message="d2", scheduled_target_market=f"{day2}T10:00:00-04:00",
    )
    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    raw = json.loads(path.read_text(encoding="utf-8"))
    # Write days in reverse chronological order [day2, day1].
    raw["days"] = {day2: raw["days"][day2], day1: raw["days"][day1]}
    path.write_text(json.dumps(raw), encoding="utf-8")

    observed_orders = []
    original_verify = DecisionHistoryStore.verify_payload_hashes_batch

    def track_verify(store, *, account, market, keys, conn=None):
        key_list = list(keys)
        observed_orders.append(key_list)
        return original_verify(store, account=account, market=market, keys=key_list, conn=conn)

    with (
        history_hash_read_scope(),
        repo.daily_brief_delivery_validation_scope(),
        patch.object(DecisionHistoryStore, "verify_payload_hashes_batch", autospec=True, side_effect=track_verify),
    ):
        assert _read_state(tmp_path)["available"] is True
        # Modify only day2 (first in file), keeping day1 unchanged, so `current` inserts day1 before day2!
        raw["days"][day2]["pending_candidates"] = {}
        raw["days"][day2]["fixed_reports"][f"{day2}T10:00:00-04:00"]["render_context"] = {"touch": 1}
        path.write_text(json.dumps(raw), encoding="utf-8")
        assert _read_state(tmp_path)["available"] is True
        # Now hit file_sha256 fast path: verification order MUST still match file_day_order [day2, day1]!
        assert _read_state(tmp_path)["available"] is True
    assert observed_orders[-1] == [(day2, 0), (day1, 0)]


def test_repository_readback_handles_string_funds_nonfinite_and_sqlite_blob_columns(tmp_path):
    import sqlite3
    from contextlib import closing
    from src.infrastructure.decision_history_sqlite import canonical_json, content_hash, history_hash_read_scope, history_path
    from test_daily_decision_brief_repository_v2 import _brief

    # 1. Canonical SQLite row with string funds ("12.5", "NaN", "1e999") reads cleanly cold & warm.
    b1 = tmp_path / "funds"
    persisted = repo.persist_daily_decision_brief_success(
        base=b1, brief={**_brief(run_id="funds-e2e"), "funds": {"cash_total_cny": 12.5}},
    )
    repo.prepare_daily_decision_brief_delivery(
        base=b1, account="lx", market="US", market_trading_date=MARKET_DATE,
        run_id=persisted["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=persisted["current_revision"], source_digest=persisted["current_brief_digest"],
        rendered_message="funds-ok", scheduled_target_market=f"{MARKET_DATE}T10:00:00-04:00",
    )
    # Replace stored payload with string values whose normalized business digest matches!
    mutated = deepcopy(persisted["brief"])
    mutated["funds"] = {"cash_total_cny": "12.5", "cash_secured_total_cny": "NaN", "option_opening_available_cny": "1e999"}
    # Prepare fresh envelope against mutated brief's digest so digest matches cleanly.
    b2 = tmp_path / "funds_str"
    p_str = repo.persist_daily_decision_brief_success(
        base=b2,
        brief={
            **_brief(run_id="funds-str-e2e"),
            "funds": {"cash_total_cny": 12.5, "cash_secured_total_cny": None, "option_opening_available_cny": None},
        },
    )
    repo.prepare_daily_decision_brief_delivery(
        base=b2, account="lx", market="US", market_trading_date=MARKET_DATE,
        run_id=p_str["brief"]["run_id"], delivery_kind="fixed_report", source_kind="successful_brief",
        revision=p_str["current_revision"], source_digest=p_str["current_brief_digest"],
        rendered_message="funds-str-ok", scheduled_target_market=f"{MARKET_DATE}T10:00:00-04:00",
    )
    str_payload = {
        **p_str["brief"],
        "funds": {"cash_total_cny": "12.5", "cash_secured_total_cny": "NaN", "option_opening_available_cny": "-Infinity"},
    }
    enc = canonical_json(str_payload)
    h = content_hash(str_payload)
    with closing(sqlite3.connect(history_path(b2))) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute("UPDATE decisions SET payload_json = ?, payload_hash = ?, input_json = ?, input_hash = ?", (enc, h, enc, h))
        conn.commit()
    repo._VALIDATED_BRIEF_CACHE.clear()
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b2)["available"] is True
        assert _read_state(b2)["available"] is True

    # 2. SQLite BLOB end-to-end repository behavior: valid BLOB passes; scope_json mismatch -> history_scope_corrupt; non-UTF-8 -> UnicodeDecodeError.
    b3 = tmp_path / "blob_repo"
    _confirmed_repeated_source(b3)
    with closing(sqlite3.connect(history_path(b3))) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute("UPDATE decisions SET scope_json = CAST(scope_json AS BLOB)")
        conn.commit()
    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        assert _read_state(b3)["available"] is True
        assert _read_state(b3)["available"] is True
        with closing(sqlite3.connect(history_path(b3))) as conn:
            conn.execute("UPDATE decisions SET scope_json = CAST('{\"a\":1}' AS BLOB)")
            conn.commit()
        bad_scope = _read_state(b3)
        assert bad_scope["available"] is False and "history_scope_corrupt" in bad_scope["error"]
        with closing(sqlite3.connect(history_path(b3))) as conn:
            conn.execute("UPDATE decisions SET scope_json = CAST(x'80' AS BLOB)")
            conn.commit()
        with pytest.raises(UnicodeDecodeError):
            _read_state(b3)


@pytest.mark.parametrize("use_scope", [False, True])
def test_prefetch_skips_overflow_revision_so_v2_and_structural_errors_fire_first(tmp_path, use_scope):
    from contextlib import nullcontext
    import src.application.multi_tick_audit as audit
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore, history_path
    from test_daily_brief_phase_timing import RunLog

    # Create an empty valid SQLite DB so connection succeeds.
    store = DecisionHistoryStore(history_path(tmp_path))
    with store.connect(write=True):
        pass

    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    path.parent.mkdir(parents=True, exist_ok=True)
    scope_ctx = repo.daily_brief_delivery_validation_scope if use_scope else nullcontext

    # Case 1: v2 with non-empty recovery_reports containing revision = 2**63 -> must return state_invalid / invalid recovery collection, NOT OverflowError.
    payload_v2 = {
        "schema_version": repo.DELIVERY_STATE_SCHEMA_VERSION,
        "account": "lx",
        "market": "US",
        "days": {
            MARKET_DATE: {
                "fixed_reports": {},
                "pending_candidates": {},
                "alerted_candidates": {},
                "recovery_reports": {"2026-07-21T10:00:00-04:00": {"revision": 1 << 63}},
            }
        },
    }
    path.write_text(json.dumps(payload_v2), encoding="utf-8")
    log = RunLog()
    with scope_ctx(), audit.daily_brief_timing_scope(runlog=log, account="lx", market="US"):
        res = _read_state(tmp_path)
    assert res["available"] is False
    assert res["reason"] == "state_invalid"
    assert "invalid recovery collection" in res["error"]
    phases = [(e["data"]["phase"], e["status"]) for e in log.events]
    assert ("history_validate", "start") in phases and ("history_validate", "error") in phases

    # Case 2: Two days — Day 1 collection corrupt + Day 2 overflow revision -> Day 1 collection error fires first.
    payload_two = {
        "schema_version": repo.DELIVERY_STATE_SCHEMA_VERSION,
        "account": "lx",
        "market": "US",
        "days": {
            "2026-07-21": {"fixed_reports": "broken", "pending_candidates": {}, "alerted_candidates": {}},
            "2026-07-22": {
                "fixed_reports": {},
                "pending_candidates": {},
                "alerted_candidates": {},
                "recovery_reports": {"2026-07-22T10:00:00-04:00": {"revision": 1 << 63}},
            },
        },
    }
    path.write_text(json.dumps(payload_two), encoding="utf-8")
    with scope_ctx():
        res2 = _read_state(tmp_path)
    assert res2["available"] is False and "collections are invalid" in res2["error"]

    # Case 3: Boundary max valid SQLite int64 (2**63 - 1) in alerted_candidates -> no OverflowError, reports missing revision.
    payload_max = {
        "schema_version": repo.DELIVERY_STATE_SCHEMA_VERSION,
        "account": "lx",
        "market": "US",
        "days": {
            MARKET_DATE: {
                "fixed_reports": {},
                "pending_candidates": {},
                "alerted_candidates": {
                    "candidate:v1:lx:US:NVDA:sell_put": {
                        "revision": (1 << 63) - 1,
                        "brief_digest": "a" * 64,
                        "delivery_key": "k",
                        "confirmed_at_utc": "2026-07-21T15:00:00+00:00",
                        "via": "fixed_report",
                    }
                },
            }
        },
    }
    path.write_text(json.dumps(payload_max), encoding="utf-8")
    with scope_ctx():
        res3 = _read_state(tmp_path)
    assert res3["available"] is False and "missing revision" in res3["error"]


def test_cold_prefetch_does_not_fallback_after_transaction_rollback(tmp_path, monkeypatch):
    import sqlite3
    from src.infrastructure.decision_history_sqlite import DecisionHistoryError, DecisionHistoryStore

    _confirmed_repeated_source(tmp_path)
    get_calls = []
    original_get = DecisionHistoryStore.get

    def tracked_get(store, *args, **kwargs):
        get_calls.append((args, kwargs))
        return original_get(store, *args, **kwargs)

    def rollback_and_fail(store, *, account, market, keys, conn=None):
        assert conn is not None and conn.in_transaction
        conn.rollback()
        raise sqlite3.OperationalError("simulated cold prefetch rollback")

    monkeypatch.setattr(DecisionHistoryStore, "get", tracked_get)
    monkeypatch.setattr(DecisionHistoryStore, "get_rows_batch", rollback_and_fail)

    with pytest.raises(DecisionHistoryError, match="history_database_error") as exc_info:
        _read_state(tmp_path)
    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert get_calls == []


def test_feishu_lone_surrogate_preserves_prepare_and_read_error_boundaries(tmp_path):
    import hashlib
    from src.application.channels.feishu_notification_renderer import render_feishu_notification_card

    artifact = tmp_path / "failure.json"
    artifact.write_text('{"reason":"failure"}', encoding="utf-8")
    card = render_feishu_notification_card(
        markdown="# 标题\n\n内容",
        fallback_text="failure msg",
        fallback_open_id="ou_surrogate",
    )
    surrogate_card = deepcopy(card)
    surrogate_card["render_meta"]["source_sha256"] = "\ud800"

    # Prepare boundary: fixed_failure must still fail with plain-text ValueError BEFORE envelope SHA-256 UnicodeEncodeError.
    with pytest.raises(ValueError, match="fixed_failure must remain a plain-text notification"):
        repo.prepare_daily_decision_brief_delivery(
            base=tmp_path,
            account="lx",
            market="US",
            market_trading_date=MARKET_DATE,
            run_id="surrogate-fail",
            delivery_kind="fixed_failure",
            source_kind="scan_failure",
            source_digest=hashlib.sha256(artifact.read_bytes()).hexdigest(),
            source_reference="failure.json",
            rendered_message="failure msg",
            rendered_transport=surrogate_card,
            scheduled_target_market=f"{MARKET_DATE}T10:00:00-04:00",
        )

    # Read boundary: persisted JSON with escaped lone surrogate \ud800 must propagate UnicodeEncodeError (NOT state_invalid).
    persisted, path = _confirmed_repeated_source(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    target, env = next(iter(raw["days"][MARKET_DATE]["fixed_reports"].items()))
    read_card = render_feishu_notification_card(
        markdown="# 读端测试",
        fallback_text=env["rendered_message"],
        fallback_open_id="ou_surrogate_read",
    )
    read_card["render_meta"]["source_sha256"] = "\ud800"
    env["rendered_transport"] = read_card
    env["rendered_transport_sha256"] = "0" * 64
    path.write_text(json.dumps(raw, ensure_ascii=True), encoding="utf-8")
    with pytest.raises(UnicodeEncodeError):
        _read_state(tmp_path)


def test_surviving_read_scope_clears_file_states_on_prefetch_cancel_bad_json_and_missing_file(tmp_path, monkeypatch):
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore, history_hash_read_scope

    _confirmed_repeated_source(tmp_path)
    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    original_bytes = path.read_bytes()
    scope = repo.DailyBriefReadScope(base=tmp_path, account="lx", market="US")

    with history_hash_read_scope():
        # 1. Warm up explicit scope -> _file_states populated.
        first = _read_state(tmp_path, read_scope=scope)
        assert first["available"] is True
        assert len(scope._validation._file_states) == 1

        # 2. Modify day so prefetch runs, inject KeyboardInterrupt during prefetch -> _file_states MUST be cleared.
        modified = json.loads(original_bytes.decode("utf-8"))
        modified["days"][MARKET_DATE]["pending_candidates"] = {}
        next(iter(modified["days"][MARKET_DATE]["fixed_reports"].values()))["render_context"] = {"k": "changed"}
        path.write_text(json.dumps(modified), encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(
                DecisionHistoryStore,
                "get_rows_batch",
                lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt()),
            )
            with pytest.raises(KeyboardInterrupt):
                _read_state(tmp_path, read_scope=scope)
        assert scope._validation._file_states == {}
        assert len(scope._validation._states) == 1

        # 3. Restore original bytes -> verify SQLite is re-observed and _file_states re-populated.
        path.write_bytes(original_bytes)
        verify_calls = []
        orig_verify = DecisionHistoryStore.verify_payload_hashes_batch

        def track_verify(store, **kwargs):
            verify_calls.append(list(kwargs.get("keys") or ()))
            return orig_verify(store, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(DecisionHistoryStore, "verify_payload_hashes_batch", track_verify)
            restored = _read_state(tmp_path, read_scope=scope)
        assert restored == first
        assert verify_calls == [[(MARKET_DATE, 0)]]
        assert len(scope._validation._file_states) == 1

        # 4. Write truncated/corrupt JSON -> _read_delivery_state_raw fails and MUST clear _file_states.
        path.write_text('{"schema_version": ', encoding="utf-8")
        with pytest.raises(repo.DailyDecisionBriefStateError):
            _read_state(tmp_path, read_scope=scope)
        assert scope._validation._file_states == {}

        # 5. Re-warm then delete file -> not_found MUST clear _file_states.
        path.write_bytes(original_bytes)
        assert _read_state(tmp_path, read_scope=scope) == first
        assert len(scope._validation._file_states) == 1
        path.unlink()
        missing = _read_state(tmp_path, read_scope=scope)
        assert missing["available"] is False and missing["reason"] == "not_found"
        assert scope._validation._file_states == {}


def test_surviving_scope_clears_file_states_across_combo_bypass_expire_and_sha_cancel(tmp_path, monkeypatch):
    import hashlib
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore, history_hash_read_scope

    _confirmed_repeated_source(tmp_path)
    path = repo._delivery_path(tmp_path.resolve(), "lx", "US")
    original_bytes = path.read_bytes()

    with history_hash_read_scope(), repo.daily_brief_delivery_validation_scope():
        validation = repo._DELIVERY_VALIDATION.get()
        assert validation is not None

        def _warm() -> dict:
            path.write_bytes(original_bytes)
            res = _read_state(tmp_path)
            assert res["available"] is True
            assert len(validation._file_states) == 1
            assert len(validation._states) == 1
            return res

        # 1. Combo capture with missing file -> clears _file_states while keeping _states.
        first = _warm()
        path.unlink()
        batch_missing = repo.read_combo_candidate_exposures_batch(
            base=tmp_path, account="lx", market="US", market_trading_dates=[MARKET_DATE],
        )
        assert batch_missing[MARKET_DATE]["delivery_available"] is False
        assert validation._file_states == {}
        assert len(validation._states) == 1

        # 2. Combo capture with truncated JSON -> raises DailyDecisionBriefStateError and clears _file_states.
        _warm()
        path.write_text("{", encoding="utf-8")
        with pytest.raises(repo.DailyDecisionBriefStateError):
            repo.read_combo_candidate_exposures_batch(
                base=tmp_path, account="lx", market="US", market_trading_dates=[MARKET_DATE],
            )
        assert validation._file_states == {}
        assert len(validation._states) == 1

        # 3. Combo capture with no-revision date (early exit) -> clears _file_states.
        _warm()
        batch_norev = repo.read_combo_candidate_exposures_batch(
            base=tmp_path, account="lx", market="US", market_trading_dates=["2026-07-29"],
        )
        assert batch_norev["2026-07-29"]["available"] is False
        assert validation._file_states == {}
        assert len(validation._states) == 1

        # 4. expire_daily_decision_brief_recovery_reports missing file early return -> clears _file_states.
        _warm()
        path.unlink()
        expired = repo.expire_daily_decision_brief_recovery_reports(
            base=tmp_path, account="lx", market="US", market_trading_date=MARKET_DATE,
        )
        assert expired == {"updated": False, "reason": "not_found"}
        assert validation._file_states == {}
        assert len(validation._states) == 1

        # 5. Cancellation during file SHA-256 computation -> clears _file_states; restore re-verifies SQLite.
        _warm()
        with monkeypatch.context() as mp:
            mp.setattr(hashlib, "sha256", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt()))
            with pytest.raises(KeyboardInterrupt):
                _read_state(tmp_path)
        assert validation._file_states == {}
        assert len(validation._states) == 1

        verify_calls = []
        orig_verify = DecisionHistoryStore.verify_payload_hashes_batch

        def track_verify(store, **kwargs):
            verify_calls.append(list(kwargs.get("keys") or ()))
            return orig_verify(store, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(DecisionHistoryStore, "verify_payload_hashes_batch", track_verify)
            restored = _read_state(tmp_path)
        assert restored == first
        assert verify_calls == [[(MARKET_DATE, 0)]]
        assert len(validation._file_states) == 1
