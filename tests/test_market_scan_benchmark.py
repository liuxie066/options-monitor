"""The same contracts must reach the same sealed result in all replay modes."""
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

from scripts.benchmark_market_scan import replay
from scripts.benchmark_scan_tree import summarize

pytestmark = pytest.mark.benchmark


def test_tree_samples_crossing_a_phase_boundary_only_count_in_overall_peak():
    samples = [(1, 2, 120_000_000, 2), (2, 4, 155_000_000, 2), (4, 5, 138_000_000, 1)]
    assert summarize(samples, 1, 3)["peak_rss_mb"] == 120
    assert summarize(samples, 3, 5)["peak_rss_mb"] == 138
    assert summarize(samples, 1, 5) == {
        "samples": 3, "peak_rss_mb": 155, "processes_at_peak": 2, "max_processes": 2,
    }
    with pytest.raises(ValueError, match="no process samples"):
        summarize(samples, 2, 3)


def test_prefetch_import_uses_config_without_loading_account_execution_or_storage(tmp_path):
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
before = set(sys.modules)
from src.application.multi_tick import required_data_prefetch
from src.application.account_config import build_account_runtime_config
assert required_data_prefetch.build_account_runtime_config is build_account_runtime_config
unexpected = (set(sys.modules) - before) & {
    "pandas", "src.adapters.futu.symbol_fetching", "src.application.opend_symbol_outputs",
    "src.application.earnings_calendar", "domain.services",
    "src.application.account_run", "src.application.ledger.api", "sqlite3",
    "src.application.pipeline_watchlist", "src.application.symbol_monitoring",
}
assert not unexpected, unexpected
""", str(Path(__file__).resolve().parents[1])],
        check=True, cwd=tmp_path,
    )


def test_warmup_supervisor_and_multi_account_tick_defer_pandas_and_scan_modules(tmp_path):
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
before = set(sys.modules)
from src.application.multi_tick.opening_chain_warmup import warm_required_data_chain_cache
warmup_unexpected = (set(sys.modules) - before) & {
    "pandas", "importlib.abc", "sqlite3", "hashlib",
    "src.application.multi_tick.required_data_prefetch",
}
assert not warmup_unexpected, warmup_unexpected
import src.application.strategy_scan_status
assert "pandas" not in sys.modules
import src.application.multi_account_tick as tick
assert tick.warm_required_data_chain_cache is warm_required_data_chain_cache
unexpected = (set(sys.modules) - before) & {
    "pandas",
    "src.application.multi_tick.required_data_prefetch",
    "src.application.opening_candidate_snapshot",
    "src.application.required_data_blobs",
    "src.application.tick_account_execution",
    "src.application.tick_guard_flow",
    "src.application.tick_notification_flow",
    "src.application.daily_decision_brief_renderer",
    "src.application.config_validator",
    "src.application.ledger.api",
}
assert not unexpected, unexpected
""", str(Path(__file__).resolve().parents[1])],
        check=True, cwd=tmp_path,
    )


@pytest.mark.parametrize("market", ["HK", "US"])
def test_market_replay_preserves_contracts_and_sealed_outputs(tmp_path, monkeypatch, market):
    def offline(*args, **kwargs):
        pytest.fail("unexpected network access during offline scan")

    monkeypatch.setattr("socket.socket.connect", offline)
    samples = []
    for phase in ("cold", "warm", "history"):
        folder = tmp_path / phase
        folder.mkdir()
        monkeypatch.chdir(folder)
        prior = {"cold": 0, "warm": 1, "history": 200}[phase]
        sample = replay(Path("."), market, 3, phase, history_rows=prior)
        assert (sample["decisions"], sample["accepted"]) == (248, 208)
        assert sample["prior_history_rows"] == prior
        if phase == "cold":
            assert sample["worker_method"] is sample["worker_pid"] is None
        else:
            assert sample["worker_method"] == "spawn"
            assert sample["worker_pid"] and sample["worker_pid"] != os.getpid()
        assert sample["local_warmup_started"] <= sample["local_formal_started"] < sample["local_formal_finished"]
        assert sample["peak_mb"] >= sample["manifest_peak_mb"] >= sample["seal_peak_mb"]
        history = json.loads((folder / "output_shared/state/tick_metrics_history.json").read_bytes())
        assert len(history) == prior + 1
        assert history[-1] == json.loads((folder / "output_runs/run-1/state/tick_metrics.json").read_bytes())
        assert sample["modeled_formal_total_s"] == pytest.approx(
            sum(sample[key] for key in (
                "virtual_fetch_s", "local_formal_fetch_s", "local_scan_s", "local_seal_and_manifest_s",
                "local_metrics_s",
            )), abs=0.003,
        )
        samples.append(sample)
    assert len({sample["snapshot_sha256"] for sample in samples}) == 1
    assert len({sample["manifest_sha256"] for sample in samples}) == 1


def test_market_replay_uses_snapshot_prices_and_rejects_missing_quotes(tmp_path, monkeypatch):
    from scripts.benchmark_opening_chain_warmup import FakeGateway

    original = FakeGateway.get_snapshot

    def sample(case):
        folder = tmp_path / case
        folder.mkdir()
        monkeypatch.chdir(folder)
        return replay(Path("."), "US", 3, "cold", history_rows=0)

    baseline = sample("baseline")

    def changed(self, codes, **kwargs):
        frame = original(self, codes, **kwargs)
        if "bid_price" in frame:
            frame["bid_price"] = 2.05
        return frame

    monkeypatch.setattr(FakeGateway, "get_snapshot", changed)
    assert sample("changed")["snapshot_sha256"] != baseline["snapshot_sha256"]

    def incomplete(self, codes, **kwargs):
        frame = original(self, codes, **kwargs)
        return frame.iloc[1:] if "bid_price" in frame else frame

    monkeypatch.setattr(FakeGateway, "get_snapshot", incomplete)
    with pytest.raises(ValueError, match="incomplete option snapshots"):
        sample("missing")
