"""Offline scan through cross-symbol recommendations. Run with the test Python.

Use --source-root for the baseline and candidate. Each sample processes fresh
decisions from the same synthetic quotes. Compare output hashes as well as time.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
from time import perf_counter

import pytest


def prepare_scan(fixture, root, mode):
    strategy = fixture._strategy(mode)
    portfolio = fixture._portfolio()
    frames = {
        symbol: fixture.pd.DataFrame([
            fixture._put_quote(symbol, 75 + i * .5, 1 + i * .03)
            if mode == "put" else fixture._quote(symbol, 90 + i * .5)
            for i in range(100)
        ])
        for symbol in ("NVDA", "MSFT")
    }
    from domain.domain.strategy_core import rank_candidates

    def scan():
        candidates, decisions, summaries = [], [], []
        for symbol, frame in frames.items():
            common = dict(
                symbol=symbol, symbol_cfg={}, required_data_dir=root, required_data_frame=frame,
                resolved_strategy=strategy, exchange_rate_converter=fixture.CONVERTER,
                final_candidates_sink_fn=lambda _, rows: candidates.extend(rows),
                candidate_decisions_sink_fn=lambda _, rows: decisions.extend(rows),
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
                            "logical_account": "lx", "trd_env": "REAL", "market": "us",
                        },
                    },
                    locked_shares_status="available", locked_shares_by_symbol={"NVDA": 100},
                    locked_shares_unavailable_by_symbol={},
                ))
        return rank_candidates(candidates, mode=mode), decisions, summaries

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--repeats", type=int, default=11)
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
        print(json.dumps(benchmark(fixture, root, args.repeats), indent=2))


if __name__ == "__main__":
    main()
