"""Offline opening-chain comparison using the formal planner and disk rate gates.

Run from the repo root with ``python -m scripts.benchmark_opening_chain_warmup``.
Both single-day and native date-range requests are replayed. The final two
scenarios per market straddle the ten-call window after pre-opening warmup.
Only provider transport and the rate gate's clock/sleep are replaced. Both arms
start with empty caches, use the same two-account union and default limits, and
run formal merged specs serially through one in-process gateway pool. Timings represent
planning + chain + contract snapshot work, not a complete scheduled Tick.
Totals count provider DATA requests (chain, expiration, snapshot, market-state).
Connections have a synthetic 0.1 s cost; real SDK readiness probes, connection
and shutdown costs are not modeled. Fork inherits the network trap and spawn
reinstalls it. The shared trace records attempts even if application code catches the error.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
import importlib
import json
import multiprocessing
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
from time import perf_counter
from typing import Any, Callable, Iterator

from src.application import opend_utils
from src.application.multi_tick import opening_chain_warmup
from src.application.opend_fetch_config import opend_fetch_kwargs, resolve_opend_fetch_config
from src.application.required_data_prefetch_planning import build_cross_account_prefetch_config
from src.infrastructure.futu_gateway import FutuGateway
from src.application.futu_portfolio_context import build_futu_portfolio_context, build_futu_position_snapshot


@contextmanager
def _patch_object(target: Any, attribute: str, replacement: Any) -> Iterator[None]:
    sentinel = object()
    original = getattr(target, attribute, sentinel)
    setattr(target, attribute, replacement)
    try:
        yield
    finally:
        if original is sentinel:
            delattr(target, attribute)
        else:
            setattr(target, attribute, original)


@contextmanager
def _patch_target(dotted_path: str, replacement: Any) -> Iterator[None]:
    # Resolve module.attr or module.Class.attr without importing unittest.mock/asyncio.
    parts = dotted_path.split(".")
    for split in range(len(parts) - 1, 0, -1):
        try:
            owner: Any = importlib.import_module(".".join(parts[:split]))
        except ModuleNotFoundError:
            continue
        for attr in parts[split:-1]:
            owner = getattr(owner, attr)
        with _patch_object(owner, parts[-1], replacement):
            yield
        return
    raise ModuleNotFoundError(dotted_path)


TRADING_DATE = date(2026, 11, 12)
EXPIRATIONS = ["2026-12-04", "2026-12-18"]
SYMBOLS = {
    "US": ["ALFA", "BETA", "GAMMA", "DELTA", "EPSI", "ZETA"],
    "HK": ["0700.HK", "9988.HK", "0005.HK", "1299.HK", "3690.HK", "9618.HK"],
}


class VirtualClock:
    def __init__(self, root: Path, *, create: bool = True) -> None:
        self.path = Path(root) / ".virtual_clock.bin"
        if create or not self.path.exists():
            self.path.write_bytes(struct.pack("<d", 1000.0))

    def now(self) -> float:
        with self.path.open("r+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
            try:
                return float(struct.unpack("<d", stream.read(8))[0])
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def advance(self, seconds: float) -> None:
        delta = max(0.000001, float(seconds))
        with self.path.open("r+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                current = float(struct.unpack("<d", stream.read(8))[0])
                stream.seek(0)
                stream.write(struct.pack("<d", current + delta))
                stream.flush()
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def representative_config(market: str = "US", *, symbol_count: int | None = None) -> dict[str, Any]:
    symbols = SYMBOLS[market]
    if symbol_count is not None:
        if not 1 <= symbol_count <= 36:
            raise ValueError("scaled fixture supports 1 to 36 symbols")
        symbols = [f"{1000+i:04d}.HK" if market == "HK" else f"TST{chr(65+i//26)}{chr(65+i%26)}"
                   for i in range(symbol_count)]
    configs = {}
    for account, min_dte, max_dte, min_call in (
        ("alpha", 15, 30, 105.0), ("beta", 25, 45, 110.0),
    ):
        configs[account] = {"symbols": [
            {
                "symbol": symbol, "broker": market,
                "fetch": {"source": "futu", "host": "offline", "port": 11111},
                "sell_put": {"enabled": index % 3 != 1, "strategy": "insurance_underwriting",
                             "min_dte": min_dte, "max_dte": max_dte,
                             "min_strike": 85.0, "max_strike": 95.0},
                "sell_call": {"enabled": index % 3 != 0, "strategy": "insurance_underwriting",
                              "min_dte": min_dte, "max_dte": max_dte,
                              "min_strike": min_call, "max_strike": 125.0},
            }
            for index, symbol in enumerate(symbols)
        ]}
    return build_cross_account_prefetch_config(
        base_config={"symbols": []}, account_configs=configs,
        prepared_portfolio_contexts=_holdings(market, symbols, datetime.now(timezone.utc)),
    )

def _holdings(market: str, symbols: list[str], observed_at: datetime) -> dict[str, dict]:
    # No portfolio transport is involved; these are declared offline holdings.
    contexts = {}
    observed = observed_at.isoformat()
    for account in ("alpha", "beta"):
        rows = [{"code": opend_utils.normalize_underlier(symbol).code,
                 "qty": 100, "cost_price": 100.0, "can_sell_qty": 100,
                 "sec_type": "STOCK"} for symbol in symbols]
        snapshot = build_futu_position_snapshot(
            rows=rows, broker_account_ref={"broker_id": "futu", "external_account_id": account,
                "environment": "REAL", "account_label": account, "broker_account_id": f"futu:REAL:{account}"},
            markets=[market], asset_types=["stock", "option"],
            observed_at_utc=observed, completeness="complete",
        )
        contexts[account] = build_futu_portfolio_context(
            balance_rows=[], position_rows=rows, account=account, futu_account_id=account,
            broker_account_identifiers={account}, trd_env="REAL", capacity_market=market.lower(),
            source_observed_at=observed, position_snapshot_input=snapshot,
        )
    return contexts


def seed_prior_holdings(root: Path, config: dict, *, age_seconds: int = 60) -> None:
    """Write synthetic, account-bound fixtures only under a fresh benchmark root."""
    from src.application.account_config import build_account_runtime_config
    from src.application.prepared_portfolio_context import PREPARED_PORTFOLIO_CONTEXT_SCHEMA
    from src.application.source_receipts import sha256_bytes
    from src.application.tick_run_workspace import canonical_account_run_config_bytes

    market = config["symbols"][0]["broker"]
    symbols = sorted({item["symbol"] for item in config["symbols"]})
    observed = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    run = root.resolve() / "output_runs" / "fixture"
    pointer = root / "output_shared" / "state" / "last_run_dir.txt"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    with pointer.open("x") as stream:
        stream.write(str(run))
    for account, context in _holdings(market, symbols, observed).items():
        cfg = build_account_runtime_config(
            base_cfg=config, cfg_path=root / "config.us.json", account=account, markets_to_run=[market],
        )
        state = run / "accounts" / account / "state"
        state.mkdir(parents=True)
        raw = json.dumps(context).encode()
        digest = sha256_bytes(raw)
        name = f"portfolio_context.{digest}.json"
        (state / name).write_bytes(raw)
        (state / "prepared_portfolio_context.v1.json").write_text(json.dumps({
            "schema_version": PREPARED_PORTFOLIO_CONTEXT_SCHEMA, "status": "ready",
            "account": account, "run_id": run.name, "portfolio_source_name": "futu",
            "portfolio_source_account": account, "portfolio_context_relpath": name,
            "account_config_sha256": sha256_bytes(canonical_account_run_config_bytes(cfg)),
            "payload_sha256": digest,
        }))


def seed_prior_calls(root: Path, config: dict) -> None:
    """Model a previous scan with quote-bound calls and no portfolio fixture."""
    from src.application.account_config import build_account_runtime_config
    from src.application.source_receipts import sha256_bytes
    from src.application.strategy_scan_status import publish_strategy_scan_status, publish_strategy_scan_status_index
    from src.application.tick_run_workspace import canonical_account_run_config_bytes

    run = root.resolve() / "output_runs" / "fixture"
    pointer = root / "output_shared" / "state" / "last_run_dir.txt"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    with pointer.open("x") as stream:
        stream.write(str(run))
    market = config["symbols"][0]["broker"]
    account = "alpha"
    cfg = build_account_runtime_config(
        base_cfg=config, cfg_path=root / "config.us.json", account=account, markets_to_run=[market],
    )
    digest = sha256_bytes(canonical_account_run_config_bytes(cfg))
    report = run / "accounts" / account
    report.mkdir(parents=True)
    expected = []
    for symbol in sorted({item["symbol"] for item in cfg["symbols"] if item["sell_call"]["enabled"]}):
        scope = dict(symbol=symbol, strategy_family="covered_call", market=market)
        publish_strategy_scan_status(
            report_dir=report, run_id=run.name, account=account, status="completed",
            candidate_count=0, snapshot_id=f"fixture-{symbol}", receipt_relpath=f"{symbol}.json", **scope,
        )
        expected.append(dict(**scope, strategy_mode="call", candidate_owner="opening",
                             account_config_sha256=digest))
    publish_strategy_scan_status_index(
        report_dir=report, run_id=run.name, account=account, account_config_sha256=digest,
        expected=expected, run_mode={"scan_mode": "standard", "executable": True},
    )


class FakeProvider:
    name = "opend"
    strikes = (90.0, 100.0, 110.0, 130.0)
    trading_date = TRADING_DATE

    def __init__(self, root: Path, clock: VirtualClock, *, linger: bool = False) -> None:
        self.gateway_type = FakeGateway
        self.root = root
        self.clock = clock
        self.phase = "warmup"
        self.linger = linger
        self.parent_pid = os.getpid()
        self.thread_started = False

    def record(self, endpoint: str, **data: Any) -> None:
        record = {"phase": self.phase, "endpoint": endpoint, "at": self.clock.now(), "pid": os.getpid(), **data}
        with (self.root / "provider.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")

    def open_quote_gateway(self, **_kwargs: Any) -> Any:
        self.record("connect")
        self.clock.advance(0.1)
        if self.linger and not self.thread_started and os.getpid() != self.parent_pid:
            self.thread_started = True
            # Models a provider callback thread surviving gateway.close().
            threading.Thread(target=threading.Event().wait, daemon=False).start()
        return self.gateway_type(self)

    def get_pooled_quote_gateway(self, pool: Any, **kwargs: Any) -> Any:
        return pool.get_gateway(**kwargs)

    def get_underlier_observations(self, *args: Any, **kwargs: Any) -> Any:
        from src.application import opend_market_snapshot_fetching as snapshots

        return snapshots.get_underlier_observations_opend(*args, **kwargs)

    def discover_option_expirations(self, *args: Any, **kwargs: Any) -> Any:
        from src.application import opend_symbol_chain_fetching as chains

        return chains.discover_option_expirations(*args, **kwargs)

    def fetch_option_chains(self, **kwargs: Any) -> Any:
        from src.application import opend_symbol_chain_fetching as chains

        request = kwargs["request"]
        self.record("chain_request", symbol=request.symbol, expirations=request.expirations,
                    option_types=request.option_types)
        return chains.fetch_option_chains(**kwargs)

    def build_fetch_symbol_request(self, **kwargs: Any) -> Any:
        from src.application.opend_symbol_fetching import FetchSymbolRequest

        return FetchSymbolRequest(**kwargs)

    def fetch_symbol_request(self, request: Any) -> dict[str, Any]:
        import pandas as pd
        from src.application import opend_market_snapshot_fetching as snapshots
        from src.application import opend_symbol_chain_fetching as chains
        from src.application.opend_symbol_fetching import _filter_option_chain_for_request

        # Exercise the same snapshot batching and completeness checks as the worker.
        self.record("formal_request", symbol=request.symbol,
                    expirations=request.explicit_expirations, option_types=request.option_types)
        gateway = request.gateway
        assert gateway is not None
        result = chains.fetch_symbol_option_chain(
            gateway=gateway, request=request, underlier_code=opend_utils.normalize_underlier(request.symbol).code,
            today=self.trading_date,
            explicit_expirations_norm=request.explicit_expirations,
            limits=request.limits,
        )
        frame, _sides = _filter_option_chain_for_request(
            chain=pd.DataFrame(result.rows), option_types=request.option_types,
            min_strike=request.min_strike, max_strike=request.max_strike,
            side_strike_windows=request.side_strike_windows,
        )
        rows = frame.drop(columns=["_ot"]).to_dict("records")
        codes = [row["code"] for row in rows]
        if codes:
            quotes = snapshots.fetch_option_snapshots(
                option_codes=codes, gateway=gateway, base_dir=request.effective_base_dir,
                snapshot_limit=request.limits.market_snapshot,
                snapshot_batch_size=request.snapshot_batch_size,
                snapshot_fallback_max_codes=request.snapshot_fallback_max_codes,
                snapshot_fallback_batch_size=request.snapshot_fallback_batch_size,
                no_retry=request.no_retry, capture_provider_responses=False,
            )
            if not quotes.complete or quotes.errors or set(quotes.snap_map) != set(codes):
                raise ValueError("incomplete option snapshots in offline replay")
            for row in rows:
                quote = quotes.snap_map[row["code"]]
                row.update(bid=quote["bid_price"], ask=quote["ask_price"], delta=quote["option_delta"],
                           snapshot_multiplier=quote["lot_size"])
        return {"rows": rows, "meta": result.fetch_meta}



class FakeGateway:
    def __init__(self, provider: FakeProvider) -> None:
        self.provider = provider

    def is_connected(self) -> bool:
        return True

    def close(self) -> None:
        self.provider.record("close")

    def get_snapshot_with_request_hook(self, codes, *, before_request, **kwargs):
        before_request()
        return self.get_snapshot(codes, **kwargs)

    def get_snapshot(
        self, codes: list[str], *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        import pandas as pd

        self.provider.record("snapshot", codes=list(codes))
        self.provider.clock.advance(0.2)
        if codes and (".PUT." in codes[0] or ".CALL." in codes[0]):
            return pd.DataFrame([
                {"code": code, "bid_price": 2.0, "ask_price": 2.1, "lot_size": 100,
                 "option_delta": -0.3 if ".PUT." in code else 0.3}
                for code in codes
            ])
        return pd.DataFrame([
            {"code": code, "last_price": 100.0, "update_time": "2026-11-12 10:00:00-05:00",
             "sec_status": "NORMAL", "suspension": False}
            for code in codes
        ])

    def get_market_state(
        self, codes: list[str], *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        import pandas as pd

        self.provider.record("market_state", codes=list(codes))
        self.provider.clock.advance(0.2)
        return pd.DataFrame([{"code": code, "market_state": "MORNING"} for code in codes])

    def get_option_expiration_dates(
        self, code: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        import pandas as pd

        self.provider.record("expiration", code=code)
        self.provider.clock.advance(0.2)
        return pd.DataFrame({"strike_time": EXPIRATIONS})

    def get_option_chain(self, *, code: str, start: str, end: str,
                         option_type: Any = None, **_kwargs: Any) -> Any:
        import pandas as pd

        scope = str(getattr(option_type, "value", option_type) or "both").upper()
        self.provider.record("chain", code=code, expiration=start, end=end, option_type=scope)
        self.provider.clock.advance(0.4)
        sides = ["PUT", "CALL"] if scope == "BOTH" else [scope]
        return pd.DataFrame([
            {"code": f"{code}.{expiry}.{side}.{strike}", "strike_time": expiry, "expiration": expiry,
             "option_type": side, "strike_price": strike, "lot_size": 100}
            for expiry in EXPIRATIONS if start <= expiry <= end
            for side in sides for strike in self.provider.strikes
        ])


class FakeRangeGateway(FakeGateway, FutuGateway):
    """Exercise the native range path with only in-memory transport."""


def _run_offline_subprocess_worker(spec_json: str, progress_fd: int) -> None:
    spec = json.loads(spec_json)
    root = Path(spec["root"])
    provider = FakeProvider(root, VirtualClock(root, create=False), linger=bool(spec["linger"]))
    provider.parent_pid = int(spec["parent_pid"])
    if spec.get("strikes"):
        provider.strikes = tuple(float(value) for value in spec["strikes"])
    if spec.get("native_ranges"):
        provider.gateway_type = FakeRangeGateway
    with _offline_transport(provider):
        provider.record("worker_start", method="spawn")
        opening_chain_warmup._run_subprocess_worker(progress_fd)


@contextmanager
def _network_trap(provider: FakeProvider) -> Iterator[None]:
    def reject_network(*_args: Any, **_kwargs: Any) -> None:
        provider.record("forbidden_network")
        raise AssertionError("offline benchmark attempted network transport")

    with ExitStack() as stack:
        stack.enter_context(_patch_target("socket.socket.connect", reject_network))
        stack.enter_context(_patch_target("socket.create_connection", reject_network))
        yield


@contextmanager
def offline_runtime(
    root: Path, *, linger: bool = False, method: str = "fork", defer_parent_transport: bool = False,
) -> Iterator[FakeProvider]:
    root.mkdir(parents=True, exist_ok=True)
    provider = FakeProvider(root, VirtualClock(root), linger=linger)
    with ExitStack() as stack:
        if method == "spawn":
            def child_command(progress_fd: int) -> list[str]:
                flags = ["-BS"] if sys.flags.no_site else ["-B"]
                spec = json.dumps({
                    "root": str(root.resolve()),
                    "linger": bool(provider.linger),
                    "parent_pid": int(provider.parent_pid),
                    "strikes": list(provider.strikes),
                    "native_ranges": provider.gateway_type is FakeRangeGateway,
                }, separators=(",", ":"))
                return [
                    sys.executable, *flags, "-m", "scripts.benchmark_opening_chain_warmup",
                    "--offline-warmup-worker", spec, "--progress-fd", str(progress_fd),
                ]

            stack.enter_context(_patch_object(opening_chain_warmup, "_child_command", child_command))
        else:
            context = multiprocessing.get_context("fork")
            stack.enter_context(_patch_object(opening_chain_warmup.multiprocessing, "get_context", lambda _mode: context))
        if defer_parent_transport and method == "spawn":
            stack.enter_context(_network_trap(provider))
        else:
            stack.enter_context(_offline_transport(provider))
        yield provider


@contextmanager
def _offline_transport(provider: FakeProvider) -> Iterator[None]:
    from src.application.opend_rate_gate import OpenDRateGate
    from src.infrastructure.futu_gateway_pool import ThreadLocalFutuGatewayPool

    clock = provider.clock
    real_gate_init = OpenDRateGate.__init__

    def gate_init(self: Any, **kwargs: Any) -> None:
        kwargs.update(clock=clock.now, sleep=clock.advance)
        real_gate_init(self, **kwargs)
        self._wall_clock = clock.now
        # Gates are exercised serially here: replace only their condition wait
        # with virtual elapsed time, retaining the real sliding-window checks.
        self._cv.wait = lambda timeout=None: clock.advance(timeout or 0.0)

    with ExitStack() as stack:
        from src.application.provider_admission import (
            _OpenDMarketQuoteAdapter,
            _OpenDOptionChainAdapter,
            override_market_provider_for_test,
        )

        stack.enter_context(_network_trap(provider))
        stack.enter_context(
            override_market_provider_for_test(
                getattr(provider, "name", "opend"),
                quote_port=_OpenDMarketQuoteAdapter(provider),
                option_chain_port=_OpenDOptionChainAdapter(provider),
            )
        )
        # A reused temporary path must not retain a gate bound to another
        # fixture's virtual clock. Restore the real registry on context exit.
        stack.enter_context(_patch_target("src.application.option_chain_fetching._RATE_GATE_CACHE", {}))
        for target, replacement in (
            ("src.application.provider_admission.resolve_market_data_provider_name", lambda _cfg=None: getattr(provider, "name", "opend")),
            ("src.application.opend_symbol_chain_fetching.build_ready_futu_quote_gateway", provider.open_quote_gateway),
            ("src.infrastructure.futu_gateway.build_ready_futu_quote_gateway", provider.open_quote_gateway),
            ("src.application.opend_utils.get_trading_date", lambda _market: provider.trading_date),
            ("src.application.multi_tick.required_data_prefetch._gateway_pool", ThreadLocalFutuGatewayPool()),
            ("src.application.opend_rate_gate.OpenDRateGate.__init__", gate_init),
        ):
            stack.enter_context(_patch_target(target, replacement))
        yield


def formal_plan(root: Path, config: dict[str, Any]) -> list[Any]:
    from src.application.multi_tick import required_data_prefetch as prefetch

    limits = prefetch._resolve_opend_fetch_cfg(config)
    symbols = prefetch.build_prefetch_symbol_plan(prefetch.resolve_watchlist_config(config)).symbol_cfgs
    plans = list(prefetch._build_prefetch_fetch_plans(
        symbols, market_data_provider="opend", base=root,
        shared_required=root / "output_shared/required_data",
        opend_fetch_cfg=limits, snapshot_batch_size=200,
    ).values())
    assert all(plan.projection_outcome == "success_rows" for plan in plans), [plan.to_debug_dict() for plan in plans]
    return plans


def warmup_kwargs(root: Path, config: dict[str, Any], *, seconds: float = 5.0) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return dict(
        base=root, base_cfg=config, cfg_path=root / "config.us.json", accounts=["alpha", "beta"],
        markets_to_run=[config["symbols"][0]["broker"]], symbols_arg=None,
        next_formal_target_utc=(now + timedelta(seconds=seconds + 130)).isoformat(),
        worker_stop_at_utc=(now + timedelta(seconds=seconds)).isoformat(),
        lock_release_by_utc=(now + timedelta(seconds=seconds + 10)).isoformat(),
    )


def run_comparison(
    root: Path, *, warmup: bool, market: str = "US", linger: bool = False, native_ranges: bool = False,
    symbol_count: int | None = None, prior_age_seconds: int | None = None,
    prior_calls: bool = False, dense: bool = False, method: str = "fork",
) -> dict[str, Any]:
    config = representative_config(market, symbol_count=symbol_count)
    # Allow four 30-second rate windows. Virtual sleep advances
    # provider time only, so reject any run that overflows the budget.
    budget = 120.0
    # A cold replay has no child. Avoid launching a spawn resource tracker for its clock.
    defer_transport = warmup and method == "spawn"
    with offline_runtime(root, linger=linger, method=method if warmup else "fork",
                         defer_parent_transport=defer_transport) as provider:
        if dense:
            provider.strikes = tuple(i / 2 for i in range(170, 251))
        if native_ranges:
            provider.gateway_type = FakeRangeGateway
        if prior_age_seconds is not None:
            seed_prior_holdings(root, config, age_seconds=prior_age_seconds)
        elif prior_calls:
            seed_prior_calls(root, config)
        total_started = provider.clock.now()
        local_warmup_started = perf_counter()
        summary = opening_chain_warmup.warm_required_data_chain_cache(**warmup_kwargs(root, config, seconds=budget)) if warmup else None
        warmup_seconds = provider.clock.now() - total_started
        # Same pre-opening lead for each arm; rate-state and day cache survive.
        assert warmup_seconds <= budget
        provider.clock.advance(budget + 130 - warmup_seconds)
        provider.phase = "formal"
        formal_started = provider.clock.now()
        local_started = perf_counter()
        from src.application.multi_tick import required_data_prefetch as prefetch
        from src.application.required_data_fetching import build_fetch_request_from_spec
        from src.infrastructure.futu_gateway_pool import ThreadLocalFutuGatewayPool

        with ExitStack() as formal_stack:
            if defer_transport:
                formal_stack.enter_context(_offline_transport(provider))
            plans = formal_plan(root, config)
            plan_debug = [plan.to_debug_dict() for plan in plans]
            pool = ThreadLocalFutuGatewayPool()
            batch = prefetch.resolve_opend_batch_config(config)
            payloads = []
            try:
                for plan in plans:
                    for spec in plan.merged_specs:
                        request = build_fetch_request_from_spec(
                            spec=spec, chain_cache=True, opend_fetch_config=opend_fetch_kwargs(config),
                            spot_override=plan.spot_reference,
                            underlier_observation=plan.underlier_observation.to_dict(),
                        )
                        gateway = provider.get_pooled_quote_gateway(
                            pool, host=request.host, port=request.port, chain_cache=True,
                        )
                        payloads.append(prefetch._fetch_symbol_for_required_data_request(
                            request=request, base=root, gateway=gateway, batch_cfg=batch,
                        ))
            finally:
                pool.close_registered()
        local_formal_fetch_s = perf_counter() - local_started
        assert all(payload["meta"]["status"] == "ok" for payload in payloads), payloads
        records = [json.loads(line) for line in (root / "provider.jsonl").read_text().splitlines()]
        forbidden_network_calls = sum(row["endpoint"] == "forbidden_network" for row in records)
        assert forbidden_network_calls == 0, records
        if warmup and method == "spawn":
            workers = [row for row in records if row["endpoint"] == "worker_start"]
            if (len(workers) != 1 or workers[0]["method"] != "spawn"
                    or workers[0]["pid"] == os.getpid() or summary["status"] != "ready"):
                raise RuntimeError(f"spawn warmup did not complete: {summary}")
        counts = {phase: dict(Counter(row["endpoint"] for row in records if row["phase"] == phase))
                  for phase in ("warmup", "formal")}
        endpoint_names = {"snapshot", "market_state", "expiration", "chain"}
        total_calls = sum(row["endpoint"] in endpoint_names for row in records)
        return {
            "warmup": summary, "warmup_seconds": round(warmup_seconds, 3),
            "opening_seconds": round(provider.clock.now() - formal_started, 3),
            "local_formal_fetch_s": local_formal_fetch_s,
            "local_warmup_started": local_warmup_started,
            "local_formal_started": local_started,
            "counts": counts, "total_provider_data_calls": total_calls,
            "forbidden_network_calls": forbidden_network_calls,
            "total_chain_calls": sum(row["endpoint"] == "chain" for row in records),
            "opening_chain_calls": sum(row["endpoint"] == "chain" and row["phase"] == "formal" for row in records),
            "opening_cache_hits": sum(len(payload["meta"]["from_cache_expirations"]) for payload in payloads),
            "limits": resolve_opend_fetch_config(config),
            "plans": plan_debug, "records": records,
            "output_rows": [payload["rows"] for payload in payloads],
            "formal_open_at": formal_started,
            "opening_rate_gate_wait_seconds": round(sum(payload["meta"]["rate_gate_wait_sec"] for payload in payloads), 3),
            "chain_cache_bytes": sum(path.stat().st_size for path in (root / "cache/opend_option_chain").rglob("*.json")),
        }


def scaled_comparison(root: Path, market: str, symbol_count: int) -> dict[str, Any]:
    """Compare identical formal demand with and without recent holding evidence."""
    cold, warm, recent, history = [
        run_comparison(root / phase, market=market, symbol_count=symbol_count,
                       native_ranges=True, warmup=phase != "cold",
                       prior_age_seconds=60 if phase == "recent" else None, prior_calls=phase == "history")
        for phase in ("cold", "warm", "recent", "history")
    ]
    assert len(cold["plans"]) == symbol_count and all(cold["output_rows"])
    for sample in (warm, recent, history):
        assert sample["warmup"]["status"] == "ready"
        assert len(sample["plans"]) == symbol_count
        assert sample["output_rows"] == cold["output_rows"]
        assert sample["total_chain_calls"] == cold["total_chain_calls"]
        assert sample["warmup"]["option_contract_snapshot_requested_codes"] == 0
    return {
        "market": market, "symbols": symbol_count,
        "cold_seconds": cold["opening_seconds"], "warmup_seconds": warm["warmup_seconds"],
        "prewarmed_symbols": warm["warmup"]["completed_symbols"],
        "opening_seconds": warm["opening_seconds"],
        "opening_chain_calls": warm["opening_chain_calls"],
        "opening_rate_gate_wait_seconds": warm["opening_rate_gate_wait_seconds"],
        "opening_connections": warm["counts"]["formal"]["connect"],
        **{label: {
            "warmup_seconds": sample["warmup_seconds"],
            "prewarmed_symbols": sample["warmup"]["completed_symbols"],
            "opening_seconds": sample["opening_seconds"],
            "opening_chain_calls": sample["opening_chain_calls"],
            "opening_rate_gate_wait_seconds": sample["opening_rate_gate_wait_seconds"],
        } for label, sample in (("recent_holdings", recent), ("prior_calls_only", history))},
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="om-opening-chain-offline-") as raw:
        root = Path(raw)
        for market in SYMBOLS:
            for native_ranges in (False, True):
                route = "range" if native_ranges else "single_day"
                for enabled in (False, True):
                    result = run_comparison(
                        root / market / route / ("warm" if enabled else "cold"),
                        warmup=enabled, market=market, native_ranges=native_ranges,
                    )
                    for key in ("plans", "records", "output_rows"):
                        result.pop(key)
                    print(json.dumps({"market": market, "route": route, **result}, indent=2))
            for count in (30, 36):
                print(json.dumps(scaled_comparison(root / market / str(count), market, count)))


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--offline-warmup-worker" and sys.argv[3] == "--progress-fd":
        _run_offline_subprocess_worker(sys.argv[2], int(sys.argv[4]))
    else:
        main()
