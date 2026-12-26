"""Offline scan through cross-symbol recommendations. Run with the test Python.

Use --source-root for the baseline and candidate. Each sample processes fresh
decisions from the same synthetic quotes. Compare output hashes as well as time.
"""
from __future__ import annotations

import argparse
from contextlib import chdir
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
from time import perf_counter

import pytest


def prepare_scan(fixture, root, mode, *, dense=False, capture=None, capture_decision=None):
    strategy = fixture._strategy(mode)
    portfolio = fixture._portfolio()
    # Keep the same price span when increasing the number of contracts.
    count, strike_step, premium_step = (500, .1, .006) if dense else (100, .5, .03)
    frames = {
        symbol: fixture.pd.DataFrame([
            fixture._put_quote(symbol, 75 + i * strike_step, 1 + i * premium_step)
            if mode == "put" else fixture._quote(symbol, 90 + i * strike_step)
            for i in range(count)
        ])
        for symbol in ("NVDA", "MSFT")
    }
    return prepare_frames(fixture, root, mode, frames.items(), strategy, portfolio, capture, capture_decision)


def prepare_frames(fixture, root, mode, frames, strategy, portfolio, capture, capture_decision):
    from domain.domain.strategy_core import rank_candidates

    def scan():
        candidates, decisions, summaries = [], [], []

        def collect(_mode, rows):
            if capture is None:
                candidates.extend(rows)
            else:
                candidates.extend(capture(rows, experience=False))

        for symbol, frame in frames:
            common = dict(
                symbol=symbol, symbol_cfg={}, required_data_dir=root, required_data_frame=frame,
                resolved_strategy=strategy, exchange_rate_converter=fixture.CONVERTER,
                final_candidates_sink_fn=collect,
                candidate_decisions_sink_fn=lambda _, rows: decisions.extend(
                    capture_decision(rows) if capture_decision else rows
                ),
            )
            if mode == "put":
                summaries.extend(fixture.run_sell_put_scan_and_summarize(
                    **common, sp={"strategy": "insurance_underwriting", "max_strike": 100},
                    portfolio_ctx=portfolio,
                ))
            else:
                summaries.append(fixture.run_sell_call_scan_and_summarize(
                    **common, cc={"strategy": "insurance_underwriting"},
                    stock={"shares": 200, "can_sell_qty": 200, "avg_cost": 80},
                    portfolio_ctx={
                        "filters": {"account": "lx"}, "portfolio_source_name": "futu",
                        "capacity_authority": {
                            "status": "available", "source": "opend", "futu_account_id": "123",
                            "logical_account": "lx", "trd_env": "REAL", "market": strategy.market,
                        },
                    },
                    locked_shares_status="available", locked_shares_by_symbol={"NVDA": 100},
                    locked_shares_unavailable_by_symbol={},
                ))
        # The pipeline keeps symbol order until the sealer ranks the decisions.
        if capture is None:
            candidates = rank_candidates(candidates, mode=mode)
        return candidates, decisions, summaries

    return scan


def benchmark(fixture, root, repeats):
    scans = {mode: prepare_scan(fixture, root, mode) for mode in ("put", "call")}

    def digest(result):
        data = json.dumps(result, sort_keys=True, default=str).replace(str(root), "{root}")
        return hashlib.sha256(data.encode()).hexdigest()

    reports = {}
    for mode, scan in scans.items():
        ranked, decisions, summaries = scan()
        if len(decisions) != 200 or not 0 < len(ranked) < 200 or not all(s["top_contract"] for s in summaries):
            raise ValueError("benchmark requires both rejected contracts and recommendations")
        reports[mode] = dict(decisions=len(decisions), accepted=len(ranked),
                             top=[s["top_contract"] for s in summaries],
                             sha256=digest((ranked, decisions, summaries)), samples_ms=[])

    combined = []
    for _ in range(repeats):
        start = perf_counter()
        puts = scans["put"]()
        split = perf_counter()
        calls = scans["call"]()
        end = perf_counter()
        combined.append((end - start) * 1000)
        reports["put"]["samples_ms"].append((split - start) * 1000)
        reports["call"]["samples_ms"].append((end - split) * 1000)
        if digest(puts) != reports["put"]["sha256"] or digest(calls) != reports["call"]["sha256"]:
            raise ValueError("scan output changed between samples")
        del puts, calls
    reports["combined"] = dict(samples_ms=combined)
    for report in reports.values():
        report["median_ms"] = statistics.median(report["samples_ms"])
    return reports


def benchmark_seal_once(fixture, root, *, dense=False, pipeline_capture=False):
    """Measure one fresh process including scan imports and synthetic snapshot sealing."""
    import resource
    import test_opening_candidate_snapshot as snapshot
    from src.application import pipeline_watchlist

    def peak_mb():
        scale = 1 if sys.platform == "darwin" else 1024
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale / 1_000_000, 2)

    # Older revisions kept the lists until the pipeline returned.
    take_rows = getattr(pipeline_watchlist, "_take_candidate_rows", lambda rows: rows)
    capture = None
    capture_decision = None
    if pipeline_capture:
        capture = getattr(pipeline_watchlist, "_capture_opening_candidates", None)
        if capture is None:
            capture_one = getattr(pipeline_watchlist, "_capture_opening_candidate", lambda row, **_: dict(row))

            def capture(rows, *, experience):
                return (capture_one(row, experience=experience) for row in rows)
        capture_decision = getattr(pipeline_watchlist, "capture_opening_decisions", None)
        if capture_decision is None:
            capture_record = getattr(pipeline_watchlist, "capture_opening_decision", dict)

            def capture_decision(rows):
                return map(capture_record, rows)
    scans = {mode: prepare_scan(fixture, root, mode, dense=dense, capture=capture,
                                capture_decision=capture_decision) for mode in ("put", "call")}
    final, evaluations, summaries = {}, {}, {}
    before = peak_mb()
    start = perf_counter()
    for mode, scan in scans.items():
        final[mode], evaluations[mode], summaries[mode] = scan()
    after_scan = peak_mb()
    sealed = snapshot._seal_snapshot(
        root, run_id="run-1",
        scan_statuses=[snapshot._scan_status(symbol, mode, "completed")
                       for mode in scans for symbol in ("NVDA", "MSFT")],
        final_candidates=take_rows(final), candidate_evaluations=take_rows(evaluations),
    )
    elapsed = perf_counter() - start
    decisions = len(sealed["candidate_decisions"])
    accepted = len(sealed["ranked_candidates"])
    expected = (2000, 804) if dense else (400, 164)
    if (decisions, accepted) != expected:
        raise ValueError("unexpected synthetic snapshot coverage")
    return dict(before_scan_mb=before, after_scan_peak_mb=after_scan, peak_mb=peak_mb(),
                seconds=round(elapsed, 4), decisions=decisions, accepted=accepted,
                content_sha256=sealed["content_sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--repeats", type=int, default=11)
    mode.add_argument("--seal-once", action="store_true",
                      help="measure one scan and snapshot peak RSS, repeat in fresh processes")
    mode.add_argument("--seal-dense", action="store_true",
                      help="like --seal-once with 500 contracts per symbol and side (2000 total)")
    mode.add_argument("--seal-pipeline", action="store_true",
                      help="seal 2000 decisions in pipeline capture order, ranking only at seal time")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    source = args.source_root.resolve()
    sys.path[:0] = [str(source), str(Path(__file__).resolve().parents[1] / "tests")]
    import cash_evidence_helpers
    import test_strategy_core_integration as fixture

    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as patch:
        root = fixture.frozen_scan.__wrapped__(Path(tmp), patch)
        patch.setattr(cash_evidence_helpers, "datetime", fixture.scan_sell_put.datetime)
        if args.seal_once or args.seal_dense or args.seal_pipeline:
            # Stable relative quote paths keep the decision hashes comparable.
            with chdir(root):
                report = benchmark_seal_once(fixture, Path("."), dense=args.seal_dense or args.seal_pipeline,
                                             pipeline_capture=args.seal_pipeline)
        else:
            report = benchmark(fixture, root, args.repeats)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
