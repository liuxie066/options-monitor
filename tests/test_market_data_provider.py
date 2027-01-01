"""Offline capability selection through the real business entry points."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from src.application import option_candidates as candidates
from src.adapters.futu import symbol_fetching as opend
from src.application import provider_admission as admission
from src.application import required_data_fetching as fetching
from src.application.multi_tick import required_data_prefetch as scheduled
from src.application.opening_quote_evidence import OpeningUnderlierObservation
from src.application.tool_execution import execute_tool
from src.ports.market_quote import MarketQuoteRoute, TradingCalendarReceipt
from src.ports.option_chain import (
    OptionChainResult,
    OptionExpirationDiscovery,
    SymbolOptionChainRequest,
)
from test_option_candidates_contract import NOW, _bundle, _row


@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("market provider test attempted live I/O")

    monkeypatch.setattr("src.adapters.futu.gateway.build_ready_futu_quote_gateway", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("urllib.request.urlopen", forbidden)


class RecordingProvider:
    name = "fixture"

    def __init__(self, payload):
        self.payload = payload
        self.calls = []
        self.closed = []
        self.gateway = SimpleNamespace(close=lambda: self.closed.append(True))

    def resolve_quote_route(self, config, **kwargs):
        self.calls.append(("route", kwargs))
        return SimpleNamespace(ok=True, host="offline.invalid", port=12345)

    def open_quote_gateway(self, **kwargs):
        self.calls.append(("open", kwargs))
        return self.gateway

    def get_pooled_quote_gateway(self, pool, **kwargs):
        self.calls.append(("pooled", kwargs))
        return pool.get_gateway(**kwargs)

    def fetch_symbol_request(self, request, **kwargs):
        self.calls.append(("fetch", request))
        return self.payload

    def fetch_earnings_calendar(self, **kwargs):
        self.calls.append(("earnings", kwargs))

    def prefetch_earnings_calendars(self, **kwargs):
        self.calls.append(("scheduled_earnings", kwargs))
        return {"markets": {}}

    def get_underlier_observations(self, gateway, codes, **kwargs):
        self.calls.append(("underliers", kwargs))
        return {code: OpeningUnderlierObservation.from_mapping(self.payload["meta"]["underlier_observation"])
                for code in codes}

    def get_underlier_observation(self, symbol, **kwargs):
        self.calls.append(("underlier", kwargs))
        return OpeningUnderlierObservation.from_mapping(self.payload["meta"]["underlier_observation"])

    def discover_option_expirations(self, symbol, **kwargs):
        self.calls.append(("expirations", kwargs))
        # Reuse the canonical evidence builder with an isolated enumeration.
        kwargs["list_expirations_fn"] = lambda *a, **kw: self.payload["expirations"]
        return admission.require_option_chain_port(provider="opend").discover_expirations(symbol, **kwargs)


class _FixtureSession:
    def __init__(self, provider_name, raw_gateway):
        self.provider_name = provider_name
        self.raw_session = raw_gateway

    def close(self):
        close_fn = getattr(self.raw_session, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __getattr__(self, item):
        return getattr(self.raw_session, item)


class _FixtureQuotePort:
    def __init__(self, provider):
        self._provider = provider
        self.provider_name = provider.name

    def source_name(self, *, legacy_alias=None):
        if self.provider_name == "opend":
            return legacy_alias if legacy_alias else "opend"
        return self.provider_name

    def resolve_route(self, config, *, market=None, symbol=None, config_key=None):
        kwargs = {}
        if market is not None:
            kwargs["market"] = market
        if symbol is not None:
            kwargs["symbol"] = symbol
        if config_key is not None:
            kwargs["config_key"] = config_key
        raw = self._provider.resolve_quote_route(config, **kwargs)
        if isinstance(raw, MarketQuoteRoute):
            return raw
        status = str(getattr(raw, "status", "ok" if getattr(raw, "ok", False) else "missing") or "missing")
        opaque = {}
        if getattr(raw, "host", None) is not None:
            opaque["host"] = raw.host
        if getattr(raw, "port", None) is not None:
            opaque["port"] = raw.port
        return MarketQuoteRoute(
            provider=self.provider_name,
            source=self.provider_name,
            status=status,
            route_key=f"{opaque.get('host')}:{opaque.get('port')}" if opaque.get("host") and opaque.get("port") else None,
            opaque_binding=opaque,
        )

    def open_session(self, route=None, *, pool=None, **options):
        open_kwargs = dict(options)
        if route is not None and isinstance(getattr(route, "opaque_binding", None), dict):
            if "host" in route.opaque_binding:
                open_kwargs.setdefault("host", route.opaque_binding["host"])
            if "port" in route.opaque_binding:
                open_kwargs.setdefault("port", route.opaque_binding["port"])
        if pool is not None:
            raw_pool = getattr(pool, "raw_pool", pool)
            raw_gw = self._provider.get_pooled_quote_gateway(raw_pool, **open_kwargs)
        else:
            raw_gw = self._provider.open_quote_gateway(**open_kwargs)
        return _FixtureSession(self.provider_name, raw_gw)

    def get_underlier_observations(self, session, codes, **options):
        raw_gw = getattr(session, "raw_session", session)
        return self._provider.get_underlier_observations(raw_gw, codes, **options)

    def get_underlier_observation(self, symbol, **options):
        return self._provider.get_underlier_observation(symbol, **options)

    def get_stock_valuation_quote(self, session, *, symbol, underlier, observation, now_ms, **options):
        raw_gw = getattr(session, "raw_session", session)
        return self._provider.get_stock_valuation_quote(
            raw_gw, symbol=symbol, underlier=underlier, observation=observation, now_ms=now_ms, **options
        )

    def get_stock_spot(self, session, code, **options):
        raw_gw = getattr(session, "raw_session", session)
        return self._provider.get_stock_spot(raw_gw, code, **options)

    def get_trading_days(self, session, *, market, start, end, **options):
        raw_gw = getattr(session, "raw_session", session)
        raw = self._provider.get_trading_days_with_receipt(
            raw_gw, market=market, start=start, end=end, **options
        )
        if isinstance(raw, TradingCalendarReceipt):
            return raw
        return TradingCalendarReceipt(
            source=self.provider_name,
            market=str(market),
            start=str(start),
            end=str(end),
            retcode=int(raw.get("retcode", 0)),
            coverage_complete=bool(raw.get("coverage_complete", False)),
            pagination_complete=bool(raw.get("pagination_complete", True)),
            page_count=int(raw.get("page_count", 1)),
            rows=tuple(raw.get("rows") or ()),
        )

    def get_market_state(self, session, codes, *, deadline=None, cancelled=None):
        raw_gw = getattr(session, "raw_session", session)
        kwargs = {}
        if deadline is not None:
            kwargs["deadline"] = deadline
        if cancelled is not None:
            kwargs["cancelled"] = cancelled
        return self._provider.get_market_state(raw_gw, codes, **kwargs)

    def get_quote_rights(self, session, *, market, deadline=None, cancelled=None):
        raw_gw = getattr(session, "raw_session", session)
        if hasattr(self._provider, "get_quote_rights"):
            kwargs = {}
            if deadline is not None:
                kwargs["deadline"] = deadline
            if cancelled is not None:
                kwargs["cancelled"] = cancelled
            return self._provider.get_quote_rights(raw_gw, market=market, **kwargs)
        return {}

    def fetch_option_snapshots(self, session, codes, **options):
        raw_gw = getattr(session, "raw_session", session)
        if hasattr(self._provider, "fetch_option_snapshots"):
            return self._provider.fetch_option_snapshots(raw_gw, codes, **options)
        return []

    def fetch_earnings_calendar(self, **options):
        return self._provider.fetch_earnings_calendar(**options)

    def prefetch_earnings_calendars(self, **options):
        return self._provider.prefetch_earnings_calendars(**options)


class _FixtureOptionChainPort:
    def __init__(self, provider):
        self._provider = provider
        self.provider_name = provider.name

    def discover_expirations(self, symbol, **options):
        raw = self._provider.discover_option_expirations(symbol, **options)
        if isinstance(raw, OptionExpirationDiscovery):
            return raw
        return OptionExpirationDiscovery(
            source=self.provider_name,
            symbol=str(getattr(raw, "symbol", symbol) or symbol),
            outcome=str(getattr(raw, "outcome", "success_rows") or "success_rows"),
            expirations=tuple(getattr(raw, "expirations", ()) or ()),
            reason_code=getattr(raw, "reason_code", None),
            observed_at_utc=getattr(raw, "observed_at_utc", None),
            completed_at_utc=str(getattr(raw, "completed_at_utc", "") or ""),
            request_identity=dict(getattr(raw, "request_identity", {}) or {}),
            error=getattr(raw, "error", None),
        )

    def fetch_option_chains(self, query=None, *, session=None, **options):
        if query is not None:
            from src.adapters.futu.market_opend import OpenDOptionChainAdapter

            return OpenDOptionChainAdapter(self._provider).fetch_option_chains(
                query, session=session, **options
            )
        raw = self._provider.fetch_option_chains(**options)
        if isinstance(raw, OptionChainResult):
            return raw
        return raw

    def fetch_symbol_chain(self, request: SymbolOptionChainRequest, **options):
        payload = dict(request.payload)
        payload.setdefault("symbol", request.symbol)
        if request.out_csv is not None:
            payload.setdefault("out_csv", request.out_csv)
        payload.setdefault("market_data_provider", request.market_data_provider)
        if "gateway" in payload:
            payload["gateway"] = getattr(payload["gateway"], "raw_session", payload["gateway"])
        if request.route is not None and isinstance(getattr(request.route, "opaque_binding", None), dict):
            if not payload.get("host"):
                payload["host"] = request.route.opaque_binding.get("host", "127.0.0.1")
            if not payload.get("port"):
                payload["port"] = request.route.opaque_binding.get("port", 11111)
        legacy_req = opend.FetchSymbolRequest(**payload)
        result = self._provider.fetch_symbol_request(legacy_req, **options)
        if (
            isinstance(result, dict)
            and isinstance(result.get("meta"), dict)
            and request.route is not None
            and request.route.route_key
            and not result["meta"].get("route_key")
        ):
            result["meta"]["route_key"] = request.route.route_key
        return result


def install(monkeypatch, provider):
    quote_port = _FixtureQuotePort(provider)
    chain_port = _FixtureOptionChainPort(provider)
    entry = admission._RegisteredMarketProviderEntry(
        provider.name,
        quote_factory=lambda: quote_port,
        chain_factory=lambda: chain_port,
        require_quote_fn=lambda: quote_port,
        require_chain_fn=lambda: chain_port,
    )
    monkeypatch.setitem(admission._REGISTERED_MARKET_PROVIDERS, provider.name, entry)
    return provider


@pytest.mark.parametrize("config", [{}, {"market_data": {}}, {"market_data": {"provider": "opend"}}])
def test_default_selection_has_no_io(config):
    assert admission.resolve_market_data_provider_name(config) == "opend"


@pytest.mark.parametrize("value", [None, "", "other", "OpenD", False, []])
def test_unknown_provider_fails_without_fallback(value):
    with pytest.raises(ValueError, match="market_data.provider"):
        admission.resolve_market_data_provider_name({"market_data": {"provider": value}})


def test_opend_delegates_exact_request_and_evidence(monkeypatch, tmp_path):
    payload = _bundle([_row()], source="opend", source_observed_at=NOW.isoformat(),
                      snapshot_complete=False, reason_code="partial_snapshot")
    seen = []
    monkeypatch.setattr(opend, "fetch_symbol_request", lambda request, **kwargs:
                        seen.append((request, kwargs)) or payload)
    req_kwargs = dict(
        symbol="NVDA",
        base_dir=tmp_path,
        deadline=123,
        cancelled=lambda: False,
        snapshot_max_calls=3,
        history_kline_max_calls=2,
        freshness_policy="fresh_only",
        no_retry=True,
    )
    neutral = SymbolOptionChainRequest(
        symbol="NVDA",
        market_data_provider="opend",
        payload=req_kwargs,
    )
    assert admission.require_option_chain_port(provider="opend").fetch_symbol_chain(
        neutral, snapshot_fallback_max_codes=7
    ) is payload
    assert len(seen) == 1
    forwarded, forwarded_kwargs = seen[0]
    assert forwarded.symbol == "NVDA"
    assert forwarded.base_dir == tmp_path
    assert forwarded.deadline == 123
    assert forwarded.snapshot_max_calls == 3
    assert forwarded.history_kline_max_calls == 2
    assert forwarded.freshness_policy == "fresh_only"
    assert forwarded.no_retry is True
    assert forwarded_kwargs == {"snapshot_fallback_max_codes": 7}


def test_opend_auxiliary_capabilities_preserve_exact_contract(monkeypatch):
    from src.adapters.futu import market_snapshot_fetching as snapshots

    seen = []
    errors = []
    receipt = {"retcode": 0, "coverage_complete": False, "rows": []}
    states = [{"code": "US.NVDA", "market_state": "CLOSED"}]
    gateway = SimpleNamespace(
        get_trading_days_with_receipt=lambda **kw: seen.append(("calendar", kw)) or receipt,
        get_market_state=lambda codes: seen.append(("state", codes)) or states,
    )
    monkeypatch.setattr(snapshots, "get_spot_opend",
        lambda *a, **kw: seen.append(("spot", a, kw)) or 123.5)
    quote_port = admission.require_market_quote_port(provider="opend")
    assert quote_port.get_stock_spot(gateway, "US.NVDA", snapshot_max_calls=2, errors=errors) == 123.5
    cal = quote_port.get_trading_days(gateway, market="US", start="2026-10-26", end="2026-10-27")
    assert cal.to_dict()["retcode"] == 0 and cal.coverage_complete is False
    assert quote_port.get_market_state(gateway, ["US.NVDA"]) is states
    assert seen == [
        ("spot", (gateway, "US.NVDA"), {"snapshot_max_calls": 2, "errors": errors}),
        ("calendar", {"market": "US", "start": "2026-10-26", "end": "2026-10-27"}),
        ("state", ["US.NVDA"]),
    ]


@pytest.mark.parametrize("outcome", ["found", "none", "stale"])
def test_configured_interactive_entry_uses_alternate_and_preserves_freshness(monkeypatch, tmp_path, outcome):
    rows = [] if outcome == "none" else [_row()]
    if outcome == "stale":
        rows[0]["snapshot_received_at_utc"] = (NOW - timedelta(hours=1)).isoformat()
    provider = install(monkeypatch, RecordingProvider(_bundle(rows, source="fixture")))
    config = {"market_data": {"provider": "fixture"}, "symbols": [{"symbol": "NVDA"}]}
    original = deepcopy(config)
    monkeypatch.setattr(candidates, "load_runtime_config", lambda **kwargs: (tmp_path / "config.us.json", config))
    monkeypatch.setattr(candidates, "ensure_runtime_config_freshness", lambda *a, **kw: None)
    monkeypatch.setattr(candidates, "_now", lambda: NOW)
    monkeypatch.setattr(candidates, "current_exchange_rate_snapshot", lambda **kw: {})
    monkeypatch.setattr(candidates, "rates_for_purpose", lambda *a, **kw: {"USDCNY": 7.2})
    with candidates.option_candidates_context(runtime_root=tmp_path):
        response = execute_tool("option_candidates", {"queries": [{"symbol": "NVDA", "strategy": "short_put"}]})
    assert response["ok"], response
    result = response["data"]["results"][0]
    assert result["outcome"] == ("unable" if outcome == "stale" else outcome)
    assert [name for name, _ in provider.calls][:3] == ["route", "open", "fetch"]
    request = next(value for name, value in provider.calls if name == "fetch")
    assert request.market_data_provider == "fixture"
    assert request.gateway is provider.gateway and request.base_dir == tmp_path
    assert request.deadline is not None and callable(request.cancelled)
    assert request.query_filters and request.include_realized_volatility
    assert response["data"]["limits"]["budget_seconds"] == 60
    assert provider.closed == [True]
    assert config == original
    if outcome == "found":
        assert result["candidates"][0]["evidence"]["iv_source"] == "fixture"
        assert result["candidates"][0]["evidence"]["snapshot_received_at"] == NOW.isoformat()
        assert any(name == "earnings" for name, _ in provider.calls)


def test_required_data_fetch_dispatch_keeps_limits_and_observation(monkeypatch, tmp_path):
    payload = _bundle([_row()], source="fixture")
    provider = install(monkeypatch, RecordingProvider(payload))
    request = fetching.RequiredDataFetchRequest("NVDA", 0, market_data_provider="fixture",
        explicit_expirations=[_row()["expiration"]], trading_date=NOW.date().isoformat(),
        underlier_observation=payload["meta"]["underlier_observation"], fetch_spot_if_missing=False,
        freshness_policy="fresh_only", snapshot_max_calls=4, history_kline_max_calls=2)
    assert fetching.execute_required_data_opend(base=tmp_path, request=request) is payload
    forwarded = provider.calls[0][1]
    assert forwarded.underlier_observation == request.underlier_observation
    assert forwarded.freshness_policy == "fresh_only"
    assert forwarded.snapshot_max_calls == 4 and forwarded.history_kline_max_calls == 2
    assert forwarded.trading_date == request.trading_date and not forwarded.fetch_spot_if_missing


def test_scheduled_entry_selects_alternate_before_planning_and_persists_evidence(monkeypatch, tmp_path):
    from src.application import opend_utils
    from test_required_data_prefetch_inprocess import _strict_success_rows_for_fetch

    class ScheduledProvider(RecordingProvider):
        def fetch_symbol_request(self, request, **kwargs):
            self.calls.append(("fetch", request))
            return _strict_success_rows_for_fetch(request.symbol, vars(request), meta={"source": self.name})

    payload = _bundle([_row()])
    payload["expirations"] = [_row()["expiration"]]
    provider = install(monkeypatch, ScheduledProvider(payload))
    config = {"market_data": {"provider": "fixture"}, "runtime": {"prefetch_max_workers": 1},
              "symbols": [{"symbol": "NVDA", "fetch": {"source": "futu", "host": "offline.invalid", "port": 12345},
                           "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}}]}
    monkeypatch.setattr(opend_utils, "get_trading_date", lambda market: NOW.date())
    monkeypatch.setattr(scheduled, "_gateway_pool", SimpleNamespace(
        get_gateway=lambda **kw: provider.gateway, mark_success=lambda: None,
        mark_failure=lambda *a, **kw: None, close_current_thread=provider.gateway.close,
        close_registered=lambda: None))
    result = scheduled.prefetch_required_data(vpy=tmp_path / "unused-python", base=tmp_path,
        cfg=config, shared_required=tmp_path / "required", scan_at_utc=NOW,
        producer_run_id="market-provider-test")
    assert result["fetched_ok"] == 1, result
    names = [name for name, _ in provider.calls]
    assert names.index("underliers") < names.index("expirations") < names.index("fetch")
    assert "scheduled_earnings" in names and "pooled" in names
    request = next(value for name, value in provider.calls if name == "fetch")
    assert request.market_data_provider == "fixture"
    assert request.explicit_expirations == payload["expirations"]
    assert request.underlier_observation == payload["meta"]["underlier_observation"]
    assert request.include_realized_volatility and request.history_kline_max_calls > 0
    assert list((tmp_path / "required" / "raw").glob("*.json"))
    assert list((tmp_path / "required" / "parsed").glob("*.csv"))
    assert result["global_required_data_plan"]["symbols"][0]["fetch_binding"]["source"] == "fixture"
    assert result["quote_receipts"]
    snapshot = json.loads((tmp_path / "output_shared/state/current/source_snapshot.market_data.current.json").read_text())
    assert snapshot["source_name"] == "market_data"
    assert snapshot["payload"]["source"] == "fixture"
    assert snapshot["status"] == "ok" and snapshot["fallback_used"] is False


def test_failed_selection_precedes_scheduled_market_io(tmp_path):
    with pytest.raises(ValueError, match="market_data.provider"):
        scheduled.prefetch_required_data(vpy=tmp_path / "unused", base=tmp_path,
            cfg={"market_data": {"provider": "missing"}}, shared_required=tmp_path / "required")


def test_alternate_failure_is_not_retried_as_opend(monkeypatch):
    provider = install(monkeypatch, RecordingProvider(None))
    def fail(request, **kwargs):
        raise TimeoutError("fixture deadline")
    monkeypatch.setattr(provider, "fetch_symbol_request", fail)
    neutral = SymbolOptionChainRequest(symbol="NVDA", market_data_provider="fixture", payload={"symbol": "NVDA"})
    with pytest.raises(TimeoutError, match="fixture deadline"):
        admission.require_option_chain_port(provider="fixture").fetch_symbol_chain(neutral)


def test_symbol_scan_selects_provider_for_planning_and_fetch_step(monkeypatch, tmp_path):
    from src.application import opend_utils, symbol_monitoring
    from test_symbol_monitoring_fetch_spec_merge import _deps, _inputs

    payload = _bundle([_row()])
    payload["expirations"] = [_row()["expiration"]]
    provider = install(monkeypatch, RecordingProvider(payload))
    monkeypatch.setattr(opend_utils, "get_trading_date", lambda market: NOW.date())
    captured = []
    inputs = _inputs(tmp_path, fetch_only=True,
        runtime_config={"market_data": {"provider": "fixture"}},
        symbol_cfg={"symbol": "NVDA", "sell_put": {"enabled": True, "max_strike": 100}})
    symbol_monitoring.run_symbol_monitoring(inputs=inputs,
        deps=_deps(ensure_required_data_fn=lambda **kwargs: captured.append(kwargs)))
    assert [name for name, _ in provider.calls] == ["route", "underlier", "expirations"]
    assert captured[0]["market_data_provider"] == "fixture"
    assert captured[0]["fetch_plan"].projected_expirations == payload["expirations"]


def test_required_data_step_passes_selected_provider_to_execution(monkeypatch, tmp_path):
    from src.application.required_data_steps import ensure_required_data

    provider = install(monkeypatch, RecordingProvider(None))
    seen = []
    def stopped(request, **kwargs):
        seen.append(request)
        raise TimeoutError("isolated provider failure")
    monkeypatch.setattr(provider, "fetch_symbol_request", stopped)
    with pytest.raises(TimeoutError, match="isolated provider failure"):
        ensure_required_data(py="unused", base=tmp_path, symbol="NVDA",
            required_data_dir=tmp_path / "required", limit_expirations=1,
            want_put=True, want_call=False, timeout_sec=1, is_scheduled=False,
            market_data_provider="fixture")
    assert len(seen) == 1 and seen[0].market_data_provider == "fixture"


def test_cancelled_interactive_request_never_opens_provider(monkeypatch, tmp_path):
    provider = install(monkeypatch, RecordingProvider(_bundle([_row()])))
    monkeypatch.setattr(candidates, "load_runtime_config", lambda **kw: pytest.fail("cancelled query loaded config"))
    with candidates.option_candidates_context(runtime_root=tmp_path, cancelled=lambda: True):
        response = execute_tool("option_candidates", {"queries": [{"symbol": "NVDA", "strategy": "short_put"}]})
    assert response["data"]["completion"] == "unavailable"
    assert provider.calls == []
