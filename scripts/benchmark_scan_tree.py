"""Sample the offline market replay from an independent process with psutil.

Run python -B -m scripts.benchmark_scan_tree HK warm. Arguments are forwarded
to benchmark_market_scan. RSS sums count shared pages in each process. Samples
can miss short peaks and are kept separate from the parent's high-water mark.
"""
from __future__ import annotations

import json
import subprocess
import sys
from time import perf_counter, sleep


def summarize(samples, start, end):
    # Require the whole observation to fit inside the phase, including the
    # child enumeration. Do not add peaks taken at different times.
    points = [(rss, count) for before, after, rss, count in samples if start <= before <= after <= end]
    if not points:
        raise ValueError("no process samples inside replay phase")
    peak, count = max(points)
    return dict(samples=len(points), peak_rss_mb=round(peak / 1e6, 2),
                processes_at_peak=count, max_processes=max(n for _, n in points))


def measure(args):
    import psutil

    command = [sys.executable, "-BS" if sys.flags.no_site else "-B",
               "-m", "scripts.benchmark_market_scan", *args]
    samples = []
    observed = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as child:
        root = psutil.Process(child.pid)
        while child.poll() is None:
            before = perf_counter()
            try:
                tree = [root, *root.children(recursive=True)]
                total = sum(process.memory_info().rss for process in tree)
            except psutil.NoSuchProcess:
                # A child exited mid-sample. Discard the incomplete observation.
                continue
            after = perf_counter()
            samples.append((before, after, total, len(tree)))
            observed.extend((before, after, process.pid) for process in tree[1:])
            sleep(0.005)
        output, _ = child.communicate()
        if child.returncode:
            raise SystemExit(child.returncode)
    result = json.loads(output)
    warmup = result.pop("local_warmup_started")
    formal = result.pop("local_formal_started")
    end = result.pop("local_formal_finished")
    if result["phase"] != "cold":
        result["warmup_tree"] = summarize(samples, warmup, formal)
        if not any(warmup <= before <= after <= formal and pid == result["worker_pid"]
                   for before, after, pid in observed):
            raise ValueError("warmup worker not observed")
    result["formal_tree"] = summarize(samples, formal, end)
    result["replay_tree"] = summarize(samples, warmup, end)
    return result


if __name__ == "__main__":
    print(json.dumps(measure(sys.argv[1:])))
