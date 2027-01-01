"""Offline two-source idle sample. Run with python -m scripts.benchmark_trade_idle.

Only the external sampler needs psutil. The measured tree contains a waiting
supervisor and a simulated listener child spawned via subprocess.Popen
(matching process_supervisor.py without multiprocessing's resource tracker).
No SDK, service entrypoint, live account or delivery operations are exercised.
Use --seconds 62 to include recurring heartbeat and empty retry checks.
The real dry-run loop writes status only in a temporary directory. Recovery,
settlement, delivery and backfill work for live accounts is excluded.
"""
from __future__ import annotations

import json
import sys
import time


def _worker(with_frames: bool, seconds: int) -> None:
    from pathlib import Path
    import tempfile
    import threading
    from types import SimpleNamespace

    def reject_external_io(event, args):
        if event in {"socket.connect", "socket.bind", "sqlite3.connect", "subprocess.Popen"}:
            raise AssertionError(event)

    sys.addaudithook(reject_external_io)
    from src.application.trades import auto_intake as intake
    from src.adapters.futu import trade_push as futu_trade_push
    from src.application.bot.control import attribution_operations
    from src.application.trades import attribution  # noqa: F401 - idle recovery imports

    if with_frames:
        import pandas  # noqa: F401 - model a process after DataFrame work

    store = SimpleNamespace(path=SimpleNamespace(is_file=lambda: True),
                            list_attribution_recovery_operations=lambda **kwargs: [])
    recovered = attribution_operations.recover_attribution_operations(
        config_key=None, config_path=None, store=store,
    )
    if recovered["checked"] != 0:
        raise AssertionError("expected an empty recovery store")

    checks = [0, 0]
    heartbeats = [0, 0]
    retries = [0, 0]
    ready = threading.Barrier(2, action=lambda: print("ready", flush=True))
    process_lock = threading.RLock()
    write_status = intake._write_listener_status

    def record_status(path, state, **kwargs):
        write_status(path, state, **kwargs)
        if kwargs["stage"] == "heartbeat":
            heartbeats[int(state["source_id"])] += 1

    def empty_retry(path, **kwargs):
        retries[int(path.parent.name)] += 1
        return []

    class OfflineListener(futu_trade_push.OpenDTradePushListener):
        def start(self, *, cancel_event, on_wait):
            index = self.port - 1

            def health():
                checks[index] += 1
                if checks[index] == 1:
                    ready.wait(timeout=5)
                return 0, {"program_status_type": "READY", "trd_logined": True}

            self._ctx = SimpleNamespace(get_global_state=health, close=lambda: None)

    # These replacements live only in the disposable simulation child.
    futu_trade_push.OpenDTradePushListener = OfflineListener
    intake._refresh_lifecycle_delivery_status = lambda *args, **kwargs: None
    intake.trade_inbox_summary = lambda path: {"pending_count": 0}
    intake.list_retryable_trade_payloads = empty_retry
    intake._write_listener_status = record_status
    intake._log = lambda message: print(message, file=sys.stderr, flush=True)

    def run(source, stop):
        directory = root / source["id"]
        directory.mkdir()
        timer = threading.Timer(seconds + 1, stop.set)
        timer.start()
        try:
            return intake._run_listener_source_loop(
                source={**source, "host": "synthetic", "port": int(source["id"]) + 1,
                        "state_path": directory / "state.json", "audit_path": directory / "audit.jsonl",
                        "status_path": directory / "status.json", "backfill": {"enabled": False}},
                repo=object(), cfg={}, cfg_path=root / "fixture.json", runtime_root=root,
                runtime_root_source="test", apply_changes=False,
                intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {}},
                receipt_callback=lambda _: {}, process_lock=process_lock, stop_event=stop,
            )
        finally:
            timer.cancel()

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        code = intake._coordinate_listener_sources([{"id": "0"}, {"id": "1"}], run_source=run)
    if code or min(checks) < seconds or min(heartbeats + retries) < 1 + seconds // 60:
        raise RuntimeError(f"incomplete idle workload: {code=} {checks=} {heartbeats=} {retries=}")
    print(json.dumps(dict(checks=checks, heartbeats=heartbeats, retries=retries)), flush=True)


def _supervise(with_frames: bool, seconds: int) -> None:
    import subprocess
    from src.interfaces.cli import trade_intake_ops  # noqa: F401 - CLI parent footprint

    flags = ["-BS"] if sys.flags.no_site else ["-B"]
    child = subprocess.Popen(
        [sys.executable, *flags, "-m", "scripts.benchmark_trade_idle",
         "--worker", str(int(with_frames)), str(seconds)],
    )
    raise SystemExit(child.wait())


def _sample(tree):
    cpu = rss = 0
    for process in tree:
        times = process.cpu_times()
        cpu += times.user + times.system
        rss += process.memory_info().rss
    return cpu, rss


def measure(with_frames: bool, seconds: int = 6) -> dict:
    import subprocess
    import psutil

    if seconds < 1:
        raise ValueError("sample duration must be positive")
    flags = ["-BS"] if sys.flags.no_site else ["-B"]
    command = [sys.executable, *flags, "-m", "scripts.benchmark_trade_idle",
               "--supervise", str(int(with_frames)), str(seconds)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as child:
        if child.stdout.readline().strip() != "ready":
            raise RuntimeError("worker did not reach idle state")
        parent = psutil.Process(child.pid)
        tree = [parent, *parent.children(recursive=True)]
        start = time.monotonic()
        cpu_start, rss_start = _sample(tree)
        rss_max = rss_start
        for tick in range(1, seconds + 1):
            time.sleep(max(0, start + tick - time.monotonic()))
            cpu_end, rss_end = _sample(tree)
            rss_max = max(rss_max, rss_end)
        elapsed = time.monotonic() - start
        output, _ = child.communicate(timeout=10)
        if child.returncode:
            raise RuntimeError(f"worker failed: {child.returncode}")
        return dict(pandas_preloaded=with_frames, processes=len(tree), **json.loads(output),
                    seconds=round(elapsed, 3), rss_start_mb=round(rss_start / 1e6, 2),
                    rss_sampled_max_mb=round(rss_max / 1e6, 2),
                    rss_end_mb=round(rss_end / 1e6, 2),
                    single_core_cpu_pct=round(100 * (cpu_end - cpu_start) / elapsed, 4))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        _worker(bool(int(sys.argv[2])), int(sys.argv[3]))
        raise SystemExit(0)
    if sys.argv[1:2] == ["--supervise"]:
        _supervise(bool(int(sys.argv[2])), int(sys.argv[3]))
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=6)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    for frames in (False, True):
        print(json.dumps(measure(frames, args.seconds)), flush=True)
