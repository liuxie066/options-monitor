from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
import subprocess
import sys
from threading import Event, current_thread

import pandas as pd
import pytest

from src.application import opend_symbol_outputs as outputs
from src.application import required_data_snapshot as snapshots
from src.adapters.futu import symbol_chain_fetching as chain_fetching
from src.application import opend_utils, required_data_planning as planning
from src.application.multi_tick import required_data_prefetch as prefetch
from src.adapters.futu.expiration_cache import option_expiration_cache_path, save_option_expiration_cache
from src.adapters.futu.symbol_fetching import _PrefetchRVFacts
from src.adapters.futu.option_chain_fetching import OptionChainFetchRequest, fetch_option_chains
from src.application.short_vol_metrics import _provider_calendar_rows, fetch_realized_volatility_snapshot
from src.adapters.futu import gateway as futu_gateway
from src.adapters.futu.gateway import FutuGateway
from tests import test_required_data_prefetch_inprocess as prefetch_fixtures
from tests import test_required_data_snapshot as snapshot_fixtures
from tests import test_short_vol_metrics as rv_fixtures
from tests.test_required_data_snapshot import _publish_quote, _seal, _summary, _workspace


def test_watchlist_import_does_not_load_position_queries_or_wheel_capacity(tmp_path):
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from src.application import pipeline_watchlist
for name in ("src.application.ledger.api", "src.application.wheel.capacity",
             "src.application.prepared_option_positions_context"):
    assert name not in sys.modules, name
from src.application import pipeline_runtime, pipeline_context, prepared_option_positions_context
from src.adapters.futu import symbol_fetching as opend_symbol_fetching
assert "domain.domain.performance.strategy_evaluation" not in sys.modules
prepared_option_positions_context.validate_option_positions_context_account(
    {"filters": {"account": "lx", "broker": "futu"}, "open_positions_min": []},
    account="lx", broker="futu",
)
for name in ("src.application.ledger.api", "src.application.positions.context_builder",
             "src.application.wheel.read_model", "src.application.positions.maintenance_receipt"):
    assert name not in sys.modules, name
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1])],
        cwd=tmp_path, check=True, timeout=45,
    )


def test_prefetch_rv_calendars_share_route_and_market_but_history_is_symbol_local():
    class Gateway:
        def __init__(self):
            self.calls = []

        def get_trading_days(self, **kwargs):
            self.calls.append(kwargs)
            return [{"time": kwargs["start"]}, {"time": kwargs["end"]}]

    tick = _PrefetchRVFacts()
    identity = ("/runtime", "opend", 11111, "US", "US.AAPL", "2026-08-06")
    aapl = tick.for_underlier(identity)
    nvda = tick.for_underlier((*identity[:4], "US.NVDA", identity[-1]))
    alternate = tick.for_underlier(("/runtime", "other", *identity[2:]))
    gateway = Gateway()
    start = date(2026, 8, 6)
    end = date(2026, 8, 10)

    def load(facts):
        return _provider_calendar_rows(
            gateway, market="US", trading_year=2026, start=start, end=end, facts_cache=facts,
            cache_key="calendar", deadline=None, cancelled=None,
        )

    assert aapl is tick.for_underlier(identity)
    aapl["history"] = object()
    assert "history" not in nvda
    assert load(aapl) == load(nvda)
    assert len(gateway.calls) == 1
    assert load(alternate) == load(aapl)
    assert len(gateway.calls) == 2


@pytest.mark.parametrize("unusable_rows", [[], [{"time": "2026-08-06", "trade_date_type": "NON_TRADING"}]])
def test_unusable_shared_calendar_does_not_poison_next_underlier(tmp_path, unusable_rows):
    trading_day = date(2026, 8, 6)
    past, future = rv_fixtures._sessions_around(trading_day, before=150, after=60)
    expiry = future[19].isoformat()

    class Gateway(rv_fixtures._Gateway):
        def get_trading_days(self, **kwargs):
            if not self.calendar_calls:
                self.calendar_calls.append(kwargs)
                return unusable_rows
            return super().get_trading_days(**kwargs)

    gateway = Gateway(calendar=[*past, *future], prices=rv_fixtures._prices(past))
    tick = _PrefetchRVFacts()

    def get_rv(underlier):
        identity = (str(tmp_path), "opend", 11111, "US", underlier, trading_day.isoformat())
        return fetch_realized_volatility_snapshot(
            gateway, underlier_code=underlier, trading_day=trading_day, market="US",
            expirations=[expiry], base_dir=tmp_path, facts_cache=tick.for_underlier(identity),
        )

    assert get_rv("US.AAPL").reason == "trading_calendar_empty"
    assert get_rv("US.NVDA").status == "ok"
    assert get_rv("US.MSFT").status == "ok"
    assert len(gateway.calendar_calls) == 2


@pytest.mark.parametrize("truncated", [False, True])
def test_native_option_chain_batches_verified_windows_or_falls_back(tmp_path, monkeypatch, truncated):
    dates = ["2026-08-07", "2026-08-14", "2026-09-11"]
    calls = []

    def get_chain(self, *, start, end, **_kwargs):
        calls.append((start, end))
        selected = [start] if truncated else [expiry for expiry in dates if start <= expiry <= end]
        return pd.DataFrame([
            {"code": f"put-{expiry}", "strike_time": expiry, "option_type": "PUT", "strike_price": 100}
            for expiry in selected
        ])

    monkeypatch.setattr(FutuGateway, "get_option_chain", get_chain)
    gateway = object.__new__(FutuGateway)
    request = OptionChainFetchRequest(
        symbol="NVDA", underlier_code="US.NVDA", expirations=dates, base_dir=tmp_path,
        asof_date="2026-08-06", max_calls=60,
    )
    retry = lambda _name, fn, **_kwargs: fn()  # noqa: E731
    result = fetch_option_chains(gateway=gateway, request=request, retry_call=retry)
    assert result.fetched_expirations == dates
    assert [row["strike_time"] for row in result.rows] == dates
    expected = [(dates[0], dates[1])]
    if truncated:
        expected.extend((expiry, expiry) for expiry in dates[:2])
    expected.append((dates[2], dates[2]))
    assert calls == expected
    assert result.opend_call_count == len(expected)
    cached = fetch_option_chains(gateway=gateway, request=request, retry_call=retry)
    assert cached.from_cache_expirations == dates
    assert cached.rows == result.rows
    assert calls == expected


def test_range_records_match_frames_with_interleaved_and_unrequested_expirations(tmp_path, monkeypatch):
    dates = ["2026-08-07", "2026-08-21"]
    frame = pd.DataFrame([
        {"code": f"put-{i}", "strike_time": expiry, "option_type": "PUT", "strike_price": 100 + i}
        for i, expiry in enumerate([dates[1], dates[0], "2026-08-14", dates[1], dates[0]])
    ], index=[2, 2, 1, 0, 0])
    monkeypatch.setattr(FutuGateway, "get_option_chain", lambda self, **kwargs: frame)
    result = fetch_option_chains(
        gateway=object.__new__(FutuGateway),
        request=OptionChainFetchRequest(
            symbol="NVDA", underlier_code="US.NVDA", expirations=dates,
            base_dir=tmp_path, asof_date="2026-08-06",
        ),
        retry_call=lambda name, fn, **kwargs: fn(),
    )
    assert result.opend_call_count == 1
    assert result.rows == result.frame.to_dict("records") == frame.iloc[[1, 4, 0, 3]].to_dict("records")


@pytest.fixture
def current_quote_time(monkeypatch):
    monkeypatch.setattr(snapshot_fixtures, "_OBSERVED_AT", datetime.now(timezone.utc).isoformat())


@pytest.mark.usefixtures("current_quote_time")
def test_seal_reads_one_canonical_blob_and_uses_only_run_symbol_receipts(tmp_path, monkeypatch):
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    reads = []
    load = outputs.load_required_data_scan_blob
    glob = Path.glob

    def counted_load(**kwargs):
        reads.append(kwargs["blob_ref"]["blob_sha256"])
        return load(**kwargs)

    def checked_glob(path, pattern, *args, **kwargs):
        assert pattern != "*/*/*/receipt.json"
        return glob(path, pattern, *args, **kwargs)

    monkeypatch.setattr(outputs, "load_required_data_scan_blob", counted_load)
    monkeypatch.setattr(snapshots, "load_required_data_scan_blob", counted_load)
    monkeypatch.setattr(Path, "glob", checked_glob)
    manifest = _seal(root, manifest_path, _summary("3690.HK"))
    assert manifest["status"] == "complete"
    assert reads == [manifest["symbols"]["3690.HK"]["scan_blob_ref"]["blob_sha256"]]


@pytest.mark.usefixtures("current_quote_time")
def test_seal_blob_fast_path_rejects_rewritten_gzip(tmp_path):
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    manifest = _seal(root, manifest_path, _summary("3690.HK"))
    ref = manifest["symbols"]["3690.HK"]["scan_blob_ref"]
    path = tmp_path / ref["blob_relpath"]
    args = {"runtime_root": tmp_path, "blob_ref": ref, "load": outputs.load_required_data_scan_blob}
    with outputs._seal_blob_read_scope():
        first = outputs._load_seal_scan_blob(**args)
        cached = outputs._load_seal_scan_blob(**args)
        assert set(cached) == {"raw_json_bytes", "required_data_csv_bytes"}
        assert all(cached[key] == first[key] for key in cached)
        original = path.read_bytes()
        path.write_bytes(original[:-8] + bytes([original[-8] ^ 1]) + original[-7:])
        with pytest.raises(outputs.RequiredDataBlobError, match="unreadable"):
            outputs._load_seal_scan_blob(**args)


def test_prefetch_reuses_worker_and_quote_gateways_across_waves(tmp_path, monkeypatch):
    symbols = ["AAPL", "MSFT", "NVDA"]
    dates = prefetch_fixtures._upcoming_expirations(offsets_days=(8, 15, 22, 29))
    asof = opend_utils.get_trading_date("US").isoformat()
    save_option_expiration_cache(
        option_expiration_cache_path(tmp_path, "US.NVDA", asof),
        asof_date=asof, underlier_code="US.NVDA", expirations=dates,
    )
    watchlist = [
        {"symbol": symbol, "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 120, "max_strike": 200}}
        for symbol in symbols
    ]
    built = []
    fetches = []

    class Gateway(prefetch_fixtures._Gateway):
        def __init__(self, *, is_option_chain_cache_enabled, **kwargs):
            super().__init__(**kwargs)
            self.chain_cache = is_option_chain_cache_enabled
            self.expirations = []
            self.thread = current_thread()
            built.append(self)

        def get_option_expiration_dates(self, code):
            self.expirations.append(code)
            return pd.DataFrame({"strike_time": dates})

    def fake_fetch(symbol, **kwargs):
        fetches.append((symbol, current_thread(), kwargs["gateway"]))
        return prefetch_fixtures._strict_success_rows_for_fetch(symbol, kwargs)

    monkeypatch.setattr(futu_gateway, "build_ready_futu_quote_gateway", Gateway)
    monkeypatch.setattr(
        chain_fetching, "build_ready_futu_quote_gateway",
        lambda **_kwargs: pytest.fail("prefetch should open expiration gateways through its pool"),
    )
    monkeypatch.setattr("src.adapters.futu.market_snapshot_fetching.get_underlier_observation", lambda *_args, **_kwargs: 100.0)
    monkeypatch.setattr(prefetch, "resolve_watchlist_config", lambda _cfg: watchlist)
    monkeypatch.setattr(prefetch, "_prefill_spot_observation_cache", lambda **_kwargs: ({}, set()))
    monkeypatch.setattr("src.adapters.futu.earnings_calendar.prefetch_market_earnings_calendars", lambda **_kwargs: {})
    monkeypatch.setattr(prefetch, "fetch_symbol", fake_fetch)
    prefetch_fixtures._patch_success_finalizer(monkeypatch)
    prefetch_fixtures._silence_source_snapshot_events(monkeypatch)

    result = prefetch_fixtures._prefetch(tmp_path, cfg={
        "runtime": {
            "prefetch": {"execution_mode": "inprocess", "max_workers": 1},
            "opend_rate_limits": {"option_chain": {"max_calls": 10, "window_sec": 30, "max_wait_sec": 90}},
        },
    })

    assert [wave["symbols"] for wave in result["prefetch_budget_plan"]["waves"]] == [symbols[:2], symbols[2:]]
    assert result["effective_prefetch_workers"] == 1
    assert result["fetched_ok"] == 3
    planning_gateway, fetch_gateway = built
    assert planning_gateway.expirations == ["US.AAPL", "US.MSFT"]
    assert not planning_gateway.chain_cache
    assert planning_gateway.thread is current_thread()
    assert fetch_gateway.chain_cache
    assert fetch_gateway.thread is not current_thread()
    assert fetches == [(symbol, fetch_gateway.thread, fetch_gateway) for symbol in symbols]
    assert planning_gateway.close_calls == fetch_gateway.close_calls == 1


def test_concurrent_prefetch_cleanup_leaves_peer_gateway_open(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    watchlist = [{"symbol": "NVDA", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 200}}]
    released = Event()
    peer_fetching = Event()
    gateways = {}

    def make_gateway(*, is_option_chain_cache_enabled, **kwargs):
        assert is_option_chain_cache_enabled
        return prefetch_fixtures._Gateway(**kwargs)

    def fetch(symbol, **kwargs):
        base = kwargs["base_dir"]
        gateway = kwargs["gateway"]
        gateways[base] = gateway
        if base == second:
            peer_fetching.set()
            assert released.wait(timeout=5)
            assert gateway.close_calls == 0
        return prefetch_fixtures._strict_success_rows_for_fetch(symbol, kwargs)

    monkeypatch.setattr(futu_gateway, "build_ready_futu_quote_gateway", make_gateway)
    monkeypatch.setattr("src.adapters.futu.symbol_chain_fetching.list_option_expirations", lambda *_args, **_kwargs: prefetch_fixtures._upcoming_expirations())
    monkeypatch.setattr("src.adapters.futu.market_snapshot_fetching.get_underlier_observation", lambda *_args, **_kwargs: 100.0)
    monkeypatch.setattr(prefetch, "resolve_watchlist_config", lambda _cfg: watchlist)
    monkeypatch.setattr(prefetch, "_prefill_spot_observation_cache", lambda **_kwargs: ({}, set()))
    monkeypatch.setattr("src.adapters.futu.earnings_calendar.prefetch_market_earnings_calendars", lambda **_kwargs: {})
    monkeypatch.setattr(prefetch, "fetch_symbol", fetch)
    prefetch_fixtures._patch_success_finalizer(monkeypatch)
    prefetch_fixtures._silence_source_snapshot_events(monkeypatch)

    with ThreadPoolExecutor(max_workers=2) as executor:
        peer = executor.submit(prefetch_fixtures._prefetch, second)
        try:
            assert peer_fetching.wait(timeout=5)
            completed = executor.submit(prefetch_fixtures._prefetch, first).result(timeout=5)
            assert completed["fetched_ok"] == 1
            assert gateways[first].close_calls == 1
            assert gateways[second].close_calls == 0
        finally:
            released.set()
        assert peer.result(timeout=5)["fetched_ok"] == 1
    assert gateways[second].close_calls == 1


@pytest.mark.usefixtures("current_quote_time")
def test_seal_and_tick_share_one_packed_projection(tmp_path):
    from src.application import required_data_blobs as blobs

    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    ref = _seal(root, manifest_path, _summary("3690.HK"))["symbols"]["3690.HK"]["scan_blob_ref"]
    args = dict(runtime_root=tmp_path, blob_ref=ref, load=outputs.load_required_data_scan_blob)
    with blobs.scan_blob_read_scope():
        with outputs._seal_blob_read_scope():
            loaded = outputs._load_seal_scan_blob(**args)
            entry = blobs._cached_projection(ref["blob_sha256"])
            assert entry is not None
            assert list(outputs._SEAL_BLOB_READS.get().entries.values())[0] is entry
            assert len(entry.compressed_raw) < len(loaded["raw_json_bytes"])
            assert len(entry.compressed_csv) < len(loaded["required_data_csv_bytes"])
            assert entry.unpack() == (loaded["required_data_csv_bytes"], loaded["raw_json_bytes"])
        assert blobs._cached_projection(ref["blob_sha256"]) is entry
    assert blobs._cached_projection(ref["blob_sha256"]) is None


def test_packed_projection_eviction_counts_full_decoded_size(monkeypatch):
    from src.application import required_data_blobs as blobs

    monkeypatch.setattr(blobs, "_MAX_VERIFIED_PROJECTION_BYTES", 2000)
    cache = blobs._VerifiedProjectionCache()
    cache.store("a", b"csv", b"a" * 900)
    cache.store("b", b"csv", b"b" * 900)
    assert cache.get("a") is not None
    cache.store("c", b"csv", b"c" * 900)
    cache.store("oversized", b"csv", b"d" * 2000)
    assert cache.get("oversized") is None
    assert cache.get("b") is None
    assert cache.get_entry("a").unpack() == (b"csv", b"a" * 900)
    assert cache.get_entry("c").unpack() == (b"csv", b"c" * 900)
    assert cache.get("a") == (b"csv", b"a" * 900)
    assert cache.get("c") == (b"csv", b"c" * 900)
