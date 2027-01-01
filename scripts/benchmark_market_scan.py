"""Offline market replay, one fresh process per sample.

Run python -m scripts.benchmark_market_scan HK history (or US cold).
The planner merges two synthetic accounts. One synthetic account scans the
union. Contract identities, strikes, expirations and lots come from the chain.
Bid/ask, Greeks, balances, calendar, stock coverage and dependency files are
fixtures. No real provider, scheduled Tick, delivery or account operations.
Provider times are virtual. Modeled formal time adds serial transport and gate
waits to local formal fetching, strategy scans, sealing, manifest publication
and metrics writes. The default history contains 10,000 synthetic prior ticks.
History preparation and verification are outside the timed interval.
It excludes pre-opening work and Python startup. Local total includes the
fixture harness and pre-opening replay. Peak RSS includes imports in this process only.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, chdir
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import resource
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace


from scripts import benchmark_opening_chain_warmup as chains


def peak_mb():
    scale = 1 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale / 1e6, 2)


def _calendar(root, market, groups, now):
    from src.adapters.futu import earnings_calendar

    calendar = earnings_calendar.fetch_market_earnings_calendar(
        gateway=SimpleNamespace(get_earnings_calendar=lambda **kwargs: []),
        market=market, scan_date=now.date(), scan_at_utc=now, now_fn=lambda: now,
        expirations_by_underlier={
            chains.opend_utils.normalize_underlier(s).code: sorted({r["expiration"] for r in rows})
            for s, rows in groups.items()
        },
    )
    folder = root / "earnings_calendar"
    folder.mkdir()
    (folder / f"{market}.json").write_text(json.dumps(calendar))


def _frames(fixture, groups, market, currency, mode, now):
    for symbol, items in groups.items():
        owner = chains.opend_utils.normalize_underlier(symbol).code
        data = []
        for raw in items:
            if raw["option_type"].lower() != mode:
                continue
            strike = raw["strike_price"]
            row = fixture._quote(symbol, strike) if mode == "call" else fixture._put_quote(symbol, strike, raw["bid"])
            row.update(
                market=market, currency=currency, stock_owner=owner, contract_symbol=raw["code"],
                expiration=raw["expiration"], dte=(date.fromisoformat(raw["expiration"]) - now.date()).days,
                bid=raw["bid"], ask=raw["ask"], delta=raw["delta"],
                multiplier=raw["lot_size"], chain_multiplier=raw["lot_size"],
                snapshot_multiplier=raw["snapshot_multiplier"],
                decision_now_utc=now.isoformat(), spot_observed_at_utc=now.isoformat(),
                snapshot_received_at_utc=now.isoformat(),
            )
            data.append(row)
        if data:
            yield symbol, fixture.pd.DataFrame(data)


def _seed_history(root, market, count):
    if count < 0:
        raise ValueError("history size must be nonnegative")
    path = root / "output_shared/state/tick_metrics_history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(markets_to_run=[market], scheduler_ms=17, reason="ok", sent=False,
               accounts=[dict(account=str(i), pipeline_ms=23456, status="completed", details="交易时段" * 20)
                         for i in range(4)])
    entry = json.dumps([row], indent=2, ensure_ascii=False).encode()[1:-2]
    digest = hashlib.sha256(b"[")
    with path.open("xb") as handle:
        handle.write(b"[")
        for i in range(count):
            part = b"," + entry if i else entry
            handle.write(part)
            digest.update(part)
        handle.write(b"\n]\n")
    return digest


def replay(root, market, count, phase, *, history_rows=10_000, method="spawn"):
    now = datetime(2026, 11, 12, 15 if market == "US" else 2, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now

    history_digest = _seed_history(root, market, history_rows)
    start = perf_counter()
    result = chains.run_comparison(
        root, market=market, warmup=phase != "cold", symbol_count=count,
        prior_calls=phase == "history", native_ranges=True, dense=True, method=method,
    )
    fetched = perf_counter()
    from domain.storage.repositories import state_repo
    from scripts.benchmark_scan_to_recommendation import prepare_frames
    from src.application import opening_candidate_snapshot, pipeline_watchlist, strategy_scan_status
    import test_strategy_core_integration as fixture
    import test_opening_candidate_snapshot as snapshot
    formal_fetch_s = result["local_formal_fetch_s"]
    worker_pids = {event["pid"] for event in result["records"]
                   if event["phase"] == "warmup" and event["endpoint"] == "connect"}
    if len(worker_pids) != int(phase != "cold"):
        raise ValueError("unexpected warmup gateway process count")
    report = dict(worker_pid=next(iter(worker_pids), None),
                  market=market, phase=phase, symbols=count, worker_method=method if phase != "cold" else None,
                  virtual_preopen_s=result["warmup_seconds"],
                  local_warmup_started=result["local_warmup_started"],
                  local_formal_started=result["local_formal_started"],
                  virtual_fetch_s=result["opening_seconds"], local_fetch_replay_s=round(fetched - start, 3),
                  local_formal_fetch_s=round(formal_fetch_s, 3),
                  fetch_peak_mb=peak_mb())
    symbols = [event["symbol"] for event in result["records"] if event["endpoint"] == "formal_request"]
    groups = {}
    for symbol, rows in zip(symbols, result["output_rows"], strict=True):
        groups.setdefault(symbol, []).extend(rows)
    del result
    expected = Counter(row["code"] for rows in groups.values() for row in rows)
    if len(groups) != count or not all(groups.values()) or any(n != 1 for n in expected.values()):
        raise ValueError("incomplete or duplicate replay input")
    _calendar(root, market, groups, now)
    currency, fx = ("USD", 1 / .14) if market == "US" else ("HKD", .920000046)
    evidence = fixture._evidence(
        holdings=[fixture._holding("CNY-CASH", "现金", "cash", quantity=1_000_000, market_value_cny=1_000_000)],
        quotes=[fixture.valuation_quote(s, currency=currency, price=100, cny_price=fx * 100, fx=fx)
                for s in groups],
    )
    evidence["direct_broker_bindings"]["lx"]["market"] = market.lower()
    portfolio = fixture.cash_portfolio({
        "source_observed_at": now.isoformat(), "cash_by_currency": {currency: 100_000},
        "position_sizing_evidence": evidence, "option_ctx": fixture._portfolio()["option_ctx"],
    }, market=market.lower())
    final, evaluations, statuses = {}, {}, []
    with ExitStack() as stack:
        for module in (fixture.scan_sell_put, fixture.scan_sell_call, strategy_scan_status):
            stack.enter_context(chains._patch_object(module, "datetime", Frozen))
        stack.enter_context(chains._patch_object(snapshot, "NOW", now))
        stack.enter_context(opening_candidate_snapshot.opening_snapshot_read_scope())
        for mode in ("put", "call"):
            strategy = fixture.resolve_strategy(
                mode=mode, config=fixture.InsuranceUnderwritingConfig(min_dte=15, max_dte=45, max_abs_delta=.35),
                account="lx", market=market.lower(),
            )
            frames = _frames(fixture, groups, market, currency, mode, now)
            final[mode], evaluations[mode], _ = prepare_frames(
                fixture, root, mode, frames, strategy, portfolio,
                pipeline_watchlist._capture_opening_candidates, pipeline_watchlist.capture_opening_decisions,
            )()
            if not final[mode]:
                raise ValueError(f"missing {mode} recommendations")
            statuses.extend(snapshot._scan_status(symbol, mode, "completed") for symbol, rows in groups.items()
                            if any(row["option_type"].lower() == mode for row in rows))
        groups.clear()
        scanned = perf_counter()
        report.update(scan_peak_mb=peak_mb(), local_scan_s=round(scanned - fetched, 3))
        dependencies = snapshot._dependencies(root, "run-1", "lx")
        sealed = opening_candidate_snapshot.seal_opening_candidate_snapshot(
            base=root, run_id="run-1", account="lx", market=market,
            physical_account=snapshot._physical_account("lx", market),
            account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
            dependencies=dependencies, scan_statuses=statuses,
            final_candidates=pipeline_watchlist._take_candidate_rows(final),
            candidate_evaluations=pipeline_watchlist._take_candidate_rows(evaluations),
            run_mode={"scan_mode": "standard", "executable": True},
            sealed_at=now, read_only=True,
        )
        report["seal_peak_mb"] = peak_mb()
        manifest = snapshot._publish_opening_manifest(root, sealed)
    published = perf_counter()
    report["manifest_peak_mb"] = peak_mb()
    metrics = dict(markets_to_run=[market], accounts=[dict(account="lx", status="completed",
                   pipeline_ms=round((published - fetched) * 1000))], sent=False, reason="offline")
    state_repo.write_tick_metrics(root, "run-1", metrics)
    histories = state_repo.append_tick_metrics_history(root, "run-1", metrics)
    end = perf_counter()
    report.update(peak_mb=peak_mb(), prior_history_rows=history_rows, local_metrics_s=round(end - published, 3),
                  local_formal_finished=end)
    if history_rows:
        history_digest.update(b",")
    history_digest.update(json.dumps([metrics], indent=2, ensure_ascii=False).encode()[1:] + b"\n")
    with histories["shared"].open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").digest() != history_digest.digest():
            raise ValueError("shared history differs from the expected append")
    if json.loads(histories["run"].read_bytes()) != [metrics]:
        raise ValueError("unexpected run history")
    actual = Counter(opening_candidate_snapshot.opening_candidate_input(row)["contract_symbol"]
                     for row in sealed["candidate_decisions"])
    if actual != expected:
        raise ValueError("sealed contract identities differ from fetched contracts")
    return dict(**report, decisions=len(actual), accepted=len(sealed["ranked_candidates"]),
                modeled_formal_total_s=round(report["virtual_fetch_s"] + formal_fetch_s + (end - fetched), 3),
                local_seal_and_manifest_s=round(published - scanned, 3), local_total_s=round(end - start, 3),
                snapshot_sha256=sealed["content_sha256"], manifest_sha256=manifest["content_sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("HK", "US"))
    parser.add_argument("phase", choices=("cold", "warm", "history"))
    parser.add_argument("--symbols", type=int, choices=range(3, 37), default=36)
    parser.add_argument("--history-rows", type=int, default=10_000)
    parser.add_argument("--method", choices=("spawn", "fork"), default="spawn")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
        print(json.dumps(replay(Path("."), args.market, args.symbols, args.phase,
                                history_rows=args.history_rows, method=args.method)))
