from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from src.application.reports.strike_metrics import (
    DIRECTIONS, EVIDENCE_SCHEMA, load_candidate_evidence,
    previous_week, review_window, summarize_rejections, unavailable_evidence,
)

NOW = datetime(2026, 11, 12, 4, tzinfo=timezone.utc)


def _evidence(*, n=30, rejected=30, legacy=False, marked=True, mode="put", reason="put_strike_above_max", extra=0, threshold=100):
    snapshots = []
    for day in range(3):
        rows = []
        for index in range(day, n, 3):
            rejects = []
            if index < rejected:
                rejects.append({"reason": "hard_strike" if legacy else reason, "stage": "prefilter", "threshold": threshold})
                if index < extra:
                    rejects.append({"reason": "return_annualized", "stage": "quality", "threshold": 0.1})
            rows.append({"candidate_id": f"id-{index}", "symbol": "NVDA", "strategy_mode": mode,
                         "contract_symbol": f"NVDA_OPT_{index % 6}",
                         "normalized_input": {"policy_min_strike": 100, "policy_max_strike": 100},
                         "opening_decision": {"accepted": not rejects, "rejects": rejects}})
        snapshots.append({"run_id": f"run-{day}", "account": "fixture", "market": "US", "scan_mode": "standard",
                          "sealed_at_utc": f"2026-11-{day + 9:02d}T04:00:00Z", "content_sha256": str(day) * 64,
                          "source_path": f"fixture/{day}", "strike_boundary_reason_codes_version": 1 if marked else None,
                          "universe": {"status": "complete", "affected_scopes": []},
                          "scope_keys": [["NVDA", mode]], "candidate_decisions": rows})
    return {"schema_version": EVIDENCE_SCHEMA, "period": review_window(NOW), "exported_at_utc": NOW.isoformat(),
            "source": {"fixture": True}, "snapshots": snapshots, "errors": [], "excluded_runs": 0}


def _load(tmp_path, evidence):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence))
    return load_candidate_evidence(path, NOW)


@pytest.mark.parametrize("rejected,marked,spot,expected,threshold", [(30, True, 115, "建议调整", 100),
                                                                     (0, True, 105, "无需调整", 100),
                                                                     (0, False, 105, "观察", 100),
                                                                     (30, True, 105, "观察", None),
                                                                     (30, True, 105, "观察", "unavailable")])
def test_real_report_cli_persists_raw_evidence(tmp_path, monkeypatch, capsys, rejected, marked, spot, expected, threshold):
    from src.interfaces.cli import report_ops
    from src.interfaces.cli.main import parse_args

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz or timezone.utc)
    monkeypatch.setattr(report_ops, "datetime", FrozenDatetime)
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.hk.json").write_text('{"symbols":[]}')
    (configs / "user.us.json").write_text(json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"max_strike": 100}}]}))
    (configs / "system.json").write_text("{}")
    price_file = tmp_path / "prices.json"
    price_file.write_text(json.dumps({"generated_at_utc": NOW.isoformat(), "prices": {"NVDA": spot}}))
    evidence_file = tmp_path / "evidence.json"
    fixture = _evidence(rejected=rejected, marked=marked, threshold=threshold)
    fixture["period"] = review_window(NOW - timedelta(minutes=5))
    evidence_file.write_text(json.dumps(fixture))
    args = parse_args(["report", "run", "config_review", "--runtime-root", str(tmp_path), "--configs-root", str(configs),
                       "--prices-file", str(price_file), "--candidate-evidence-file", str(evidence_file), "--no-deliver", "--json"])
    assert report_ops.handle_report_command(args, repo_base_fn=lambda: tmp_path) == 0
    receipt = json.loads(capsys.readouterr().out)
    run_dir = Path(receipt["run_dir"])
    payload = json.loads((run_dir / "report.json").read_text())
    assert "conclusion" not in payload and "conclusion" not in receipt["summary"]
    assert "boundary_assessments" not in payload
    assert not (run_dir / "report.md").exists()
    assert not (run_dir / "detail.md").exists()
    assert (run_dir / "candidate_evidence.json").is_file()
    assert payload["period"] == receipt["summary"]["period"]
    if marked and isinstance(threshold, (int, float)):
        assert payload["period"] == fixture["period"]
        assert payload["strike_rejections"]["count"] == rejected
    else:
        assert payload["strike_rejections"]["count"] is None


def test_week_uses_shanghai_complete_calendar_week():
    period = previous_week(NOW)
    assert period["start_utc"] == "2026-11-01T16:00:00Z"
    assert period["end_utc"] == "2026-11-08T16:00:00Z"
    assert previous_week(datetime(2026, 11, 8, 15, 59, tzinfo=timezone.utc))["end_utc"] == "2026-11-01T16:00:00Z"
    assert previous_week(datetime(2026, 11, 8, 16, tzinfo=timezone.utc))["end_utc"] == "2026-11-08T16:00:00Z"
    with pytest.raises(ValueError, match="timezone"):
        previous_week(datetime(2026, 11, 12))


def test_old_and_unmarked_history_are_unknown_not_zero(tmp_path):
    for evidence in (_evidence(legacy=True, marked=False), _evidence(rejected=0, marked=False)):
        metric = summarize_rejections(_load(tmp_path, evidence))
        assert metric["coverage"] == "unavailable"
        assert metric["count"] is None
        assert all(value is None for value in metric["direction_counts"].values())
    metric = summarize_rejections(_load(tmp_path, _evidence(legacy=True, marked=False)))
    assert metric["legacy_hard_strike_count"] == 30


def test_marked_complete_zero_is_real_zero(tmp_path):
    evidence = _load(tmp_path, _evidence(rejected=0))
    metric = summarize_rejections(evidence)
    assert metric["coverage"] == "complete" and metric["count"] == 0
    assert metric["direction_counts"] == dict.fromkeys(DIRECTIONS, 0)


def test_positive_unmarked_and_mixed_history_are_partial(tmp_path):
    evidence = _evidence(marked=False)
    evidence["snapshots"][0]["strike_boundary_reason_codes_version"] = 1
    loaded = _load(tmp_path, evidence)
    metric = summarize_rejections(loaded)
    assert metric["coverage"] == "partial" and metric["count"] is None
    assert metric["observed_count"] == 30


def test_directions_union_repeated_reason_and_distinct_contracts(tmp_path):
    evidence = _evidence()
    row = evidence["snapshots"][0]["candidate_decisions"][0]
    row["opening_decision"]["rejects"] *= 2
    row["opening_decision"]["rejects"].append({"reason": "call_strike_below_min", "stage": "prefilter", "threshold": 100})
    metric = summarize_rejections(_load(tmp_path, evidence))
    assert metric["count"] == 30
    assert metric["direction_counts"]["put_strike_above_max"] == 30
    assert metric["direction_counts"]["call_strike_below_min"] == 1
    assert metric["unique_contracts"] == 6
    assert metric["markets"][0]["count"] == 30


def test_duplicate_copy_is_once_but_conflicting_identity_is_gap(tmp_path):
    evidence = _evidence()
    copy = deepcopy(evidence["snapshots"][0])
    copy["source_path"] = "another-copy"
    evidence["snapshots"].append(copy)
    assert summarize_rejections(_load(tmp_path, evidence))["count"] == 30
    copy["candidate_decisions"][0]["normalized_input"]["policy_max_strike"] = 99
    loaded = _load(tmp_path, evidence)
    assert loaded["errors"] and not loaded["snapshots"]
    assert "conflicting snapshot" in loaded["errors"][0]["reason"]


@pytest.mark.parametrize("reason", list(DIRECTIONS))
def test_all_direction_reason_codes_are_counted(tmp_path, reason):
    metric = summarize_rejections(_load(tmp_path, _evidence(reason=reason)))
    assert metric["direction_counts"][reason] == 30


@pytest.mark.parametrize("threshold", [None, "unavailable", float("nan"), float("inf"), True])
def test_directional_rejection_requires_a_finite_threshold(tmp_path, threshold):
    evidence = _load(tmp_path, _evidence(threshold=threshold))
    assert evidence["errors"] and evidence["snapshots"] == []
    assert summarize_rejections(evidence)["count"] is None


def test_missing_threshold_empty_reason_and_unknown_symbol_are_gaps(tmp_path):
    mutations = [lambda r: r["opening_decision"]["rejects"][0].pop("threshold"),
                 lambda r: r["opening_decision"]["rejects"][0].update(reason=""),
                 lambda r: r["opening_decision"]["rejects"][0].update(reason=" put_strike_above_max "),
                 lambda r: r.update(symbol="???")]
    for mutate in mutations:
        evidence = _evidence()
        mutate(evidence["snapshots"][0]["candidate_decisions"][0])
        loaded = _load(tmp_path, evidence)
        assert loaded["errors"] and loaded["snapshots"] == []
        assert summarize_rejections(loaded)["count"] is None


def test_missing_or_invalid_inputs_do_not_fall_back(tmp_path):
    assert load_candidate_evidence(tmp_path / "missing.json", NOW)["errors"]
    for mutate in (
        lambda e: e.update(period="not-a-period"),
        lambda e: e["period"].update(end_utc="2026-11-01T16:00:00Z"),
        lambda e: e.update(exported_at_utc="2026-11-13T00:00:00Z"),
        lambda e: e["snapshots"][0]["universe"].update(status="false"),
        lambda e: e["snapshots"][0]["candidate_decisions"][0]["opening_decision"].update(accepted=True),
        lambda e: e["snapshots"][0].update(strike_boundary_reason_codes_version=True),
    ):
        evidence = _evidence()
        mutate(evidence)
        loaded = _load(tmp_path, evidence)
        assert not loaded["snapshots"] and loaded["errors"]


def test_out_of_week_snapshot_does_not_decode_large_candidate_body(tmp_path, monkeypatch):
    from src.application.reports.strike_metrics import collect_candidate_evidence

    path = tmp_path / "output_runs/arbitrary-name/accounts/fixture/state/opening_candidate_snapshot.json"
    path.parent.mkdir(parents=True)
    # Selection follows the sealed field, regardless of the directory identity.
    path.write_text(json.dumps({"candidate_decisions": "x" * 100000,
                                "sealed_at_utc": "2026-10-01T00:00:00Z"}, sort_keys=True))
    original = Path.read_text
    forbidden_reads = []

    def read_text(current, *args, **kwargs):
        if current == path:
            forbidden_reads.append(current)
            raise AssertionError("out-of-week body must not be fully decoded")
        return original(current, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    evidence = collect_candidate_evidence(tmp_path, NOW)
    assert forbidden_reads == []
    assert evidence["snapshots"] == [] and evidence["errors"] == []
    assert summarize_rejections(evidence)["count"] is None


def test_seal_selection_falls_back_for_nested_keys_and_unusual_json(tmp_path):
    from src.application.reports.strike_metrics import _snapshot_sealed_at

    path = tmp_path / "snapshot.json"
    stamp = "2026-11-10T04:00:00Z"
    for payload in ({"sealed_at_utc": stamp, "z": {"sealed_at_utc": "2026-10-01T00:00:00Z"}},
                    {"sealed_at_utc": stamp, "z": "x" * 100000}):
        path.write_text(json.dumps(payload))
        assert _snapshot_sealed_at(path) == stamp
    path.write_text('{"sealed_at_utc" \n : "2026-11-10T04:00:00Z"}')
    assert _snapshot_sealed_at(path) == stamp
    path.write_text("invalid JSON")
    with pytest.raises(ValueError):
        _snapshot_sealed_at(path)


@pytest.mark.parametrize("reasons", [[], [{"reason": "hard_strike"}]])
def test_unmarked_nondirectional_history_is_unknown_without_expensive_admission(tmp_path, monkeypatch, reasons):
    from src.application import opening_candidate_snapshot as owner
    from src.application.reports.strike_metrics import collect_candidate_evidence

    path = tmp_path / "output_runs/old-run/accounts/fixture/state/opening_candidate_snapshot.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"sealed_at_utc": "2026-11-10T04:00:00Z", "scan_mode": "standard",
                                "candidate_decisions": [{"opening_decision": {"rejects": reasons}}]}, sort_keys=True))
    calls = []

    def forbidden(**kwargs):
        calls.append(kwargs)
        raise AssertionError("unusable history must not require full admission")

    monkeypatch.setattr(owner, "load_opening_candidate_snapshot", forbidden)
    evidence = collect_candidate_evidence(tmp_path, NOW)
    assert calls == [] and evidence["snapshots"] == []
    assert "directional history capability is unavailable" in evidence["errors"][0]["detail"]
    assert summarize_rejections(evidence)["count"] is None


def test_unmarked_positive_direction_still_requires_canonical_validation(tmp_path, monkeypatch):
    from src.application import opening_candidate_snapshot as owner
    from src.application.reports.strike_metrics import collect_candidate_evidence

    path = tmp_path / "output_runs/old-run/accounts/fixture/state/opening_candidate_snapshot.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"sealed_at_utc": "2026-11-10T04:00:00Z", "scan_mode": "standard",
                                "candidate_decisions": [{"opening_decision": {"rejects": [{"reason": "put_strike_above_max"}]}}]}, sort_keys=True))
    calls = []

    def canonical(**kwargs):
        calls.append(kwargs)
        raise owner.OpeningCandidateSnapshotError("canonical admission remains mandatory")

    monkeypatch.setattr(owner, "load_opening_candidate_snapshot", canonical)
    evidence = collect_candidate_evidence(tmp_path, NOW)
    assert len(calls) == 1 and calls[0]["require_current_contract"] is False
    assert evidence["snapshots"] == []
    assert "canonical admission remains mandatory" in evidence["errors"][0]["detail"]


@pytest.mark.parametrize("stamp,start,complete", [
    ("2026-12-06T12:00:00Z", "2026-11-29T16:00:00Z", False),
    ("2026-12-06T16:00:00Z", "2026-11-29T16:00:00Z", True),
    ("2026-12-07T00:00:00Z", "2026-12-06T16:00:00Z", False),
])
def test_review_window_sunday_and_monday(stamp, start, complete):
    period = review_window(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
    assert period["start_utc"] == start
    assert period["end_utc"] == period["as_of_utc"] == stamp
    assert period["complete_week"] is complete
    assert period["window_kind"] == ("complete_calendar_week" if complete else "week_to_as_of")
    with pytest.raises(ValueError, match="timezone"):
        review_window(datetime(2026, 12, 6))


@pytest.mark.parametrize("key,value", [("complete_week", True), ("complete_week", 0),
                                        ("window_kind", "complete_calendar_week"),
                                        ("as_of_utc", "2026-11-12T03:00:00Z")])
def test_conflicting_optional_period_metadata_fails_closed(tmp_path, key, value):
    evidence = _evidence()
    evidence["period"][key] = value
    assert _load(tmp_path, evidence)["errors"]


def test_same_week_replay_and_strict_seal_edges(tmp_path):
    from src.application.reports.strike_metrics import _validate_evidence
    evidence = _evidence()
    cutoff = NOW - timedelta(minutes=2)
    evidence["period"] = review_window(cutoff)
    validated = _validate_evidence(evidence, NOW)
    assert validated["period"] == review_window(cutoff)
    evidence["snapshots"][0]["sealed_at_utc"] = evidence["period"]["start_utc"]
    assert _validate_evidence(evidence, NOW)["snapshots"]
    evidence["snapshots"][0]["sealed_at_utc"] = evidence["period"]["end_utc"]
    assert _load(tmp_path, evidence)["errors"]
    evidence = _evidence()
    evidence["exported_at_utc"] = (NOW - timedelta(seconds=1)).isoformat()
    assert _load(tmp_path, evidence)["errors"]


@pytest.mark.parametrize("cutoff", ["2026-12-06T15:59:55+00:00", "2026-12-06T16:00:00+00:00"])
def test_external_evidence_rejected_across_monday(cutoff):
    from src.application.reports.strike_metrics import _validate_evidence
    end = datetime.fromisoformat(cutoff)
    evidence = unavailable_evidence(end, "fixture")
    with pytest.raises(ValueError, match="period mismatch"):
        _validate_evidence(evidence, datetime(2026, 12, 6, 16, 0, 5, tzinfo=timezone.utc))
