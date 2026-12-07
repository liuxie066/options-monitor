from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

from src.application.agent_tool_contracts import AgentToolError
from src.application.reports.config_review import build_config_review
from src.application.reports.prices import load_runtime_scan_prices
from src.application.required_data_snapshot import retire_required_data_snapshot_shadows, seal_required_data_snapshot
from tests import test_required_data_snapshot as frozen_fixture
from tests.test_runtime_config_identity import _inline_runtime_config


NOW = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def _runtime_config(root: Path, market: str, symbol: str, minimum: int | None = 100, *, as_list: bool = False) -> Path:
    payload = _inline_runtime_config(market=market.lower())
    settings = {"sell_call": {"enabled": True, "min_strike": minimum, "min_dte": 7, "max_dte": 60}}
    payload["symbols"] = [{"symbol": symbol, **settings}] if as_list else {symbol: settings}
    path = root / f"config.{market.lower()}.json"
    path.write_text(json.dumps(payload))
    return path


def _scan(root: Path, monkeypatch: pytest.MonkeyPatch, *, run_id: str, symbol: str, market: str,
          sealed_at: datetime, observed_at: datetime | None = None, successful: bool = True) -> Path:
    quote_time = (observed_at or sealed_at - timedelta(minutes=1)).isoformat()
    required_root, manifest_path = frozen_fixture._workspace(root, run_id)
    original_save = frozen_fixture.save_outputs

    def save_with_quote(base, symbol, payload, **kwargs):
        for row in payload["rows"]:
            row.update(spot_observed_at_utc=quote_time, spot_update_time=quote_time,
                       spot_age_seconds=0, underlier_observation_status="ready")
        return original_save(base, symbol, payload, **kwargs)

    original_publish = frozen_fixture.publish_required_data_quote_snapshot

    def publish_at_quote_time(**kwargs):
        return original_publish(**kwargs, now=datetime.fromisoformat(quote_time))

    with monkeypatch.context() as scoped:
        scoped.setattr(frozen_fixture, "_OBSERVED_AT", quote_time)
        scoped.setattr(frozen_fixture, "save_outputs", save_with_quote)
        scoped.setattr(frozen_fixture, "publish_required_data_quote_snapshot", publish_at_quote_time)
        frozen_fixture._publish_quote(required_root, run_id=run_id, symbol=symbol, canonical_blob=True)
        manifest = seal_required_data_snapshot(
            manifest_path=manifest_path, required_data_root=required_root, run_id=run_id,
            prefetch_summary=frozen_fixture._summary(symbol), sealed_at=sealed_at,
        )
    retire_required_data_snapshot_shadows(
        manifest_path=manifest_path, required_data_root=required_root,
        manifest=manifest, manifest_bytes=manifest_path.read_bytes(),
    )
    metrics = {"markets_to_run": [market], "accounts": [{"account": "fixture", "ran_scan": True}],
               "scan_outcomes": {"fixture": successful}}
    (manifest_path.parent / "tick_metrics.json").write_text(json.dumps(metrics))
    assert not (required_root / manifest["symbols"][symbol]["raw_json_relpath"]).exists()
    return manifest_path


@pytest.mark.parametrize("as_list", [False, True])
@pytest.mark.parametrize("minimum", [100, None])
def test_report_defaults_to_generated_runtime_config_and_preserves_explicit_local_source(tmp_path: Path, as_list: bool, minimum: int | None) -> None:
    _runtime_config(tmp_path, "US", "PDD", minimum, as_list=as_list)
    _runtime_config(tmp_path, "HK", "0700.HK", as_list=as_list)
    local = tmp_path / "configs"
    local.mkdir()
    (local / "user.us.json").write_text(json.dumps({"symbols": [{"symbol": "PDD", "sell_call": {"min_strike": 130}}]}))
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"generated_at_utc": NOW.isoformat(), "prices": {"PDD": 80}}))
    runtime = build_config_review(runtime_root=tmp_path, prices_file=prices, now=NOW)
    pdd = next(m for m in runtime.payload["markets"] if m["market"] == "US")["symbols"][0]
    assert pdd["strategies"]["sell_call"]["min_strike"] == minimum
    assert runtime.payload["config_source"] == "runtime"
    assert "config.us.json" not in runtime.markdown
    assert "user.us.json" not in runtime.markdown
    local_result = build_config_review(runtime_root=tmp_path, configs_root=local, prices_file=prices, now=NOW)
    assert local_result.payload["config_source"] == "local_user"
    assert local_result.payload["markets"][0]["symbols"][0]["strategies"]["sell_call"]["min_strike"] == 130


def test_cli_default_reads_runtime_without_local_override(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from src.interfaces.cli.main import main

    _runtime_config(tmp_path, "US", "PDD", 100, as_list=True)
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"generated_at_utc": NOW.isoformat(), "prices": {"PDD": 80}}))
    assert main(["report", "run", "config_review", "--runtime-root", str(tmp_path),
                 "--prices-file", str(prices), "--dry-run", "--no-deliver", "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    payload = json.loads(next(item["content"] for item in outcome["artifacts"] if item["name"] == "report.json"))
    assert payload["config_source"] == "runtime"
    assert payload["markets"][0]["symbols"][0]["strategies"]["sell_call"]["min_strike"] == 100
    assert not (tmp_path / "reports").exists()


def test_invalid_runtime_identity_does_not_fall_back_to_local_config(tmp_path: Path) -> None:
    path = _runtime_config(tmp_path, "US", "PDD")
    data = json.loads(path.read_text())
    data["_generated"]["market"] = "hk"
    path.write_text(json.dumps(data))
    with pytest.raises(AgentToolError, match=".*") as caught:
        build_config_review(runtime_root=tmp_path, now=NOW)
    assert caught.value.code == "CONFIG_ERROR"


def test_prices_use_shared_blobs_seal_order_and_real_quote_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    older = _scan(tmp_path, monkeypatch, run_id="z-older", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=3))
    recent = _scan(tmp_path, monkeypatch, run_id="a-recent", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=2))
    _scan(tmp_path, monkeypatch, run_id="hk", symbol="3690.HK", market="HK", sealed_at=NOW - timedelta(days=2))
    os.utime(older, (NOW.timestamp(), NOW.timestamp()))
    os.utime(recent, (1, 1))
    snapshot = load_runtime_scan_prices(tmp_path, now=NOW)
    assert snapshot.runs == {"HK": "hk", "US": "a-recent"}
    assert snapshot.get("PDD").price == 110
    assert snapshot.get("PDD").observed_at_utc == (NOW - timedelta(days=2, minutes=1)).isoformat()
    assert snapshot.get("3690.HK").price == 110
    assert snapshot.data_gaps == ()


@pytest.mark.parametrize("bad_kind", ["failed", "missing_success", "conflicting_account", "incomplete", "corrupt_blob", "future"])
def test_latest_unusable_scan_does_not_mask_previous_usable_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_kind: str) -> None:
    _scan(tmp_path, monkeypatch, run_id="old", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=2))
    latest = _scan(tmp_path, monkeypatch, run_id="new", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=1))
    metrics_path = latest.parent / "tick_metrics.json"
    metrics = json.loads(metrics_path.read_text())
    manifest = json.loads(latest.read_text())
    if bad_kind == "failed":
        metrics["scan_outcomes"]["fixture"] = False
    elif bad_kind == "missing_success":
        metrics.pop("scan_outcomes")
    elif bad_kind == "conflicting_account":
        metrics["scan_outcomes"] = {"other": True, "fixture": False}
    elif bad_kind == "incomplete":
        manifest["status"] = "partial"
    elif bad_kind == "corrupt_blob":
        (tmp_path / manifest["symbols"]["PDD"]["scan_blob_ref"]["blob_relpath"]).write_bytes(b"bad")
    else:
        manifest["sealed_at_utc"] = (NOW + timedelta(days=1)).isoformat()
    latest.write_text(json.dumps(manifest))
    metrics_path.write_text(json.dumps(metrics))
    snapshot = load_runtime_scan_prices(tmp_path, markets=["US"], now=NOW)
    assert snapshot.runs == {"US": "old"}
    assert snapshot.get("PDD").price == 110
    assert snapshot.data_gaps or snapshot.diagnostics


def _clean_call_evidence(market_symbols: tuple[tuple[str, str], ...]) -> dict[str, object]:
    snapshots = []
    for market, symbol in market_symbols:
        for day in range(3):
            rows = [
                {
                    "candidate_id": f"{market}-id-{index}",
                    "symbol": symbol,
                    "strategy_mode": "call",
                    "contract_symbol": f"{symbol}_OPT_{index % 6}",
                    "normalized_input": {"policy_min_strike": 100, "policy_max_strike": 100},
                    "opening_decision": {"accepted": True, "rejects": []},
                }
                for index in range(day, 30, 3)
            ]
            snapshots.append({
                "run_id": f"{market}-run-{day}",
                "account": "fixture",
                "market": market,
                "scan_mode": "standard",
                "sealed_at_utc": f"2026-11-{day + 9:02d}T04:00:00Z",
                "content_sha256": str(day) * 64,
                "source_path": f"fixture/{market}/{day}",
                "strike_boundary_reason_codes_version": 1,
                "universe": {"status": "complete", "affected_scopes": []},
                "scope_keys": [[symbol, "call"]],
                "candidate_decisions": rows,
            })
    return {
        "schema_version": "config_review_candidate_evidence.v1",
        "period": {
            "timezone": "Asia/Shanghai",
            "label": "2026-11-02..2026-11-08",
            "start_utc": "2026-11-08T16:00:00Z",
            "end_utc": NOW.isoformat().replace("+00:00", "Z"),
        },
        "exported_at_utc": NOW.isoformat(),
        "source": {"fixture": True},
        "snapshots": snapshots,
        "errors": [],
        "excluded_runs": 0,
    }


@pytest.mark.parametrize("corrupt_file", ["tick_metrics.json", "required_data_snapshot_manifest.json"])
def test_scan_json_parse_failure_is_a_market_data_gap_when_using_older_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_file: str,
) -> None:
    _scan(tmp_path, monkeypatch, run_id="old", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=2))
    latest = _scan(tmp_path, monkeypatch, run_id="new", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=1))
    (latest.parent / corrupt_file).write_text("{", encoding="utf-8")

    snapshot = load_runtime_scan_prices(tmp_path, markets=["US"], now=NOW)

    assert snapshot.runs == {"US": "old"}
    assert snapshot.get("PDD").price == 110
    assert snapshot.get("PDD").observed_at_utc == (NOW - timedelta(days=2, minutes=1)).isoformat()
    assert any("US" in gap and "new" in gap for gap in snapshot.data_gaps), {
        "data_gaps": snapshot.data_gaps, "diagnostics": snapshot.diagnostics,
    }


def test_scan_admission_failure_market_isolation_and_supersede_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Older corrupt US scan superseded by newer clean US scan must not produce a gap.
    ancient = _scan(tmp_path, monkeypatch, run_id="ancient-US", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=3))
    (ancient.parent / "tick_metrics.json").write_text("{", encoding="utf-8")
    _scan(tmp_path, monkeypatch, run_id="clean-US", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=2))
    _scan(tmp_path, monkeypatch, run_id="clean-HK", symbol="0700.HK", market="HK", sealed_at=NOW - timedelta(days=2))
    # Newer corrupt US scan should only flag US, never HK.
    broken_us = _scan(tmp_path, monkeypatch, run_id="broken-US", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=1))
    (broken_us.parent / "tick_metrics.json").write_text("{", encoding="utf-8")

    snapshot = load_runtime_scan_prices(tmp_path, markets=["HK", "US"], now=NOW)
    assert snapshot.runs == {"HK": "clean-HK", "US": "clean-US"}
    assert any("US" in gap and "broken-US" in gap for gap in snapshot.data_gaps)
    assert not any("ancient-US" in gap for gap in snapshot.data_gaps)
    assert not any(gap.startswith("HK") for gap in snapshot.data_gaps)

    # When both manifest and metrics are corrupt, market and time scope are explicitly unknown.
    unknown = _scan(tmp_path, monkeypatch, run_id="broken-both", symbol="PDD", market="US", sealed_at=NOW - timedelta(hours=6))
    unknown.write_text("{", encoding="utf-8")
    (unknown.parent / "tick_metrics.json").write_text("[]", encoding="utf-8")

    both_snapshot = load_runtime_scan_prices(tmp_path, markets=["HK", "US"], now=NOW)
    assert any("HK" in gap and "broken-both" in gap and "市场范围未知" in gap and "封存时间未知" in gap for gap in both_snapshot.data_gaps)
    assert any("US" in gap and "broken-both" in gap and "市场范围未知" in gap and "封存时间未知" in gap for gap in both_snapshot.data_gaps)


@pytest.mark.parametrize("corrupt_file", ["tick_metrics.json", "required_data_snapshot_manifest.json"])
def test_report_cli_persists_observe_and_gap_after_newer_scan_json_parse_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], corrupt_file: str,
) -> None:
    from src.interfaces.cli import report_ops
    from src.interfaces.cli.main import main

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz or timezone.utc)

    monkeypatch.setattr(report_ops, "datetime", FrozenDatetime)
    market_symbols = (("HK", "0700.HK"), ("US", "PDD"))
    for market, symbol in market_symbols:
        _runtime_config(tmp_path, market, symbol)
        _scan(tmp_path, monkeypatch, run_id=f"old-{market}", symbol=symbol, market=market,
              sealed_at=NOW - timedelta(days=2))
    evidence_file = tmp_path / "candidate-evidence.json"
    evidence_file.write_text(json.dumps(_clean_call_evidence(market_symbols)), encoding="utf-8")
    baseline = build_config_review(runtime_root=tmp_path, candidate_evidence_file=evidence_file, now=NOW)
    assert baseline.payload["data_gaps"] == []
    assert baseline.payload["conclusion"]["state"] == "无需调整"

    latest = _scan(tmp_path, monkeypatch, run_id="new-US", symbol="PDD", market="US",
                   sealed_at=NOW - timedelta(days=1))
    (latest.parent / corrupt_file).write_text("{", encoding="utf-8")
    assert main(["report", "run", "config_review", "--runtime-root", str(tmp_path),
                 "--candidate-evidence-file", str(evidence_file), "--no-deliver", "--json"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    run_dir = Path(receipt["run_dir"])
    assert run_dir.parent == tmp_path / "reports" / "config_review"
    payload = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    markdown = (run_dir / "detail.md").read_text(encoding="utf-8")
    stored_receipt = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert stored_receipt["status"] == "succeeded"
    assert stored_receipt["delivery"]["status"] == "skipped"
    assert payload["price_runs"] == {"HK": "old-HK", "US": "old-US"}
    pdd = next(m for m in payload["markets"] if m["market"] == "US")["symbols"][0]
    assert pdd["price"]["value"] == 110
    assert pdd["price"]["observed_at_utc"] == (NOW - timedelta(days=2, minutes=1)).isoformat()

    actual = {
        "report_conclusion": payload["conclusion"]["state"],
        "cli_conclusion": receipt["summary"]["conclusion"],
        "stored_conclusion": stored_receipt["summary"]["conclusion"],
        "market_gap": any("US" in gap and "new-US" in gap for gap in payload["data_gaps"]),
        "markdown_gap": "new-US" in markdown,
        "markdown_conclusion": "**结论：观察**" in markdown,
    }
    assert actual == {
        "report_conclusion": "观察", "cli_conclusion": "观察", "stored_conclusion": "观察",
        "market_gap": True, "markdown_gap": True, "markdown_conclusion": True,
    }, {"actual": actual, "data_gaps": payload["data_gaps"], "diagnostics": payload["price_diagnostics"]}


def test_stale_quote_stays_stale_and_missing_symbol_is_not_filled_from_older_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = _runtime_config(tmp_path, "US", "PDD")
    config = json.loads(config_path.read_text())
    config["symbols"]["NVDA"] = dict(config["symbols"]["PDD"])
    config_path.write_text(json.dumps(config))
    _scan(tmp_path, monkeypatch, run_id="old-with-pdd", symbol="PDD", market="US", sealed_at=NOW - timedelta(days=6))
    _scan(tmp_path, monkeypatch, run_id="latest", symbol="NVDA", market="US", sealed_at=NOW - timedelta(days=5))
    result = build_config_review(runtime_root=tmp_path, now=NOW)
    assert result.payload["price_runs"] == {"US": "latest"}
    rows = {row["symbol"]: row for row in result.payload["markets"][0]["symbols"]}
    assert rows["PDD"]["price"] is None
    assert rows["NVDA"]["price"]["value"] == 110
    assert all(row["conclusion"] == "观察" for row in result.payload["boundary_assessments"])
    assert any("96" in row["reason"] for row in result.payload["boundary_assessments"] if row["symbol"] == "NVDA")
    snapshot = load_runtime_scan_prices(tmp_path, markets=["US"], now=NOW)
    assert snapshot.get("NVDA").observed_at_utc == (NOW - timedelta(days=5, minutes=1)).isoformat()
    assert snapshot.get("PDD") is None


def test_no_brief_fallback_when_no_scan_exists(tmp_path: Path) -> None:
    state = tmp_path / "output_accounts" / "fixture" / "state"
    state.mkdir(parents=True)
    (state / "daily_decision_brief.US.current.json").write_text(json.dumps({
        "generated_at_utc": NOW.isoformat(), "candidate_index": [{"representative": {"metrics": {"symbol": "PDD", "spot": 130}}}],
    }))
    snapshot = load_runtime_scan_prices(tmp_path, markets=["US"], now=NOW)
    assert snapshot.get("PDD") is None
    assert any("US" in gap for gap in snapshot.data_gaps)


@pytest.mark.parametrize("status,message_id,command_exit,expected", [
    ("delivered", "fixture-message", 0, 0), ("delivered", None, 0, 1),
    ("skipped", None, 0, 1), ("failed", None, 1, 1),
])
def test_systemd_runner_requires_delivery_without_duplicate_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, message_id: str | None, command_exit: int, expected: int) -> None:
    spec = importlib.util.spec_from_file_location("systemd_weekly_fixture", ROOT / "deploy/systemd/run-config-review-weekly.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, command_exit, json.dumps({
            "ok": True, "status": "succeeded", "delivery": {"status": status, "message_id": message_id},
        }), "")

    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.main(["--source-root", str(ROOT), "--runtime-root", str(tmp_path)]) == expected
    assert len(calls) == 1
    assert "--configs-root" not in calls[0]
    assert "--prices-file" not in calls[0]
    assert calls[0][-1] == "--json"
