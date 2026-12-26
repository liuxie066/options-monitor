"""Offline warmup regressions through real planning, disk cache and supervisor."""
from __future__ import annotations

from datetime import timedelta
import json
import multiprocessing
from pathlib import Path
import shutil
import time

import pytest

from scripts.benchmark_opening_chain_warmup import (
    EXPIRATIONS,
    SYMBOLS,
    TRADING_DATE,
    formal_plan,
    offline_runtime,
    representative_config,
    run_comparison,
    scaled_comparison,
    seed_prior_calls,
    seed_prior_holdings,
    warmup_kwargs,
)
from src.application.multi_tick import required_data_prefetch as mod
from src.application.option_chain_fetching import (
    OptionChainFetchRequest,
    fetch_option_chains,
    option_chain_shard_cache_path,
)
from src.infrastructure.private_storage import exclusive_private_file_lock


@pytest.mark.parametrize("market", ["US", "HK"])
@pytest.mark.parametrize("count,remaining", [(30, 10), (36, 10)])
def test_scaled_opening_respects_rate_window_and_reuses_worker(tmp_path, market, count, remaining):
    result = scaled_comparison(tmp_path, market, count)
    assert result["opening_connections"] == 2  # planner and serial fetch worker
    assert result["prewarmed_symbols"] == count - remaining
    assert result["opening_chain_calls"] == remaining
    assert result["opening_seconds"] < result["cold_seconds"]
    recent = result["recent_holdings"]
    assert result["prior_calls_only"] == recent
    assert recent["prewarmed_symbols"] == count
    assert recent["opening_chain_calls"] == recent["opening_rate_gate_wait_seconds"] == 0
    assert recent["opening_seconds"] < result["opening_seconds"]
    assert result["opening_rate_gate_wait_seconds"] == 0
    assert result["opening_seconds"] < 30


def test_first_run_warms_only_excess_call_routes_and_preserves_formal_capacity():
    config = representative_config(symbol_count=36)
    configs = {"alpha": config, "beta": config}
    items = []
    formal = mod.build_cross_account_prefetch_config(
        base_config=config, account_configs=configs, prepared_portfolio_contexts={}, warmup_call_only=items,
    )
    overflow = mod._first_run_call_overflow(items, planned=set(), window=10)
    assert len(overflow) == 2
    assert all(item["sell_call"]["enabled"] and not item["sell_put"]["enabled"] for item in overflow)
    assert not mod._first_run_call_overflow(items, planned={r["symbol"] for r in overflow}, window=10)
    assert len(mod._first_run_call_overflow(items, planned=set(), window=3)) == 3
    assert not {r["symbol"] for r in overflow}.intersection(r["symbol"] for r in formal["symbols"])


def test_unusable_last_run_does_not_trigger_first_run_prefetch(tmp_path):
    pointer = tmp_path / "output_shared/state/last_run_dir.txt"
    pointer.parent.mkdir(parents=True)
    pointer.write_text("outside/invalid")
    sample = run_comparison(tmp_path, warmup=True, native_ranges=True, symbol_count=36)
    assert sample["warmup"]["completed_symbols"] == 24
    assert sample["opening_chain_calls"] == 12
    assert sample["opening_rate_gate_wait_seconds"] > 0


@pytest.mark.parametrize("case", ["valid", "config", "market", "corrupt", "symlink"])
def test_prior_call_demand_only_warms_matching_call_only_symbols(tmp_path, case):
    config = representative_config()
    seed_prior_calls(tmp_path, config)
    cfg = mod.build_account_runtime_config(
        base_cfg=config, cfg_path=tmp_path / "config.us.json", account="alpha", markets_to_run=["US"],
    )
    path = tmp_path / "output_runs/fixture/accounts/alpha/strategy_scan_status_index.v5.json"
    if case == "config":
        cfg["symbols"][0]["broker"] = "HK"
    elif case == "corrupt":
        index = json.loads(path.read_text())
        index["items"][0]["snapshot_id"] = "changed"
        path.write_text(json.dumps(index))
    elif case == "symlink":
        target = path.rename(path.with_suffix(".copy"))
        path.symlink_to(target)
    holdings, additional = mod._warmup_hints(
        tmp_path, {"alpha": cfg}, ["HK" if case == "market" else "US"],
    )
    assert not holdings
    assert {item["symbol"] for item in additional} == ({"BETA", "EPSI"} if case == "valid" else set())


@pytest.mark.parametrize("failure", ["config", "account", "payload", "pointer", "stale", "market"])
def test_warmup_ignores_unusable_prior_holdings(tmp_path, failure):
    config = representative_config()
    seed_prior_holdings(tmp_path, config, age_seconds=301 if failure == "stale" else 60)
    accounts = {
        account: mod.build_account_runtime_config(
            base_cfg=config, cfg_path=tmp_path / "config.us.json", account=account, markets_to_run=["US"],
        )
        for account in ("alpha", "beta")
    }
    state = tmp_path / "output_runs/fixture/accounts/alpha/state"
    if failure == "config":
        accounts["alpha"]["symbols"].clear()
    elif failure == "account":
        path = state / "prepared_portfolio_context.v1.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "account": "beta"}))
    elif failure == "payload":
        next(state.glob("portfolio_context.*.json")).write_bytes(b"{}")
    elif failure == "pointer":
        (tmp_path / "output_shared/state/last_run_dir.txt").write_text("outside/fixture")
    hints, additional = mod._warmup_hints(tmp_path, accounts, ["HK" if failure == "market" else "US"])
    assert not additional
    assert set(hints) == ({"beta"} if failure in {"config", "account", "payload"} else set())


@pytest.mark.parametrize("market", ["US", "HK"])
def test_formal_plan_shares_spot_and_expiration_gateway(tmp_path, market):
    with offline_runtime(tmp_path):
        plans = formal_plan(tmp_path, representative_config(market))
    events = [json.loads(line)["endpoint"] for line in (tmp_path / "provider.jsonl").read_text().splitlines()]
    assert len(plans) == len(SYMBOLS[market])
    assert events.count("connect") == events.count("close") == 1
    assert events.count("snapshot") == events.count("market_state") == 1
    assert events.count("expiration") == len(plans)
    assert events[-1] == "close"


def test_formal_plan_releases_gateway_on_planning_error(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("plan failed")

    monkeypatch.setattr(mod, "_build_prefetch_fetch_plan", fail)
    with offline_runtime(tmp_path), pytest.raises(RuntimeError, match="plan failed"):
        formal_plan(tmp_path, representative_config())
    events = [json.loads(line)["endpoint"] for line in (tmp_path / "provider.jsonl").read_text().splitlines()]
    assert events.count("connect") == events.count("close") == 1
    assert events[-1] == "close"


@pytest.mark.parametrize("market", ["US", "HK"])
def test_warmup_broad_shards_cover_formal_sides_without_extra_chain_calls(tmp_path, market):
    before = {process.pid for process in multiprocessing.active_children()}
    cold = run_comparison(tmp_path / "cold", warmup=False, market=market)
    warm = run_comparison(tmp_path / "warm", warmup=True, market=market)

    assert cold["formal_open_at"] == warm["formal_open_at"] == 1250.0
    assert cold["limits"] == warm["limits"]
    assert cold["forbidden_network_calls"] == warm["forbidden_network_calls"] == 0
    assert cold["output_rows"] == warm["output_rows"]
    formal_scopes = lambda result: [
        (row["symbol"], row["expirations"], row["option_types"])
        for row in result["records"] if row["endpoint"] == "formal_request"
    ]
    assert formal_scopes(cold) == formal_scopes(warm)
    assert {scope[2] for scope in formal_scopes(warm)} == {"put", "call", "put,call"}
    for rows in warm["output_rows"]:
        assert rows
        assert all(row["strike_price"] == (90.0 if row["option_type"] == "PUT" else 110.0)
                   for row in rows)

    summary = warm["warmup"]
    assert summary["status"] == "ready"
    assert summary["child_terminated"] is False
    assert summary["planned_shards"] == summary["fetched_shards"] == 8
    assert summary["option_contract_snapshot_requested_codes"] == 0
    assert summary["reason_codes"] == []
    assert {process.pid for process in multiprocessing.active_children()} == before

    warm_requests = [row for row in warm["records"] if row["endpoint"] == "chain_request"]
    assert {row["symbol"] for row in warm_requests} == {
        symbol for index, symbol in enumerate(SYMBOLS[market]) if index % 3 != 1
    }
    assert len(warm_requests) == 8
    assert all(row["option_types"] == "put,call" for row in warm_requests)
    assert {expiration for row in warm_requests for expiration in row["expirations"]} == set(EXPIRATIONS)
    assert all("." not in code.split(".", 1)[1] for row in warm["records"]
               if row["phase"] == "warmup" and row["endpoint"] == "snapshot" for code in row["codes"])
    assert warm["opening_cache_hits"] == 8
    assert cold["opening_chain_calls"] == 12
    assert warm["opening_chain_calls"] == 4
    assert cold["total_chain_calls"] == warm["total_chain_calls"] == 12
    assert cold["total_provider_data_calls"] == 26
    assert warm["total_provider_data_calls"] == 28  # additional underlier snapshot + market-state
    assert cold["opening_rate_gate_wait_seconds"] > 0
    assert warm["opening_rate_gate_wait_seconds"] == 0
    assert warm["opening_seconds"] < cold["opening_seconds"]
    assert warm["chain_cache_bytes"] > cold["chain_cache_bytes"]
    for result in (cold, warm):
        calls = [row["at"] for row in result["records"] if row["endpoint"] == "chain"]
        assert max(sum(-1e-6 <= now - other < 30.0 - 1e-6 for other in calls)
                   for now in calls) <= 10, {
            "market": market, "warmup": result["warmup"], "chain_times": calls,
            "rate_wait": result["opening_rate_gate_wait_seconds"],
            "limiter_state": json.loads((tmp_path / ("warm" if result is warm else "cold")
                                         / "output_shared/state/opend_option_chain_limiter.json").read_text()),
        }


@pytest.mark.parametrize("market", ["US", "HK"])
def test_native_range_warmup_uses_one_call_per_symbol_and_preserves_daily_rows(tmp_path, market):
    daily = run_comparison(tmp_path / "daily", market=market, warmup=False)
    cold = run_comparison(tmp_path / "cold", market=market, warmup=False, native_ranges=True)
    warm = run_comparison(tmp_path / "warm", market=market, warmup=True, native_ranges=True)

    assert daily["output_rows"] == cold["output_rows"] == warm["output_rows"]
    assert daily["limits"] == cold["limits"] == warm["limits"]
    assert cold["total_chain_calls"] == warm["total_chain_calls"] == len(SYMBOLS[market])
    assert warm["opening_chain_calls"] == 2
    assert warm["warmup"]["option_chain_opend_calls"] == 4
    assert warm["warmup"]["completed_symbols"] == 4
    # One planning connection, then one chain-cache connection for all symbols.
    assert warm["counts"]["warmup"]["connect"] == warm["counts"]["warmup"]["close"] == 2
    assert warm["warmup"]["fetched_shards"] == warm["opening_cache_hits"] == 8
    assert warm["warmup"]["status"] == "ready"
    assert warm["warmup"]["option_contract_snapshot_requested_codes"] == 0
    assert all([row["expiration"], row["end"]] == EXPIRATIONS
               for row in warm["records"] if row["endpoint"] == "chain")


def test_final_with_lingering_provider_thread_is_reaped_without_deadline_failure(tmp_path):
    before = {process.pid for process in multiprocessing.active_children()}
    with offline_runtime(tmp_path, linger=True):
        started = time.monotonic()
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, representative_config()))
    assert time.monotonic() - started < 2.0
    assert summary["status"] == "ready"
    assert summary["planned_shards"] == summary["fetched_shards"] == 8
    assert summary["failed_shards"] == summary["deadline_skipped_shards"] == 0
    assert summary["child_terminated"] is True
    assert "worker_deadline_reached" not in summary["reason_codes"]
    assert {process.pid for process in multiprocessing.active_children()} == before
    with exclusive_private_file_lock(tmp_path / "output_shared/state/required_data_prefetch.lock"):
        pass


def test_reused_temporary_path_gets_a_fresh_virtual_limiter_clock(tmp_path):
    root = tmp_path / "reused"
    first = run_comparison(root, warmup=False, market="US")
    shutil.rmtree(root)
    second = run_comparison(root, warmup=False, market="HK")
    assert first["opening_seconds"] == second["opening_seconds"]
    assert first["opening_rate_gate_wait_seconds"] == second["opening_rate_gate_wait_seconds"]
    for result in (first, second):
        calls = [row["at"] for row in result["records"] if row["endpoint"] == "chain"]
        assert max(sum(-1e-6 <= now - other < 30.0 - 1e-6 for other in calls)
                   for now in calls) <= 10, calls


@pytest.mark.parametrize("status", ["ready", "degraded", "deadline_reached"])
def test_final_preserves_worker_result_and_shard_accounting(tmp_path, monkeypatch, status):
    def worker(**kwargs):
        summary = mod._opening_chain_warmup_summary(**{
            key: kwargs[key] for key in ("next_formal_target_utc", "worker_stop_at_utc", "lock_release_by_utc")
        })
        summary.update(status=status, planned_shards=3, fetched_shards=1,
                       cache_hit_shards=2 if status == "ready" else 1,
                       failed_shards=int(status == "degraded"),
                       deadline_skipped_shards=int(status == "deadline_reached"),
                       reason_codes=[] if status == "ready" else ["provider_error" if status == "degraded" else "worker_deadline_reached"])
        return summary

    monkeypatch.setattr(mod, "_warm_required_data_chain_cache_inprocess", worker)
    with offline_runtime(tmp_path):
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, representative_config()))
    assert summary["status"] == status
    assert summary["fetched_shards"] == 1
    assert summary["failed_shards"] == int(status == "degraded")
    assert summary["deadline_skipped_shards"] == int(status == "deadline_reached")
    assert "child_failed" not in summary["reason_codes"]


def test_eof_without_final_marks_only_unfinished_shards_failed(tmp_path, monkeypatch):
    def child(send_conn, kwargs):
        summary = mod._opening_chain_warmup_summary(**{
            key: kwargs[key] for key in ("next_formal_target_utc", "worker_stop_at_utc", "lock_release_by_utc")
        })
        summary.update(status="degraded", planned_shards=4, fetched_shards=1,
                       cache_hit_shards=1, failed_shards=1, reason_codes=["provider_error"])
        send_conn.send({"summary": summary, "final": False})
        send_conn.close()

    monkeypatch.setattr(mod, "_warm_required_data_chain_cache_child", child)
    with offline_runtime(tmp_path):
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, representative_config()))
    assert summary["status"] == "degraded"
    assert summary["fetched_shards"] == summary["cache_hit_shards"] == 1
    assert summary["failed_shards"] == 2
    assert summary["deadline_skipped_shards"] == 0
    assert set(summary["reason_codes"]) == {"provider_error", "child_failed"}


def test_complete_progress_without_final_still_obeys_real_worker_deadline(tmp_path, monkeypatch):
    def child(send_conn, kwargs):
        summary = mod._opening_chain_warmup_summary(**{
            key: kwargs[key] for key in ("next_formal_target_utc", "worker_stop_at_utc", "lock_release_by_utc")
        })
        summary.update(status="ready", planned_shards=2, fetched_shards=2)
        send_conn.send({"summary": summary, "final": False})
        while True:
            time.sleep(1)

    monkeypatch.setattr(mod, "_warm_required_data_chain_cache_child", child)
    with offline_runtime(tmp_path):
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, representative_config(), seconds=0.3))
    assert summary["status"] == "deadline_reached"
    assert summary["child_terminated"] is True
    assert summary["fetched_shards"] == 2
    assert summary["failed_shards"] == summary["deadline_skipped_shards"] == 0
    assert "worker_deadline_reached" in summary["reason_codes"]


def test_broad_cache_remains_day_scoped_and_preserves_all_strikes(tmp_path):
    config = representative_config()
    with offline_runtime(tmp_path) as provider:
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, config))
        assert summary["status"] == "ready"
        path = option_chain_shard_cache_path(tmp_path, "US.ALFA", EXPIRATIONS[0])
        shard = json.loads(path.read_text())
        assert shard["asof_date"] == TRADING_DATE.isoformat()
        assert {row["option_type"] for row in shard["rows"]} == {"PUT", "CALL"}
        assert {row["strike_price"] for row in shard["rows"]} == {90.0, 100.0, 110.0, 130.0}
        provider.phase = "next_day"
        gateway = provider.open_quote_gateway()
        try:
            result = fetch_option_chains(
                gateway=gateway, retry_call=mod.retry_futu_gateway_call,
                request=OptionChainFetchRequest(
                    symbol="ALFA", underlier_code="US.ALFA", expirations=[EXPIRATIONS[0]],
                    base_dir=tmp_path, asof_date=(TRADING_DATE + timedelta(days=1)).isoformat(),
                    option_types="put,call", chain_cache=True, no_retry=True,
                ),
            )
        finally:
            gateway.close()
        assert result.status == "ok"
        assert result.opend_call_count == 1
        assert result.from_cache_expirations == []


def test_spawn_subprocess_warmup_leaves_no_lingering_children_and_reaps_sdk_threads(tmp_path):
    with offline_runtime(tmp_path, linger=True, method="spawn", defer_parent_transport=True):
        started = time.monotonic()
        summary = mod.warm_required_data_chain_cache(**warmup_kwargs(tmp_path, representative_config()))
    assert time.monotonic() - started < 5.0
    assert summary["status"] == "ready"
    assert summary["planned_shards"] == summary["fetched_shards"] == 8
    assert summary["failed_shards"] == summary["deadline_skipped_shards"] == 0
    assert summary["child_terminated"] is True
    assert "worker_deadline_reached" not in summary["reason_codes"]
    with exclusive_private_file_lock(tmp_path / "output_shared/state/required_data_prefetch.lock"):
        pass


def test_spawn_subprocess_warmup_creates_no_resource_tracker_in_fresh_process(tmp_path):
    import subprocess
    import sys

    code = """
import os, subprocess, sys
from pathlib import Path
from scripts.benchmark_opening_chain_warmup import offline_runtime, representative_config, warmup_kwargs
from src.application.multi_tick.opening_chain_warmup import warm_required_data_chain_cache

root = Path(sys.argv[1])
with offline_runtime(root, method="spawn", defer_parent_transport=True):
    summary = warm_required_data_chain_cache(**warmup_kwargs(root, representative_config()))
assert summary["status"] == "ready", summary
assert summary["fetched_shards"] == 8, summary
out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,args="], text=True)
me = os.getpid()
children = [
    (int(parts[0]), parts[2])
    for line in out.splitlines()
    for parts in [line.strip().split(None, 2)]
    if len(parts) == 3 and int(parts[1]) == me and "ps -eo" not in parts[2]
]
assert not children, children
assert "pandas" not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-B", "-c", code, str(tmp_path)],
        check=True, cwd=Path(__file__).resolve().parents[1],
    )
