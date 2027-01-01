from __future__ import annotations

import inspect
import subprocess
import sys
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence

import pytest

from src.application import broker_identity, plugin_runtime, provider_admission
from src.application.provider_admission import override_market_provider_for_test
from src.infrastructure.fetch_control import FetchControlTimeout
from src.infrastructure.futu_gateway import FutuGatewayRateLimitError
from src.infrastructure.futu_trade_push import (
    OpenDTradePushListener,
    TradeIntakeAuthRequired,
    TradeIntakeStartCancelled,
)
from src.ports import (
    BrokerAccountIdentity,
    BrokerOptionPositionSnapshot,
    BrokerPortfolioPort,
    BrokerTradeHistoryPort,
    BrokerTradePushPort,
    DealAccountEnrichmentResult,
    HistoricalCloseSeries,
    MarketQuotePort,
    MarketQuoteRoute,
    MarketQuoteSession,
    OptionChainPort,
    OptionChainQuery,
    OptionChainResult,
    OptionExpirationDiscovery,
    OptionSnapshotBatch,
    PortAuthRequiredError,
    PortCancelledError,
    PortCapabilityUnavailableError,
    PortDataInvalidError,
    PortError,
    PortErrorCode,
    PortRateLimitError,
    PortRouteUnavailableError,
    StockSpotQuote,
    TradingCalendarReceipt,
)


ROOT = Path(__file__).resolve().parents[1]


def _protocol_methods(protocol_cls: type) -> dict[str, inspect.Signature]:
    result: dict[str, inspect.Signature] = {}
    for name, member in protocol_cls.__dict__.items():
        if name.startswith("_") or not callable(member):
            continue
        result[name] = inspect.signature(member)
    return result


def _assert_adapter_matches_protocol(adapter_cls: type, protocol_cls: type) -> None:
    proto_sigs = _protocol_methods(protocol_cls)
    assert proto_sigs, f"no methods found on {protocol_cls.__name__}"
    for name, proto_sig in proto_sigs.items():
        assert hasattr(adapter_cls, name), f"{adapter_cls.__name__} missing {name}"
        impl_sig = inspect.signature(getattr(adapter_cls, name))
        proto_params = [
            p for p in proto_sig.parameters.values()
            if p.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        ]
        impl_params = impl_sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in impl_params.values())
        for p in proto_params:
            if p.name == "self":
                continue
            assert p.name in impl_params or has_var_kw, (
                f"{adapter_cls.__name__}.{name} missing parameter {p.name!r}"
            )


def test_real_adapters_match_four_narrow_port_protocols_and_signatures() -> None:
    _assert_adapter_matches_protocol(provider_admission._OpenDMarketQuoteAdapter, MarketQuotePort)
    _assert_adapter_matches_protocol(provider_admission._OpenDMarketQuoteSession, MarketQuoteSession)
    _assert_adapter_matches_protocol(provider_admission._OpenDOptionChainAdapter, OptionChainPort)
    _assert_adapter_matches_protocol(provider_admission._FutuBrokerPortfolioAdapter, BrokerPortfolioPort)
    _assert_adapter_matches_protocol(provider_admission._LongbridgeBrokerPortfolioAdapter, BrokerPortfolioPort)
    _assert_adapter_matches_protocol(provider_admission._FutuBrokerTradeHistoryAdapter, BrokerTradeHistoryPort)
    _assert_adapter_matches_protocol(provider_admission._FutuBrokerTradePushAdapter, BrokerTradePushPort)


def test_market_dtos_require_nonempty_source_and_preserve_receipt_contracts() -> None:
    for factory in (
        lambda: MarketQuoteRoute(provider="opend", source="", status="ok"),
        lambda: MarketQuoteRoute(provider="", source="opend", status="ok"),
        lambda: StockSpotQuote(source="  ", code="US.AAPL", price=100.0),
        lambda: HistoricalCloseSeries(source="", code="US.AAPL", autype="NONE", rows=(), pagination_complete=True),
        lambda: TradingCalendarReceipt(
            source="", market="US", start="2026-01-01", end="2026-01-02",
            coverage_complete=True, pagination_complete=True, page_count=1, rows=(),
        ),
        lambda: OptionSnapshotBatch(
            source="", snap_map={}, requested_codes=frozenset(), returned_codes=frozenset(),
            missing_codes=frozenset(), unexpected_codes=frozenset(), complete=True,
        ),
        lambda: OptionExpirationDiscovery(
            source="", symbol="US.AAPL", outcome="success_empty", expirations=(),
            reason_code=None, observed_at_utc=None, completed_at_utc="2026-01-01T00:00:00Z",
        ),
        lambda: OptionChainResult(source="", rows=(), status="ok", source_outcome="ok"),
    ):
        with pytest.raises(ValueError):
            factory()

    cal = TradingCalendarReceipt(
        source="fixture",
        market="US",
        start="2026-12-01",
        end="2026-12-02",
        coverage_complete=True,
        pagination_complete=True,
        page_count=1,
        rows=({"time": "2026-12-01", "trade_date_type": "WHOLE"},),
    )
    d = cal.to_dict()
    assert d["source"] == "fixture"
    assert d["coverage_complete"] is True
    assert d["rows"] == [{"time": "2026-12-01", "trade_date_type": "WHOLE"}]

    snap = BrokerOptionPositionSnapshot(
        provider="futu-opend",
        broker_id="futu",
        account="lx",
        market="US",
        environment="REAL",
        account_fingerprint="sha256:" + "a" * 64,
        observed_at_utc="2026-12-31T00:00:00Z",
        snapshot_id="snap-1",
        complete=True,
        refresh_cache=True,
        rows=(),
        trading_days=(date(2026, 12, 31),),
    )
    pub = snap.public_source_snapshot()
    assert pub["provider"] == "futu-opend"
    assert pub["snapshot_id"] == "snap-1"
    assert pub["complete"] is True


def test_offline_broker_identity_and_longbridge_credential_binding_never_load_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_require_plugin(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("offline broker_identity must never call require_plugin")

    monkeypatch.setattr(plugin_runtime, "require_plugin", _forbid_require_plugin)

    env = {
        "LB_APP_KEY": "k1",
        "LB_APP_SECRET": "s1",
        "LB_ACCESS_TOKEN": "t1",
    }
    lb_settings = {
        "account_id": "LB999",
        "region": "ap",
        "trd_env": "REAL",
        "credentials_env_prefix": "LB",
    }
    expected_sha = broker_identity.compute_longbridge_credential_binding_sha256(lb_settings, environ=env)
    lb_settings["credential_binding_sha256"] = expected_sha

    verified = broker_identity.verify_broker_credential_binding(
        lb_settings, logical_account="lb", environ=env,
    )
    assert verified.verified is True
    assert verified.status == "verified"
    assert verified.actual_sha256 == expected_sha
    assert verified.broker_echoed is False

    mismatch = broker_identity.verify_broker_credential_binding(
        {**lb_settings, "credential_binding_sha256": "0" * 64}, logical_account="lb", environ=env,
    )
    assert mismatch.status == "mismatch"
    assert mismatch.error_code == "longbridge_credential_binding_mismatch"

    invalid = broker_identity.verify_broker_credential_binding(
        {**lb_settings, "credential_binding_sha256": "not-hex"}, logical_account="lb", environ=env,
    )
    assert invalid.status == "invalid"

    missing_env = broker_identity.verify_broker_credential_binding(
        lb_settings, logical_account="lb", environ={},
    )
    assert missing_env.status == "unavailable"

    lb_cfg = {
        "_resolved": {"market": "us"},
        "accounts": ["lb"],
        "portfolio": {"source": "auto", "base_currency": "CNY"},
        "account_settings": {"lb": {"type": "longbridge", "longbridge": lb_settings}},
    }
    identity = broker_identity.resolve_broker_account_identity(lb_cfg, account="lb", environ=env)
    assert isinstance(identity, BrokerAccountIdentity)
    assert identity.ok is True
    assert identity.broker_id == "longbridge"
    assert identity.physical_account_ids == ("LB999",)

    auth = broker_identity.expected_broker_capacity_authority(lb_cfg, account="lb", environ=env)
    assert auth["broker_id"] == "longbridge"
    assert auth["broker_account_id"] == "LB999"
    assert auth["credential_binding_sha256"] == expected_sha
    assert "futu_account_id" not in auth

    futu_cfg = {
        "_resolved": {"market": "us"},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "127.0.0.1", "port": 11111}},
        },
    }
    futu_auth = broker_identity.expected_broker_capacity_authority(futu_cfg, account="lx")
    assert futu_auth["futu_account_id"] == "1001"
    assert futu_auth["trd_env"] == "REAL"


def test_longbridge_adapter_explicitly_rejects_unsupported_capabilities() -> None:
    cfg = {
        "accounts": ["lb"],
        "portfolio": {"source": "auto"},
        "account_settings": {
            "lb": {
                "type": "longbridge",
                "longbridge": {"account_id": "LB999", "region": "ap", "trd_env": "REAL", "credentials_env_prefix": "LB"},
            }
        },
    }
    port = provider_admission.require_broker_portfolio_port(cfg, account="lb")
    assert port.broker_id == "longbridge"

    for fn in (
        lambda: port.fetch_option_positions_snapshot(cfg=cfg, account="lb", market="US"),
        lambda: port.fetch_daily_cash_flows(physical_account_id="LB999", environment="REAL", clearing_date="2026-12-31"),
        lambda: port.fetch_fresh_cash_balance(cfg=cfg, account="lb", physical_account_id="LB999", environment="REAL"),
        lambda: port.fetch_fresh_positions_receipt(physical_account_id="LB999", environment="REAL"),
        lambda: provider_admission.open_broker_trade_history_port(cfg, account="lb"),
        lambda: provider_admission.open_broker_trade_push_port(cfg, account="lb", on_deal=lambda _d: None),
    ):
        with pytest.raises(PortCapabilityUnavailableError) as exc_info:
            fn()
        assert exc_info.value.code == PortErrorCode.CAPABILITY_UNSUPPORTED
        assert exc_info.value.provider == "longbridge"


def test_futu_portfolio_adapter_cash_flows_scope_validation_and_cancellation() -> None:
    class OfflineGateway:
        def __init__(self, rows: Any) -> None:
            self.rows = rows
            self.balance_calls = 0

        def get_cash_flows(self, **_kwargs: Any) -> Any:
            return self.rows

        def get_account_balance(self, **_kwargs: Any) -> Any:
            self.balance_calls += 1
            return []

    cfg = {
        "portfolio": {"source": "futu"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "127.0.0.1", "port": 11111}}},
    }

    gw_empty = OfflineGateway([])
    port_empty = provider_admission.require_broker_portfolio_port(cfg, account="lx", gateway=gw_empty)
    assert port_empty.fetch_daily_cash_flows(
        physical_account_id="1001", environment="REAL", clearing_date="2026-12-22",
    ) == []
    assert gw_empty.balance_calls == 0

    gw_valid = OfflineGateway([{"acc_id": "1001", "trd_env": "REAL", "clearing_date": "2026-12-22", "cashflow_id": "cf1"}])
    port_valid = provider_admission.require_broker_portfolio_port(cfg, account="lx", gateway=gw_valid)
    rows = port_valid.fetch_daily_cash_flows(
        physical_account_id="1001", environment="REAL", clearing_date="2026-12-22",
    )
    assert len(rows) == 1 and rows[0]["cashflow_id"] == "cf1"
    assert gw_valid.balance_calls == 0

    # Account mismatch -> PortDataInvalidError
    gw_bad = OfflineGateway([{"acc_id": "9999", "trd_env": "REAL", "clearing_date": "2026-12-22"}])
    port_bad = provider_admission.require_broker_portfolio_port(cfg, account="lx", gateway=gw_bad)
    with pytest.raises(PortDataInvalidError) as exc_info:
        port_bad.fetch_daily_cash_flows(
            physical_account_id="1001", environment="REAL", clearing_date="2026-12-22",
        )
    assert exc_info.value.code == PortErrorCode.DATA_INVALID

    # Cancellation propagates FetchControlTimeout untouched
    with pytest.raises(FetchControlTimeout):
        port_valid.fetch_daily_cash_flows(
            physical_account_id="1001", environment="REAL", clearing_date="2026-12-22",
            cancelled=lambda: True,
        )


def test_futu_trade_history_and_push_adapters_map_errors_with_offline_transport() -> None:
    class RateLimitedClient:
        def fetch_order_fees(self, **_kwargs: Any) -> Any:
            raise FutuGatewayRateLimitError("rate limited")

        def close(self) -> None:
            return None

    hist_port = provider_admission.open_broker_trade_history_port(
        broker_id="futu",
        route_binding={"host": "127.0.0.1", "port": 11111},
        history_client=RateLimitedClient(),
    )
    with pytest.raises(PortRateLimitError) as rl_exc:
        hist_port.fetch_order_fees(physical_account_id="1001", order_ids=["o1"])
    assert rl_exc.value.code == PortErrorCode.RATE_LIMITED

    # Real OpenDTradePushListener with offline transport stub
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _d: None)
    cancel = threading.Event()
    cancel.set()
    push_port = provider_admission.open_broker_trade_push_port(
        broker_id="futu",
        on_deal=lambda _d: None,
        listener=listener,
    )
    with pytest.raises(PortCancelledError) as cancel_exc:
        push_port.start(cancel_event=cancel)
    assert cancel_exc.value.code == PortErrorCode.CANCELLED

    class FakeCtx:
        def __init__(self, state_rsp: tuple[int, Any]) -> None:
            self._rsp = state_rsp
            self.closed = False

        def get_global_state(self) -> tuple[int, Any]:
            return self._rsp

        def close(self) -> None:
            self.closed = True

    listener._ctx = FakeCtx((0, {"program_status_type": "READY", "trd_logined": True}))
    push_port.check_health()

    listener._ctx = FakeCtx((0, {"program_status_type": "NEED_PIC_VERIFY", "trd_logined": False}))
    with pytest.raises(PortAuthRequiredError) as auth_exc:
        push_port.check_health()
    assert auth_exc.value.code == PortErrorCode.AUTH_REQUIRED

    listener._ctx = FakeCtx((-1, "temporary socket drop"))
    with pytest.raises(PortError) as retry_exc:
        push_port.check_health()
    assert not isinstance(retry_exc.value, PortAuthRequiredError)
    assert retry_exc.value.code == PortErrorCode.PROVIDER_ERROR

    push_port.close()
    assert listener._ctx is None


def test_opend_market_quote_adapter_with_real_futu_gateway_offline_transport(tmp_path: Path) -> None:
    """Finding 06 & Open Q2: real FutuGateway (transport-only stub) through _OpenDMarketQuoteAdapter."""
    from datetime import date as _date
    from src.application import short_vol_metrics as svm
    from src.infrastructure.futu_gateway import FutuGateway, _FutuAPIBackend, _FutuAPIClient

    pages_seen: list[Any] = []
    mode = {"kind": "two_pages"}

    class _OfflineQuoteContext:
        def request_trading_days(self, market: str, start: str | None = None, end: str | None = None):
            return 0, [{"time": "2026-12-29", "trade_date_type": "WHOLE"}, {"time": "2026-12-30", "trade_date_type": "WHOLE"}]

        def request_history_kline(self, **params: Any):
            pages_seen.append(params.get("page_req_key"))
            if mode["kind"] == "two_pages":
                if params.get("page_req_key") is None:
                    return 0, [{"code": "US.AAPL", "time_key": "2026-12-29 00:00:00", "close": 120.0}], "page-2"
                return 0, [{"code": "US.AAPL", "time_key": "2026-12-30 00:00:00", "close": 123.45}], None
            if mode["kind"] == "bad_code":
                return 0, [{"code": "US.MSFT", "time_key": "2026-12-30 00:00:00", "close": 400.0}], None
            if mode["kind"] == "stalled_page":
                return 0, [{"code": "US.AAPL", "time_key": "2026-12-29 00:00:00", "close": 120.0}], "stuck"
            return 0, [], None

        def close(self) -> None:
            return None

    backend = _FutuAPIBackend(host="offline", port=0)
    backend._quote_client = _OfflineQuoteContext()
    real_client = _FutuAPIClient(backend, is_option_chain_cache_enabled=False)
    real_gw = FutuGateway(client=real_client, backend=backend, host="offline", port=0)
    quote_port = provider_admission.require_market_quote_port({"market_data": {"provider": "opend"}})
    session = provider_admission._OpenDMarketQuoteSession(real_gw, owned=True)

    cal = quote_port.get_trading_days(session, market="US", start="2026-12-29", end="2026-12-30")
    assert isinstance(cal, TradingCalendarReceipt)
    assert cal.source == "opend"
    assert cal.coverage_complete is True and cal.pagination_complete is True
    assert len(cal.rows) == 2

    # Two-page real pagination through real FutuGateway.request_history_kline
    closes = quote_port.fetch_historical_closes(
        session, code="US.AAPL", start="2026-12-29", end="2026-12-30", adjusted=True,
    )
    assert isinstance(closes, HistoricalCloseSeries)
    assert closes.source == "opend" and closes.autype == "QFQ" and closes.pagination_complete is True
    assert [r["close"] for r in closes.rows] == [120.0, 123.45]
    assert pages_seen == [None, "page-2"]

    # Bad security identity fails closed
    mode["kind"] = "bad_code"
    with pytest.raises(PortDataInvalidError, match="security identity"):
        quote_port.fetch_historical_closes(session, code="US.AAPL", start="2026-12-29", end="2026-12-30", adjusted=True)

    # Non-advancing pagination fails closed
    mode["kind"] = "stalled_page"
    with pytest.raises(PortDataInvalidError, match="did not advance"):
        quote_port.fetch_historical_closes(session, code="US.AAPL", start="2026-12-29", end="2026-12-30", adjusted=True)

    # Open Q2: strict calendar receipt rejects string "false" and non-mapping rows, preserves missing retcode
    class _StrictCalProvider:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def get_trading_days_with_receipt(self, _gw: Any, **_kw: Any) -> dict[str, Any]:
            return self._payload

    bad_bool_adapter = provider_admission._OpenDMarketQuoteAdapter(_StrictCalProvider({
        "market": "US", "start": "2026-12-29", "end": "2026-12-30",
        "coverage_complete": "false", "pagination_complete": True, "page_count": 1, "rows": [], "retcode": 0,
    }))
    with pytest.raises(PortDataInvalidError, match="booleans"):
        bad_bool_adapter.get_trading_days(session, market="US", start="2026-12-29", end="2026-12-30")

    bad_row_adapter = provider_admission._OpenDMarketQuoteAdapter(_StrictCalProvider({
        "market": "US", "start": "2026-12-29", "end": "2026-12-30",
        "coverage_complete": True, "pagination_complete": True, "page_count": 1, "rows": ["bad"], "retcode": 0,
    }))
    with pytest.raises(PortDataInvalidError, match="non-mapping"):
        bad_row_adapter.get_trading_days(session, market="US", start="2026-12-29", end="2026-12-30")

    meta_adapter = provider_admission._OpenDMarketQuoteAdapter(_StrictCalProvider({
        "market": "US", "start": "2026-12-29", "end": "2026-12-30",
        "coverage_complete": False, "pagination_complete": False, "page_count": 0, "rows": [],
        "error_class": "rate_limit", "provider_code": "RATE_LIMIT", "retry_after_ms": 60000,
        "stale": True, "fallback_cache": True,
    }))
    meta_receipt = meta_adapter.get_trading_days(session, market="US", start="2026-12-29", end="2026-12-30")
    assert meta_receipt.retcode is None
    assert meta_receipt.error_class == "rate_limit" and meta_receipt.provider_code == "RATE_LIMIT"
    assert meta_receipt.retry_after_ms == 60000 and meta_receipt.stale is True and meta_receipt.fallback_cache is True

    # Finding 06: dual-source memory & disk QFQ history cache isolation
    mode["kind"] = "two_pages"
    facts_cache: dict[str, Any] = {}
    rows_opend, ev_opend = svm._load_refresh_qfq_history(
        real_gw, market="US", underlier_code="US.AAPL", trading_day=_date(2026, 12, 31),
        history_start=_date(2026, 12, 29), base_dir=tmp_path,
        history_kline_max_wait_sec=5.0, history_kline_window_sec=30.0, history_kline_max_calls=60,
        facts_cache=facts_cache, provider_source="opend", quote_port=quote_port, quote_session=session,
    )
    assert [r["close"] for r in rows_opend] == [120.0, 123.45]
    assert ev_opend["source"] == "opend"
    assert "history" in facts_cache

    class _AltPort:
        provider_name = "alt"

        def fetch_historical_closes(self, _sess: Any, **kw: Any) -> HistoricalCloseSeries:
            return HistoricalCloseSeries(
                source="alt", code=kw["code"], autype="QFQ",
                rows=(
                    {"code": kw["code"], "time_key": "2026-12-29 00:00:00", "close": 220.0},
                    {"code": kw["code"], "time_key": "2026-12-30 00:00:00", "close": 225.0},
                ),
                pagination_complete=True,
            )

    rows_alt, ev_alt = svm._load_refresh_qfq_history(
        real_gw, market="US", underlier_code="US.AAPL", trading_day=_date(2026, 12, 31),
        history_start=_date(2026, 12, 29), base_dir=tmp_path,
        history_kline_max_wait_sec=5.0, history_kline_window_sec=30.0, history_kline_max_calls=60,
        facts_cache=facts_cache, provider_source="alt", quote_port=_AltPort(), quote_session=session,
    )
    assert [r["close"] for r in rows_alt] == [220.0, 225.0]
    assert ev_alt["source"] == "alt"
    assert "history:alt" in facts_cache
    assert svm.qfq_history_cache_path(tmp_path, market="US", underlier_code="US.AAPL", provider_source="opend") != (
        svm.qfq_history_cache_path(tmp_path, market="US", underlier_code="US.AAPL", provider_source="alt")
    )
    session.close()


def test_cold_start_ports_and_admission_zero_sdk_and_zero_pandas() -> None:
    out = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, '.'); "
                "mods = ("
                "'src.ports', "
                "'src.application.broker_identity', "
                "'src.application.provider_admission', "
                "'src.application.short_vol_metrics', "
                "'src.infrastructure.fetch_control', "
                "'src.infrastructure.tabular_records', "
                "'src.interfaces.cli.main'"
                "); "
                "[__import__(m) for m in mods]; "
                "from src.interfaces.cli.main import main as cli_main; "
                "assert cli_main(['--version', '--json']) == 0; "
                "assert cli_main(['--schema']) == 0; "
                "bad = [m for m in ('futu', 'longbridge', 'lark_oapi', 'pandas', 'numpy') if m in sys.modules]; "
                "assert not bad, f'eagerly imported: {bad}'; "
                "print('COLD_START_OK')"
            ),
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    assert out.splitlines()[-1] == "COLD_START_OK"


def test_quote_only_provider_admission_allows_quote_and_rejects_option_chain() -> None:
    """A quote-only provider admits MarketQuotePort cleanly while rejecting OptionChainPort."""
    from types import SimpleNamespace
    from src.application.provider_admission import (
        override_market_provider_for_test,
        require_market_quote_port,
        require_option_chain_port,
        resolve_market_quote_port,
        resolve_option_chain_port,
    )
    from src.ports.errors import PortCapabilityUnavailableError, PortErrorCode

    quote_only = SimpleNamespace(provider_name="fixture", source_name=lambda **_kw: "fixture")
    cfg = {"market_data": {"provider": "fixture"}}

    with override_market_provider_for_test("fixture", quote_port=quote_only):
        assert resolve_market_quote_port(provider="fixture") is quote_only
        assert require_market_quote_port(provider="fixture") is quote_only
        assert resolve_market_quote_port(cfg) is quote_only
        assert require_market_quote_port(cfg) is quote_only

        with pytest.raises(PortCapabilityUnavailableError) as resolve_exc:
            resolve_option_chain_port(provider="fixture")
        assert resolve_exc.value.code == PortErrorCode.CAPABILITY_UNSUPPORTED
        assert resolve_exc.value.provider == "fixture"

        with pytest.raises(PortCapabilityUnavailableError) as require_exc:
            require_option_chain_port(provider="fixture")
        assert require_exc.value.code == PortErrorCode.CAPABILITY_UNSUPPORTED
        assert require_exc.value.provider == "fixture"

        with pytest.raises(PortCapabilityUnavailableError) as cfg_exc:
            require_option_chain_port(cfg)
        assert cfg_exc.value.code == PortErrorCode.CAPABILITY_UNSUPPORTED


def test_evidence_collection_six_close_source_scenarios() -> None:
    """Verify 3-step fail-closed stock mark identity in performance/evidence_collection.py."""
    from domain.domain.performance.models import StockInstrumentKey
    from src.application.performance import evidence_collection as ec

    assert not hasattr(ec, "_STOCK_MARK_IDENTITIES")
    assert not hasattr(ec, "_stock_mark_identity")

    # 1. Conflict: non-OpenD provider with opend_* quote_source -> stock_mark_source_conflict
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "fixture", "quote_source": "opend_unadjusted_daily_close"},
    ) == (None, None, "stock_mark_source_conflict")
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "opend", "quote_source": "opend_unadjusted_daily_close"},
    ) == (None, None, "stock_mark_source_conflict")

    # 2. Missing: non-OpenD provider with missing/blank source & quote_source -> stock_mark_source_missing
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={},
    ) == (None, None, "stock_mark_source_missing")
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "  ", "quote_source": ""},
    ) == (None, None, "stock_mark_source_missing")

    # 3. Valid non-OpenD close source: preserves real non-OpenD source identity
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "fixture", "quote_source": "fixture_daily_close"},
    ) == ("close", "fixture_daily_close", None)
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "fixture"},
    ) == ("close", "fixture_unadjusted_daily_close", None)

    # 4. Default OpenD close: preserves historical opend_unadjusted_daily_close alias
    assert ec._resolve_stock_mark_identity(
        "close",
        cfg={"market_data": {"provider": "opend"}},
        raw={"source": "opend"},
    ) == ("close", "opend_unadjusted_daily_close", None)
    assert ec._resolve_stock_mark_identity("close", cfg=None, raw={}) == (
        "close",
        "opend_unadjusted_daily_close",
        None,
    )

    # 5. prev_close_price (snapshot prev close)
    assert ec._resolve_stock_mark_identity(
        "prev_close_price",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "fixture"},
    ) == ("close_estimate", "prev_close_fallback", None)
    assert ec._resolve_stock_mark_identity(
        "prev_close_price",
        cfg={"market_data": {"provider": "opend"}},
        raw={"source": "opend"},
    ) == ("close_estimate", "prev_close_fallback", None)

    # 6. Realtime spot (last_price)
    assert ec._resolve_stock_mark_identity(
        "last_price",
        cfg={"market_data": {"provider": "fixture"}},
        raw={"source": "fixture"},
    ) == ("spot", "realtime_snapshot", None)
    assert ec._resolve_stock_mark_identity(
        "last_price",
        cfg={"market_data": {"provider": "opend"}},
        raw={"source": "opend"},
    ) == ("spot", "realtime_snapshot", None)

    # End-to-end collect_current_performance_evidence gate check for conflict vs valid non-OpenD close
    inst = StockInstrumentKey(symbol="NVDA", currency="USD")
    conflict_res = ec.collect_current_performance_evidence(
        period_status="partial_current",
        refresh_quotes=True,
        option_positions=(),
        stock_instruments=(inst,),
        now_ms=1_795_618_800_000,
        cfg={"market_data": {"provider": "fixture"}},
        stock_price_fetcher=lambda _item: {
            "price": 120.5,
            "price_field": "close",
            "source": "fixture",
            "quote_source": "opend_unadjusted_daily_close",
            "effective_at_ms": 1_795_618_700_000,
        },
        fx_payload_fetcher=lambda: None,
    )
    assert conflict_res.valuation_marks == ()
    assert any(d.get("code") == "stock_mark_source_conflict" for d in conflict_res.diagnostics)

    valid_res = ec.collect_current_performance_evidence(
        period_status="partial_current",
        refresh_quotes=True,
        option_positions=(),
        stock_instruments=(inst,),
        now_ms=1_795_618_800_000,
        cfg={"market_data": {"provider": "fixture"}},
        stock_price_fetcher=lambda _item: {
            "price": 120.5,
            "price_field": "close",
            "source": "fixture",
            "quote_source": "fixture_daily_close",
            "effective_at_ms": 1_795_618_700_000,
        },
        fx_payload_fetcher=lambda: None,
    )
    assert len(valid_res.valuation_marks) == 1
    assert valid_res.valuation_marks[0].mark_kind == "close"
    assert valid_res.valuation_marks[0].source == "fixture_daily_close"


def test_finding02_settlement_rate_limit_and_error_metadata_real_adapter() -> None:
    """Finding 02: real FutuGatewayRateLimitError/Auth/plain error through real adapter & settlement classification."""
    from src.application.trades.settlement_attempts import (
        SettlementCollectorContract,
        SettlementCapabilitySnapshot,
        backoff_delay_ms,
        classify_observation_outcome,
        extract_provider_error_metadata,
    )
    from src.application.trades.settlement_observation import _query_receipt
    from src.infrastructure.futu_gateway import (
        FutuGatewayAuthExpiredError,
        FutuGatewayError,
        FutuGatewayRateLimitError,
    )

    class _ErrorReceiptGateway:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def get_history_deals(self, **_kw: Any) -> Any:
            raise self._exc

        def get_history_orders(self, **_kw: Any) -> Any:
            raise self._exc

        def close(self) -> None:
            return None

    contract = SettlementCollectorContract()
    capability = SettlementCapabilitySnapshot(
        contract_version=contract.contract_version,
        gateway_adapter_version="test",
        provider_sdk_version="test",
        capability_fingerprint="fp-test",
        capabilities={k: "supported" for k in contract.required_capability_keys},
    )

    # 1. Real FutuGatewayRateLimitError WITH retry_after_ms=420_000 through real adapter (deals & orders)
    rl_hint = FutuGatewayRateLimitError("rate limited", raw_error="too frequent")
    rl_hint.retry_after_ms = 420_000  # type: ignore[attr-defined]
    adapter_hint = provider_admission._FutuBrokerTradeHistoryAdapter(
        host="offline", port=0, receipt_gateway=_ErrorReceiptGateway(rl_hint),
    )
    for source, fn in (
        ("history_deals", adapter_hint.fetch_history_deals_receipt),
        ("history_orders", adapter_hint.fetch_history_orders_receipt),
    ):
        receipt = _query_receipt(
            source=source,
            query_input={"start": "2026-12-29", "end": "2026-12-30"},
            observed_at_ms=1_798_500_000_000,
            query=lambda f=fn: f(
                physical_account_id="1001", environment="REAL", start="2026-12-29", end="2026-12-30",
            ),
        )
        assert receipt["error_class"] == "rate_limit"
        assert receipt["provider_code"] == "RATE_LIMIT"
        assert receipt["retry_after_ms"] == 420_000
        obs = {"complete": False, "source_receipts": {source: receipt}}
        outcome = classify_observation_outcome(
            obs, source_id="lx", account="lx", case_id="case-1", contract=contract, capability=capability,
        )
        assert outcome.kind == "retryable_error"
        assert outcome.error_class == "rate_limit"
        assert outcome.provider_code == "RATE_LIMIT"
        assert outcome.retry_after_ms == 420_000
        assert backoff_delay_ms(
            outcome.kind, attempt_count=1, no_progress_count=0, retry_after_ms=outcome.retry_after_ms,
        ) == 420_000

    # 2. Native FutuGatewayRateLimitError WITHOUT retry_after_ms still preserves RATE_LIMIT & retryable_error
    rl_plain = FutuGatewayRateLimitError("rate limited without hint")
    adapter_plain = provider_admission._FutuBrokerTradeHistoryAdapter(
        host="offline", port=0, receipt_gateway=_ErrorReceiptGateway(rl_plain),
    )
    receipt_plain = _query_receipt(
        source="history_deals",
        query_input={"start": "2026-12-29", "end": "2026-12-30"},
        observed_at_ms=1_798_500_000_000,
        query=lambda: adapter_plain.fetch_history_deals_receipt(
            physical_account_id="1001", environment="REAL", start="2026-12-29", end="2026-12-30",
        ),
    )
    assert receipt_plain["provider_code"] == "RATE_LIMIT"
    assert receipt_plain["error_class"] == "rate_limit"
    assert receipt_plain["retry_after_ms"] is None
    outcome_plain = classify_observation_outcome(
        {"complete": False, "source_receipts": {"history_deals": receipt_plain}},
        source_id="lx", account="lx", case_id="case-1", contract=contract, capability=capability,
    )
    assert outcome_plain.kind == "retryable_error"

    # 3. Auth error & non-retryable PortError are NOT blanket-classified as retryable_error
    auth_err = FutuGatewayAuthExpiredError("auth expired")
    adapter_auth = provider_admission._FutuBrokerTradeHistoryAdapter(
        host="offline", port=0, receipt_gateway=_ErrorReceiptGateway(auth_err),
    )
    receipt_auth = _query_receipt(
        source="history_deals",
        query_input={"start": "2026-12-29", "end": "2026-12-30"},
        observed_at_ms=1_798_500_000_000,
        query=lambda: adapter_auth.fetch_history_deals_receipt(
            physical_account_id="1001", environment="REAL", start="2026-12-29", end="2026-12-30",
        ),
    )
    assert receipt_auth["provider_code"] == "AUTH_EXPIRED"

    generic_err = PortError(code=PortErrorCode.PROVIDER_ERROR, message="non-retryable failure", provider="futu")
    pcode, eclass, retry_ms = extract_provider_error_metadata(generic_err)
    assert eclass == "unknown" and retry_ms is None and pcode == "PROVIDER_ERROR"
    plain_gw_err = FutuGatewayError("unexpected internal fault")
    adapter_fault = provider_admission._FutuBrokerTradeHistoryAdapter(
        host="offline", port=0, receipt_gateway=_ErrorReceiptGateway(plain_gw_err),
    )
    receipt_fault = _query_receipt(
        source="history_deals",
        query_input={"start": "2026-12-29", "end": "2026-12-30"},
        observed_at_ms=1_798_500_000_000,
        query=lambda: adapter_fault.fetch_history_deals_receipt(
            physical_account_id="1001", environment="REAL", start="2026-12-29", end="2026-12-30",
        ),
    )
    outcome_fault = classify_observation_outcome(
        {"complete": False, "source_receipts": {"history_deals": receipt_fault}},
        source_id="lx", account="lx", case_id="case-1", contract=contract, capability=capability,
    )
    assert outcome_fault.kind == "unknown_error"


def test_finding03_offline_quote_projection_and_broker_only_startup_skip_market_opend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 03: broker-only auto_intake, attribution config hash, and offline projection must not load market-opend."""
    import threading
    from src.application.bot.control import attribution_operations
    from src.application.plugin_runtime import PluginUnavailableError
    from src.application.trades import auto_intake

    orig_require = provider_admission.require_plugin
    market_opend_calls: list[str] = []

    def _forbid_market_opend(plugin_id: str, *args: Any, **kwargs: Any) -> Any:
        if plugin_id == "market-opend":
            market_opend_calls.append(plugin_id)
            raise PluginUnavailableError(plugin_id, "market-opend disabled in sentinel test")
        return orig_require(plugin_id, *args, **kwargs)

    monkeypatch.setattr(provider_admission, "require_plugin", _forbid_market_opend)

    cfg = {
        "market_data": {"provider": "opend"},
        "symbols": [{"symbol": "NVDA", "fetch": {"source": "opend", "host": "127.0.0.1", "port": 11111}}],
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "host": "127.0.0.1", "port": 11111, "trd_env": "REAL"}}
        },
    }

    # 1. Pure offline route projection & attribution config hash do not touch market-opend
    route = provider_admission.project_market_quote_route_offline(cfg)
    assert route.ok is True
    assert route.opaque_binding["host"] == "127.0.0.1"
    assert route.opaque_binding["port"] == 11111
    assert attribution_operations._admission_config_hash(cfg, account="lx")
    assert market_opend_calls == []

    # 2. Broker-only auto_intake with settlement_observation.enabled=False starts & exits cleanly without market-opend
    started = threading.Event()
    start_calls: list[int] = []
    health_checks: list[int] = []
    status_writes: list[dict[str, Any]] = []

    class _FakePushPort:
        broker_id = "futu"

        def start(self, *, cancel_event=None, on_wait=None) -> None:
            start_calls.append(1)
            started.set()
            if on_wait is not None:
                on_wait()

        def check_health(self) -> None:
            health_checks.append(1)
            stop.set()

        def close(self) -> None:
            return None

    class _FakeHistoryClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            return None

    stop = threading.Event()
    timed_out = threading.Event()
    watchdog = threading.Timer(5.0, lambda: (timed_out.set(), stop.set()))
    watchdog.daemon = True
    monkeypatch.setattr(auto_intake, "open_broker_trade_push_port", lambda *_a, **_kw: _FakePushPort())
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", _FakeHistoryClient)
    monkeypatch.setattr(auto_intake, "reconcile_due_lifecycle_cases_for_source", lambda *_a, **_kw: {"provider_results": []})
    monkeypatch.setattr(auto_intake, "append_lifecycle_attempt_checkpoint_seal", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        auto_intake,
        "_write_listener_status",
        lambda _path, state, **kw: status_writes.append({"state": dict(state), **kw}),
    )
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    source = {
        "id": "lx",
        "account": "lx",
        "host": "127.0.0.1",
        "port": 11111,
        "account_mapping": {"1001": "lx"},
        "futu_account_ids": ["1001"],
        "state_path": tmp_path / "state.json",
        "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json",
        "inbox_path": tmp_path / "inbox.sqlite3",
        "backfill_checkpoint_path": tmp_path / "backfill.json",
        "reconnect_sec": 1,
        "backfill": {"enabled": False},
        "receipt": {"enabled": False},
        "combo_reconciliation_mode": "off",
        "settlement_observation": {"enabled": False},
    }
    watchdog.start()
    try:
        rc = auto_intake._run_listener_source_loop(
            source=source,
            repo=repo,
            cfg=cfg,
            cfg_path=tmp_path / "config.json",
            runtime_root=tmp_path,
            runtime_root_source="test",
            intake_cfg={"mode": "apply", "enabled": True},
            apply_changes=True,
            receipt_callback=lambda _: {},
            process_lock=threading.RLock(),
            stop_event=stop,
        )
    finally:
        watchdog.cancel()
    assert not timed_out.is_set(), f"listener loop hung; status_writes={status_writes}"
    assert rc == 0
    assert started.is_set()
    assert start_calls == [1]
    assert health_checks == [1]
    assert market_opend_calls == []

    # 3. Direct online admission of market-opend still enforces require_plugin("market-opend")
    with pytest.raises(PluginUnavailableError):
        provider_admission.require_market_quote_port(cfg)
    assert market_opend_calls == ["market-opend"]


def test_finding04_optional_quote_missing_vs_missing_static_through_factories(tmp_path: Path) -> None:
    """Finding 04: missing optional quote preserves 3 broker receipts & SIMULATE trd_env instead of blocked_static."""
    from src.application.trades.lifecycle_runtime import reconcile_due_lifecycle_cases_for_source
    from src.application.trades.settlement_observation import build_settlement_observation_collector
    from tests.test_settlement_observation import _repo_with_pending_case, lifecycle_case_read_model

    repo, lifecycle_case, policy, _anchor_ms = _repo_with_pending_case(tmp_path)
    now_ms = int(policy["settlement_deadline_ms"]) + 1
    read_model = lifecycle_case_read_model(repo, case_id=str(lifecycle_case["case_id"]), now_ms=now_ms)

    deal_envs: list[str] = []
    order_envs: list[str] = []
    pos_envs: list[str] = []

    class _FakeHistoryPort:
        broker_id = "futu"

        def fetch_history_deals_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            deal_envs.append(environment)
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def fetch_history_orders_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            order_envs.append(environment)
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

    class _FakePortfolioPort:
        broker_id = "futu"

        def fetch_fresh_positions_receipt(
            self, *, physical_account_id: str, environment: str, refresh_cache: bool = True,
        ) -> dict[str, Any]:
            pos_envs.append(environment)
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

    collector1 = build_settlement_observation_collector(
        repo=repo,
        trade_history_port=_FakeHistoryPort(),
        portfolio_port=_FakePortfolioPort(),
        quote_port=None,
        quote_session=None,
        quote_dependency_error="canonical route conflict",
        futu_account_ids=["1001"],
        trd_env="SIMULATE",
        now_ms_fn=lambda: now_ms,
        source_id="lx",
    )
    collector2 = build_settlement_observation_collector(
        repo=repo,
        trade_history_port=_FakeHistoryPort(),
        portfolio_port=_FakePortfolioPort(),
        quote_port=None,
        quote_session=None,
        quote_dependency_error="canonical route conflict",
        futu_account_ids=["1001"],
        trd_env="SIMULATE",
        now_ms_fn=lambda: now_ms,
        source_id="lx",
    )
    assert collector1.capability.supported is True
    assert collector1.capability.capabilities["quote.trading_calendar"] == "optional_unavailable"
    assert collector1.capability.missing_keys == ()
    assert collector1.capability.capability_fingerprint == collector2.capability.capability_fingerprint

    io_starts: list[int] = []
    outcome = collector1.collect_outcome(
        lifecycle_case,
        read_model,
        before_first_provider_io=lambda: io_starts.append(1),
    )
    assert outcome.kind == "unknown_error"
    assert outcome.error_class == "dependency_unavailable"
    assert outcome.query_errors == ({"source": "trading_calendar", "error": "canonical route conflict"},)
    assert len(io_starts) == 1
    assert deal_envs == ["SIMULATE"]
    assert order_envs == ["SIMULATE"]
    assert pos_envs == ["SIMULATE"]
    raw_obs = collector1(lifecycle_case, read_model)
    assert raw_obs["complete"] is False
    assert raw_obs["source_receipts"]["history_deals"]["status"] == "complete"
    assert raw_obs["source_receipts"]["history_orders"]["status"] == "complete"
    assert raw_obs["source_receipts"]["fresh_positions"]["status"] == "complete"
    cal = raw_obs["source_receipts"]["trading_calendar"]
    assert cal["status"] == "incomplete"
    assert cal["error"] == "canonical route conflict"

    # Via lifecycle_runtime factory: executes provider attempt (not blocked_static)
    seals: list[dict[str, Any]] = []
    runtime_res = reconcile_due_lifecycle_cases_for_source(
        repo,
        source={
            "id": "lx",
            "account": "lx",
            "futu_account_ids": ["1001"],
            "inbox_path": tmp_path / "inbox.sqlite3",
        },
        trade_history_port=_FakeHistoryPort(),
        portfolio_port=_FakePortfolioPort(),
        quote_port=None,
        quote_session=None,
        quote_dependency_error="canonical route conflict",
        trd_env="SIMULATE",
        now_ms=now_ms,
        apply_changes=True,
        seal_sink=seals.append,
    )
    assert runtime_res["provider_attempt_count"] == 1
    assert runtime_res["provider_results"][0]["outcome"]["kind"] != "blocked_static"

    # True static missing method on installed broker role MUST still return blocked_static with zero I/O
    class _BrokenHistoryPort:
        broker_id = "futu"

    broken_collector = build_settlement_observation_collector(
        repo=repo,
        trade_history_port=_BrokenHistoryPort(),
        portfolio_port=_FakePortfolioPort(),
        quote_port=None,
        quote_session=None,
        futu_account_ids=["1001"],
        trd_env="SIMULATE",
        now_ms_fn=lambda: now_ms,
        source_id="lx",
    )
    assert broken_collector.capability.supported is False
    assert "broker.history_deals" in broken_collector.capability.missing_keys
    blocked_io: list[int] = []
    blocked_outcome = broken_collector.collect_outcome(
        lifecycle_case,
        read_model,
        before_first_provider_io=lambda: blocked_io.append(1),
    )
    assert blocked_outcome.kind == "blocked_static"
    assert blocked_io == []


def test_finding07_08_default_performance_collection_raw_provenance_and_capture_clock() -> None:
    """Findings 07 & 08: default performance collection preserves raw missing source and separates capture clock."""
    from datetime import datetime, timezone
    from domain.domain.performance.models import StockInstrumentKey
    from src.application.performance import evidence_collection as ec

    cutoff_ms = 1_784_905_200_000  # 2026-07-24T15:00:00Z
    quote_calls: list[dict[str, Any]] = []
    response_payload: dict[str, Any] = {}

    class _FixtureSession:
        def close(self) -> None:
            return None

    class _FixtureQuotePort:
        provider_name = "fixture"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "fixture"

        def resolve_route(self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="fixture", source="fixture", status="ok", route_key="r1", opaque_binding={})

        def open_session(self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None, pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None) -> MarketQuoteSession:
            return _FixtureSession()

        def get_underlier_observations(self, session: MarketQuoteSession, codes: Sequence[str], *, market: str, **options: Any) -> Mapping[str, Any]:
            return {
                code: {
                    "market": market,
                    "market_state": "MORNING",
                    "observed_at": datetime.fromtimestamp(cutoff_ms / 1000, tz=timezone.utc),
                    "trade_time": datetime.fromtimestamp((cutoff_ms - 30_000) / 1000, tz=timezone.utc),
                    "spot": 100.0,
                    "price_field": "close",
                    "usable": True,
                }
                for code in codes
            }

        def get_stock_valuation_quote(self, session: MarketQuoteSession, *, symbol: str, underlier: Any, observation: Any, **options: Any) -> Mapping[str, Any]:
            from src.application.opening_quote_evidence import normalize_underlier_observation

            now_fn = options.get("now_ms")
            observed_now = int(now_fn()) if callable(now_fn) else cutoff_ms
            quote_calls.append({"symbol": symbol, "observed_now_ms": observed_now, "cutoff_ms": cutoff_ms})
            obs_dt = datetime.fromtimestamp(observed_now / 1000, tz=timezone.utc)
            trade_ms = observed_now - 30_000
            from zoneinfo import ZoneInfo

            trade_local = datetime.fromtimestamp(trade_ms / 1000, tz=ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S")
            norm_obs = normalize_underlier_observation(
                code=f"US.{symbol}",
                market="US",
                snapshot_row={"code": f"US.{symbol}", "last_price": 100.0, "update_time": trade_local, "sec_status": "NORMAL", "suspension": False},
                market_state_row={"code": f"US.{symbol}", "market_state": "MORNING"},
                now_utc=obs_dt,
            )
            out = {
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "spot": 100.0,
                "price_field": response_payload.get("price_field", "close"),
                "quote_time_ms": trade_ms,
                "quote_observed_at_ms": observed_now,
                "quote_observation": norm_obs.to_dict(),
            }
            if "source" in response_payload:
                out["source"] = response_payload["source"]
            if "quote_source" in response_payload:
                out["quote_source"] = response_payload["quote_source"]
            return out

    cfg = {"market_data": {"provider": "fixture"}, "symbols": [{"symbol": "NVDA"}, {"symbol": "AAPL"}]}
    nvda = StockInstrumentKey(symbol="NVDA", currency="USD")
    aapl = StockInstrumentKey(symbol="AAPL", currency="USD")

    with override_market_provider_for_test("fixture", quote_port=_FixtureQuotePort()):
        # 1. Missing source & quote_source on non-OpenD default path MUST fail closed (NOT backfilled with quote_port.source_name())
        response_payload.clear()
        missing_res = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(),
            stock_instruments=(nvda,),
            now_ms=cutoff_ms,
            cfg=cfg,
            fx_payload_fetcher=lambda: None,
        )
        assert missing_res.valuation_marks == ()
        assert any(d.get("code") == "stock_mark_source_missing" for d in missing_res.diagnostics)

        # 2. Blank source also fails closed
        response_payload.clear()
        response_payload.update({"source": "   ", "quote_source": ""})
        blank_res = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(),
            stock_instruments=(nvda,),
            now_ms=cutoff_ms,
            cfg=cfg,
            fx_payload_fetcher=lambda: None,
        )
        assert blank_res.valuation_marks == ()
        assert any(d.get("code") == "stock_mark_source_missing" for d in blank_res.diagnostics)

        # 3. Spoofed opend_* quote_source on fixture provider fails closed with conflict
        response_payload.clear()
        response_payload.update({"source": "fixture", "quote_source": "opend_unadjusted_daily_close"})
        conflict_res = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(),
            stock_instruments=(nvda,),
            now_ms=cutoff_ms,
            cfg=cfg,
            fx_payload_fetcher=lambda: None,
        )
        assert conflict_res.valuation_marks == ()
        assert any(d.get("code") == "stock_mark_source_conflict" for d in conflict_res.diagnostics)

        # 4. Valid non-OpenD source + advancing post-fetch capture_clock_ms distinct from valuation cutoff now_ms (Finding 08)
        response_payload.clear()
        response_payload.update({"source": "fixture", "quote_source": "fixture_daily_close"})
        quote_calls.clear()
        clock_values = iter([cutoff_ms + 35_000, cutoff_ms + 92_000])
        valid_res = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(),
            stock_instruments=(nvda, aapl),
            now_ms=cutoff_ms,
            capture_clock_ms=lambda: next(clock_values),
            cfg=cfg,
            fx_payload_fetcher=lambda: None,
        )
        assert len(valid_res.valuation_marks) == 2
        assert all(m.source == "fixture_daily_close" for m in valid_res.valuation_marks)
        assert [c["observed_now_ms"] for c in quote_calls] == [cutoff_ms + 35_000, cutoff_ms + 92_000]
        assert all(c["observed_now_ms"] != cutoff_ms for c in quote_calls)


def test_finding10_strict_protocol_addressless_dual_route_and_ondemand_chain() -> None:
    """Finding 10: strict protocol signatures (no **kwargs), address-less dual routes, on-demand OptionChainPort."""
    from domain.domain.performance.models import StockInstrumentKey
    from src.application.performance import evidence_collection as ec
    from src.application.positions.assigned_stock_quotes import refresh_assigned_stock_quote_snapshots

    opened_routes: list[str] = []

    class _StrictSession:
        def __init__(self, route_key: str) -> None:
            self.route_key = route_key
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _StrictQuoteOnlyPort:
        provider_name = "strict_alt"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "strict_alt"

        # Strictly exact MarketQuotePort.resolve_route signature (NO **kwargs!)
        def resolve_route(
            self,
            config: Mapping[str, Any],
            *,
            market: str | None = None,
            symbol: str | None = None,
            config_key: str | None = None,
        ) -> MarketQuoteRoute:
            rkey = f"route:{str(market or symbol or 'default').upper()}"
            return MarketQuoteRoute(
                provider="strict_alt",
                source="strict_alt",
                status="ok",
                route_key=rkey,
                opaque_binding={},  # address-less!
            )

        # Strictly exact MarketQuotePort.open_session signature (NO **kwargs!)
        def open_session(
            self,
            route: MarketQuoteRoute | None = None,
            *,
            config: Mapping[str, Any] | None = None,
            pool: Any | None = None,
            chain_cache: bool = True,
            deadline: float | None = None,
            cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            rkey = route.route_key if route is not None else "none"
            opened_routes.append(rkey)
            return _StrictSession(rkey)

        def get_underlier_observations(
            self, session: MarketQuoteSession, codes: Sequence[str], *, market: str, **options: Any
        ) -> Mapping[str, Any]:
            from datetime import datetime, timezone

            now = datetime(2026, 7, 24, 15, 0, tzinfo=timezone.utc)
            return {
                code: {
                    "market": market,
                    "market_state": "TRADING",
                    "observed_at": now,
                    "trade_time": now,
                    "spot": 150.0,
                    "price_field": "last_price",
                    "usable": True,
                }
                for code in codes
            }

        def get_stock_valuation_quote(
            self, session: MarketQuoteSession, *, symbol: str, underlier: Any, observation: Any, **options: Any
        ) -> Mapping[str, Any]:
            from zoneinfo import ZoneInfo
            from src.application.opening_quote_evidence import normalize_underlier_observation

            obs_ms = 1_784_905_200_000
            trade_ms = obs_ms - 30_000
            trade_local = datetime.fromtimestamp(trade_ms / 1000, tz=ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S")
            norm_obs = normalize_underlier_observation(
                code=f"US.{symbol}",
                market="US",
                snapshot_row={"code": f"US.{symbol}", "last_price": 150.0, "update_time": trade_local, "sec_status": "NORMAL", "suspension": False},
                market_state_row={"code": f"US.{symbol}", "market_state": "MORNING"},
                now_utc=datetime.fromtimestamp(obs_ms / 1000, tz=timezone.utc),
            )
            return {
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "spot": 150.0,
                "price_field": "last_price",
                "source": "strict_alt",
                "quote_source": "strict_alt_spot",
                "quote_time_ms": trade_ms,
                "quote_observed_at_ms": obs_ms,
                "quote_observation": norm_obs.to_dict(),
            }

    strict_port = _StrictQuoteOnlyPort()
    r_us = strict_port.resolve_route({}, market="US")
    r_hk = strict_port.resolve_route({}, market="HK")
    assert r_us.opaque_binding == {} and r_hk.opaque_binding == {}
    assert r_us.isolation_key() != r_hk.isolation_key()

    cfg = {"market_data": {"provider": "strict_alt"}, "symbols": [{"symbol": "NVDA"}]}
    with override_market_provider_for_test("strict_alt", quote_port=strict_port):
        # 1. Address-less non-OpenD route works in assigned_stock_quotes without host/port
        res = refresh_assigned_stock_quote_snapshots(
            [{"symbol": "NVDA", "status": "open", "shares_remaining": 100}],
            cfg=cfg,
            now_ms=lambda: 1_784_905_200_000,
        )
        assert res.diagnostics["status"] != "source_unavailable"
        assert opened_routes

        # 2. Quote-only performance collection (no unresolved option contracts) does NOT require OptionChainPort
        perf = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(),
            stock_instruments=(StockInstrumentKey(symbol="NVDA", currency="USD"),),
            now_ms=1_784_905_200_000,
            capture_clock_ms=lambda: 1_784_905_200_000,
            cfg=cfg,
            fx_payload_fetcher=lambda: None,
        )
        assert len(perf.valuation_marks) == 1
        assert perf.valuation_marks[0].mark_kind == "spot"


def test_finding11_strict_deal_enrichment_result_and_settlement_port_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 11: DealAccountEnrichmentResult neutral contract & open_broker_settlement_ports lifecycle."""
    from src.application.trades import auto_intake

    # Verify auto_intake and assignment_cash_notification no longer touch private _receipt_gateway / _ensure_gateway
    import inspect
    from src.application import assignment_cash_notification as acn

    auto_src = inspect.getsource(auto_intake)
    acn_src = inspect.getsource(acn)
    assert "._receipt_gateway" not in auto_src and '"_receipt_gateway"' not in auto_src
    assert "._ensure_gateway" not in acn_src and '"_ensure_gateway"' not in acn_src

    # Verify open_broker_settlement_ports shares one lifecycle cleanly and closes owned gateway on close
    closed_count = 0

    class _FakeSharedGateway:
        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    fake_gw = _FakeSharedGateway()
    from src.infrastructure import futu_gateway as fg_mod
    from src.infrastructure import futu_history_deals as fhd_mod

    monkeypatch.setattr(fg_mod, "build_futu_gateway", lambda **_kw: fake_gw)
    monkeypatch.setattr(fhd_mod, "OpenDHistoryDealClient", lambda **_kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        provider_admission,
        "require_plugin",
        lambda pid: SimpleNamespace(
            build_futu_gateway=lambda **_kw: fake_gw,
            build_ready_futu_broker_gateway=lambda **_kw: fake_gw,
            open_history_deal_client=lambda **_kw: SimpleNamespace(close=lambda: None),
        ),
    )
    th_port, pf_port = provider_admission.open_broker_settlement_ports(
        {"account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "host": "offline", "port": 11111}}}},
        account="lx",
        broker_id="futu",
        route_binding={"host": "offline", "port": 11111},
        eager_receipt_gateway=True,
    )
    assert isinstance(th_port, BrokerTradeHistoryPort)
    assert isinstance(pf_port, BrokerPortfolioPort)
    pf_port.close()  # non-owned gateway must not double-close
    assert closed_count == 0
    th_port.close()  # owning trade_history_port closes shared gateway exactly once
    assert closed_count == 1

    # Strict DealAccountEnrichmentResult contract check
    enr = DealAccountEnrichmentResult(
        payload={"deal_id": "d1", "status": "FILLED_ALL"},
        diagnostics={"matched": True},
    )
    assert enr.payload["status"] == "FILLED_ALL"
    assert enr.diagnostics == {"matched": True}


def test_finding13_multi_account_tick_trading_day_guard_routes_opend_through_quote_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 13: OpenD default trading-day guard uses MarketQuotePort.get_trading_days (no trading_day_via_futu bypass)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.application import multi_account_tick as mat
    from src.infrastructure import external_services

    monkeypatch.setattr(
        external_services,
        "trading_day_via_futu",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("trading_day_via_futu must not be called by business guard")),
    )

    state: dict[str, Any] = {"mode": "trading"}
    closed_sessions: list[bool] = []

    class _Sess:
        def close(self) -> None:
            closed_sessions.append(True)

    class _GuardPort:
        provider_name = "opend"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "opend"

        def resolve_route(self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="opend", source="opend", status="ok", route_key="r", opaque_binding={"host": "offline", "port": 11111})

        def open_session(self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None, pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None) -> MarketQuoteSession:
            return _Sess()

        def get_trading_days(self, session: MarketQuoteSession, *, market: str, start: str, end: str, **controls: Any) -> TradingCalendarReceipt:
            m = state["mode"]
            if m == "timeout":
                raise TimeoutError("deadline reached")
            if m == "unreachable":
                raise PortError(code=PortErrorCode.UNREACHABLE, message="down", provider="opend")
            if m == "incomplete":
                return TradingCalendarReceipt(source="opend", market=market, start=start, end=end, rows=(), coverage_complete=False, pagination_complete=False, page_count=0, retcode=-1)
            if m == "bad_row":
                return TradingCalendarReceipt(source="opend", market=market, start=start, end=end, rows=({"time": start, "trade_date_type": "BOGUS"},), coverage_complete=True, pagination_complete=True, page_count=1, retcode=0)
            if m == "closed":
                return TradingCalendarReceipt(source="opend", market=market, start=start, end=end, rows=(), coverage_complete=True, pagination_complete=True, page_count=1, retcode=0)
            if m == "trading_keyword":
                return TradingCalendarReceipt(source="opend", market=market, start=start, end=end, rows=({"time": start, "trade_date_type": "TRADING"},), coverage_complete=True, pagination_complete=True, page_count=1, retcode=0)
            return TradingCalendarReceipt(source="opend", market=market, start=start, end=end, rows=({"time": start, "trade_date_type": "WHOLE"},), coverage_complete=True, pagination_complete=True, page_count=1, retcode=0)

    cfg = {"market_data": {"provider": "opend"}}
    with override_market_provider_for_test("opend", quote_port=_GuardPort()):
        # US trading day (WHOLE)
        state["mode"] = "trading"
        assert mat._is_trading_day_guard_for_market(cfg, market="US") == (True, "US")
        # Legacy TRADING keyword preserved
        state["mode"] = "trading_keyword"
        assert mat._is_trading_day_guard_for_market(cfg, market="HK") == (True, "HK")
        # HK closed / empty calendar
        state["mode"] = "closed"
        assert mat._is_trading_day_guard_for_market(cfg, market="HK") == (False, "HK")
        # Incomplete receipt -> None (fail-open guard)
        state["mode"] = "incomplete"
        assert mat._is_trading_day_guard_for_market(cfg, market="US") == (None, "US")
        # Bad row -> None
        state["mode"] = "bad_row"
        assert mat._is_trading_day_guard_for_market(cfg, market="US") == (None, "US")
        # Unreachable -> None
        state["mode"] = "unreachable"
        assert mat._is_trading_day_guard_for_market(cfg, market="US") == (None, "US")
        # TimeoutError propagates (not swallowed)
        state["mode"] = "timeout"
        with pytest.raises(TimeoutError):
            mat._is_trading_day_guard_for_market(cfg, market="US")
        assert len(closed_sessions) == 7
        # Verify timezone sanity used
        assert datetime.now(ZoneInfo("America/New_York")).date() is not None


def test_opend_market_quote_adapter_cross_year_calendar_l010_and_real_gateway(tmp_path: Path) -> None:
    """#1664 + L010 + WU-2: real MarketQuotePort preserves cross-year empty Python list and rejects None/DataFrame."""
    import pandas as pd
    from src.application.opend_fetch_config import OpenDFetchLimits
    from src.application.opend_utils import normalize_underlier
    from src.application.opening_quote_evidence import normalize_underlier_observation
    from src.infrastructure.futu_gateway import FutuGateway, _FutuAPIBackend, _FutuAPIClient

    class _CrossYearSDKQuoteContext:
        def request_trading_days(self, market: str, start: str | None = None, end: str | None = None):
            if str(start or "").startswith("2027-"):
                return 0, []
            return 0, [
                {"time": "2026-12-28", "trade_date_type": "WHOLE"},
                {"time": "2026-12-29", "trade_date_type": "WHOLE"},
                {"time": "2026-12-30", "trade_date_type": "WHOLE"},
                {"time": "2026-12-31", "trade_date_type": "MORNING"},
            ]

        def request_history_kline(self, **params: Any):
            return 0, [{"code": params["code"], "time_key": f"{params['start']} 00:00:00", "close": 400.0}], None

        def close(self) -> None:
            return None

    backend = _FutuAPIBackend(host="offline", port=0)
    backend._quote_client = _CrossYearSDKQuoteContext()
    real_client = _FutuAPIClient(backend, is_option_chain_cache_enabled=False)
    real_gw = FutuGateway(client=real_client, backend=backend, host="offline", port=0)
    quote_port = provider_admission.require_market_quote_port({"market_data": {"provider": "opend"}})
    session = provider_admission._OpenDMarketQuoteSession(real_gw, owned=True)

    # 1. Native empty 2027 list preserved cleanly as Python list in TradingCalendarReceipt.to_dict()
    cal_2027 = quote_port.get_trading_days(session, market="HK", start="2027-01-01", end="2027-01-14")
    assert cal_2027.coverage_complete is True and cal_2027.pagination_complete is True
    assert cal_2027.page_count == 1 and cal_2027.retcode == 0 and cal_2027.rows == ()
    as_dict = cal_2027.to_dict()
    assert type(as_dict["rows"]) is list and as_dict["rows"] == []

    # 2. L010 fail-closed: rows=None or DataFrame on complete receipt MUST NOT be coerced to []
    class _RawProvider:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def get_trading_days_with_receipt(self, _gw: Any, **_kw: Any) -> dict[str, Any]:
            return self._payload

    for bad_rows in (None, pd.DataFrame()):
        bad_adapter = provider_admission._OpenDMarketQuoteAdapter(_RawProvider({
            "market": "HK", "start": "2027-01-01", "end": "2027-01-14",
            "retcode": 0, "coverage_complete": True, "pagination_complete": True,
            "page_count": 1, "rows": bad_rows,
        }))
        with pytest.raises(PortDataInvalidError, match="must be a list"):
            bad_adapter.get_trading_days(session, market="HK", start="2027-01-01", end="2027-01-14")

    # 3. End-to-end closed-market cross-year valuation through real MarketQuotePort + real FutuGateway
    now = datetime.fromisoformat("2026-12-31T05:00:00+00:00")
    now_ms = int(now.timestamp() * 1000)
    obs = normalize_underlier_observation(
        code="HK.00700",
        market="HK",
        snapshot_row={
            "code": "HK.00700",
            "last_price": 400.0,
            "update_time": "2026-12-31 12:00:00",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "HK.00700", "market_state": "CLOSED"},
        now_utc=now,
    )
    quote = quote_port.get_stock_valuation_quote(
        session,
        symbol="0700.HK",
        underlier=normalize_underlier("0700.HK", base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    assert quote["quote_status"] == "closed_market_carry"
    assert quote["spot"] == 400.0
    carry = quote["market_evidence"]["closed_market_carry"]
    cal_ev = carry["calendars"]["HK"]
    assert cal_ev["end"] == "2026-12-31"
    assert cal_ev["future_receipt"]["receipt"]["rows"] == []
    scheduled = cal_ev["scheduled_next_year"]
    assert scheduled["future_opend_status"] == "empty"
    assert scheduled["first_open_utc"] == "2027-01-04T01:30:00+00:00"
    mark = quote["market_evidence"]["stocks"][0]
    assert mark["valid_until_ms"] == int(datetime.fromisoformat("2027-01-04T01:30:00+00:00").timestamp() * 1000)


def test_finding04_auto_intake_lazy_quote_session_isolation_recovery_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 04 R2: auto settlement opens quote session lazily after before_first_provider_io,
    preserves 3 broker receipts on quote failure, recovers on retry, propagates cancel, and closes cleanly.
    """
    import asyncio
    from src.application.trades import auto_intake
    from tests.test_settlement_observation import _repo_with_pending_case, lifecycle_case_read_model

    repo, lifecycle_case, policy, _anchor_ms = _repo_with_pending_case(tmp_path)
    now_ms = int(policy["settlement_deadline_ms"]) + 1
    read_model = lifecycle_case_read_model(repo, case_id=str(lifecycle_case["case_id"]), now_ms=now_ms)

    events: list[str] = []
    close_counts = {"history": 0, "portfolio": 0, "quote_session": 0}
    quote_mode = {"mode": "fail_qot_login"}

    class _HistoryPort:
        broker_id = "futu"

        def fetch_history_deals_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            events.append("history_deals")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def fetch_history_orders_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            events.append("history_orders")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def close(self) -> None:
            close_counts["history"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _PortfolioPort:
        broker_id = "futu"

        def fetch_fresh_positions_receipt(
            self, *, physical_account_id: str, environment: str, refresh_cache: bool = True,
        ) -> dict[str, Any]:
            events.append("fresh_positions")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def close(self) -> None:
            close_counts["portfolio"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _QuoteSession:
        def close(self) -> None:
            close_counts["quote_session"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _LazyQuotePort:
        provider_name = "fixture"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "fixture"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="fixture", source="fixture", status="ok", route_key="r-settle")

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            events.append(f"quote_open:{quote_mode['mode']}")
            if quote_mode["mode"] == "fail_qot_login":
                raise RuntimeError("qot_logined=False")
            if quote_mode["mode"] == "cancel":
                raise asyncio.CancelledError("cancelled")
            return _QuoteSession()

        def get_trading_days(
            self, session: MarketQuoteSession, *, market: str, start: str, end: str, **controls: Any,
        ) -> TradingCalendarReceipt:
            events.append("trading_calendar")
            return TradingCalendarReceipt(
                source="fixture",
                market=market,
                start=start,
                end=end,
                rows=({"time": start, "trade_date_type": "WHOLE"},),
                coverage_complete=True,
                pagination_complete=True,
                page_count=1,
                retcode=0,
            )

    monkeypatch.setattr(
        auto_intake,
        "open_broker_settlement_ports",
        lambda *_a, **_kw: (_HistoryPort(), _PortfolioPort()),
    )

    stop = threading.Event()
    timed_out = threading.Event()
    watchdog = threading.Timer(5.0, lambda: (timed_out.set(), stop.set()))
    watchdog.daemon = True
    attempt_results: list[dict[str, Any]] = []

    class _PushAdapter:
        broker_id = "futu"

        def start(self, *, cancel_event=None, on_wait=None) -> None:
            events.append("push_start")
            if on_wait is not None:
                on_wait()

        def check_health(self) -> None:
            return None

        def close(self) -> None:
            events.append("push_close")

    class _FakeHistoryClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            return None

    def _fake_reconcile(
        repo_arg: Any,
        *,
        source: Mapping[str, Any],
        settlement_collector_factory: Callable[[], Any],
        **_kw: Any,
    ) -> dict[str, Any]:
        # Building the collector MUST NOT trigger quote open_session I/O yet!
        collector = settlement_collector_factory()
        assert not any(e.startswith("quote_open:") for e in events), events

        # Attempt 1: quote open_session fails (qot_logined=False) -> 3 broker receipts complete,
        # trading_calendar dependency_unavailable, before_first_provider_io fires BEFORE quote open.
        events.clear()
        outcome1 = collector.collect_outcome(
            lifecycle_case,
            read_model,
            before_first_provider_io=lambda: events.append("before_first_provider_io"),
        )
        obs1 = collector(lifecycle_case, read_model)
        attempt_results.append({"outcome1": outcome1, "obs1": obs1, "events1": list(events)})

        # Broker ports MUST remain alive (NOT closed due to quote failure)
        assert close_counts["history"] == 0 and close_counts["portfolio"] == 0

        # Attempt 2: quote recovers -> lazy open_session succeeds, all 4 receipts complete
        quote_mode["mode"] = "ok"
        events.clear()
        obs2 = collector(lifecycle_case, read_model)
        attempt_results.append({"obs2": obs2, "events2": list(events)})

        # Attempt 3: fresh collector with CancelledError on quote open MUST propagate CancelledError
        quote_mode["mode"] = "cancel"
        collector_cancel = auto_intake.build_settlement_observation_collector(
            repo=repo_arg,
            trade_history_port=_HistoryPort(),
            portfolio_port=_PortfolioPort(),
            quote_port=_LazyQuotePort(),
            quote_session=None,
            quote_session_opener=lambda: _LazyQuotePort().open_session(None, chain_cache=False),
            futu_account_ids=["1001"],
            trd_env="REAL",
            now_ms_fn=lambda: now_ms,
            source_id="lx",
        )
        cancel_caught = False
        try:
            collector_cancel.collect_outcome(lifecycle_case, read_model)
        except asyncio.CancelledError:
            cancel_caught = True
        attempt_results.append({"cancel_caught": cancel_caught})
        stop.set()
        return {"due_case_count": 1, "provider_attempt_count": 1, "provider_results": []}

    monkeypatch.setattr(auto_intake, "open_broker_trade_push_port", lambda *_a, **_kw: _PushAdapter())
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", _FakeHistoryClient)
    monkeypatch.setattr(auto_intake, "reconcile_due_lifecycle_cases_for_source", _fake_reconcile)
    monkeypatch.setattr(auto_intake, "append_lifecycle_attempt_checkpoint_seal", lambda *_a, **_kw: None)
    monkeypatch.setattr(auto_intake, "_write_listener_status", lambda *_a, **_kw: None)

    cfg = {
        "market_data": {"provider": "fixture"},
        "accounts": ["lx"],
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "offline", "port": 11111}},
        },
    }
    source = {
        "id": "lx",
        "account": "lx",
        "host": "offline",
        "port": 11111,
        "account_mapping": {"1001": "lx"},
        "futu_account_ids": ["1001"],
        "state_path": tmp_path / "state.json",
        "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json",
        "inbox_path": tmp_path / "inbox.sqlite3",
        "backfill_checkpoint_path": tmp_path / "backfill.json",
        "reconnect_sec": 1,
        "backfill": {"enabled": False},
        "receipt": {"enabled": False},
        "combo_reconciliation_mode": "off",
        "settlement_observation": {"enabled": True, "poll_interval_sec": 0.01},
    }
    watchdog.start()
    try:
        with override_market_provider_for_test("fixture", quote_port=_LazyQuotePort()):
            rc = auto_intake._run_listener_source_loop(
                source=source,
                repo=repo,
                cfg=cfg,
                cfg_path=tmp_path / "config.json",
                runtime_root=tmp_path,
                runtime_root_source="test",
                intake_cfg={"mode": "apply", "enabled": True},
                apply_changes=True,
                receipt_callback=lambda _: {},
                process_lock=threading.RLock(),
                stop_event=stop,
            )
    finally:
        watchdog.cancel()

    assert not timed_out.is_set(), "listener loop hung"
    assert rc == 0
    assert len(attempt_results) == 3

    a1 = attempt_results[0]
    assert a1["events1"][0] == "before_first_provider_io"
    assert a1["events1"].index("before_first_provider_io") < a1["events1"].index("quote_open:fail_qot_login")
    assert a1["outcome1"].kind == "unknown_error"
    assert a1["outcome1"].error_class == "dependency_unavailable"
    assert a1["obs1"]["complete"] is False
    assert a1["obs1"]["source_receipts"]["history_deals"]["status"] == "complete"
    assert a1["obs1"]["source_receipts"]["history_orders"]["status"] == "complete"
    assert a1["obs1"]["source_receipts"]["fresh_positions"]["status"] == "complete"
    assert a1["obs1"]["source_receipts"]["trading_calendar"]["status"] == "incomplete"
    assert a1["obs1"]["source_receipts"]["trading_calendar"]["retcode"] == "dependency_unavailable"

    a2 = attempt_results[1]
    assert "quote_open:ok" in a2["events2"]
    assert "trading_calendar" in a2["events2"]
    assert a2["obs2"]["source_receipts"]["history_deals"]["status"] == "complete"
    assert a2["obs2"]["source_receipts"]["history_orders"]["status"] == "complete"
    assert a2["obs2"]["source_receipts"]["fresh_positions"]["status"] == "complete"
    assert a2["obs2"]["source_receipts"]["trading_calendar"]["status"] == "complete"
    assert a2["obs2"]["source_receipts"]["trading_calendar"]["retcode"] == 0

    assert attempt_results[2]["cancel_caught"] is True
    # Shutdown closes broker ports and lazily opened quote session exactly once
    assert close_counts == {"history": 1, "portfolio": 1, "quote_session": 1}


def test_finding06_rv_rejects_failed_calendar_and_mismatched_series_without_cache_pollution(
    tmp_path: Path,
) -> None:
    """Finding 06 R2: RV consumer rejects failed/stale/wrong-market calendars and source/code/autype-mismatched
    history series without polluting memory or disk caches, while still accepting valid empty next-year calendars.
    """
    from datetime import date, timedelta
    from src.application.short_vol_metrics import fetch_realized_volatility_snapshot

    # Build 300+ weekday daily closes ending 2026-12-31
    days: list[str] = []
    cur = date(2025, 1, 2)
    while cur <= date(2026, 12, 31):
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    valid_close_rows = tuple(
        {"code": "US.AAPL", "time_key": f"{d} 00:00:00", "close": 200.0 + (idx % 10) * 0.5}
        for idx, d in enumerate(days)
    )
    us_2026_rows = tuple({"time": d, "trade_date_type": "WHOLE"} for d in days)

    class _RVFixturePort:
        provider_name = "fixture"

        def __init__(
            self,
            *,
            next_year_receipt: TradingCalendarReceipt | None = None,
            current_year_receipt: TradingCalendarReceipt | None = None,
            series_source: str = "fixture",
            series_code: str = "US.AAPL",
            series_autype: str = "QFQ",
        ) -> None:
            self.next_year_receipt = next_year_receipt
            self.current_year_receipt = current_year_receipt
            self.series_source = series_source
            self.series_code = series_code
            self.series_autype = series_autype
            self.history_calls = 0

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "fixture"

        def get_trading_days(
            self, session: Any, *, market: str, start: str, end: str, **controls: Any,
        ) -> TradingCalendarReceipt:
            if str(start).startswith("2027-"):
                assert self.next_year_receipt is not None
                return self.next_year_receipt
            if self.current_year_receipt is not None:
                return self.current_year_receipt
            in_range = tuple(row for row in us_2026_rows if start <= row["time"] <= end)
            return TradingCalendarReceipt(
                source="fixture",
                market=market,
                start=start,
                end=end,
                coverage_complete=True,
                pagination_complete=True,
                page_count=1,
                retcode=0,
                rows=in_range,
            )

        def fetch_historical_closes(
            self, session: Any, *, code: str, start: str, end: str, adjusted: bool = True, **kwargs: Any,
        ) -> HistoricalCloseSeries:
            self.history_calls += 1
            in_range = tuple(row for row in valid_close_rows if start <= row["time_key"][:10] <= end)
            return HistoricalCloseSeries(
                source=self.series_source,
                code=self.series_code,
                autype=self.series_autype,
                rows=in_range,
                pagination_complete=True,
            )

    class _DummySession:
        def close(self) -> None:
            return None

    # 1. Exact R2 counterexample: failed next-year calendar (retcode=1, coverage_complete=False, rows=())
    failed_2027 = TradingCalendarReceipt(
        source="fixture",
        market="US",
        start="2027-01-01",
        end="2027-01-08",
        coverage_complete=False,
        pagination_complete=False,
        page_count=0,
        retcode=1,
        error_code="FAIL",
        rows=(),
    )
    facts_cache_1: dict[Any, Any] = {}
    res_fail_cal = fetch_realized_volatility_snapshot(
        _DummySession(),
        quote_port=_RVFixturePort(next_year_receipt=failed_2027),
        quote_session=_DummySession(),
        provider_source="fixture",
        underlier_code="US.AAPL",
        market="US",
        trading_day=date(2026, 12, 31),
        expirations=["2027-01-08"],
        base_dir=tmp_path / "case1",
        facts_cache=facts_cache_1,
    )
    assert res_fail_cal.status != "ok", res_fail_cal
    assert not (tmp_path / "case1" / "output_shared" / "cache").exists()

    # 2. Stale / wrong-market HK calendar returned for US MUST NOT be written into US facts_cache
    poisoned_hk_cal = TradingCalendarReceipt(
        source="fixture",
        market="HK",
        start="2025-10-01",
        end="2026-12-31",
        coverage_complete=True,
        pagination_complete=True,
        page_count=1,
        retcode=0,
        stale=True,
        rows=us_2026_rows,
    )
    facts_cache_2: dict[Any, Any] = {}
    res_poison_cal = fetch_realized_volatility_snapshot(
        _DummySession(),
        quote_port=_RVFixturePort(
            current_year_receipt=poisoned_hk_cal,
            next_year_receipt=TradingCalendarReceipt(
                source="fixture", market="US", start="2027-01-01", end="2027-01-08",
                coverage_complete=True, pagination_complete=True, page_count=1, retcode=0, rows=(),
            ),
        ),
        quote_session=_DummySession(),
        provider_source="fixture",
        underlier_code="US.AAPL",
        market="US",
        trading_day=date(2026, 12, 31),
        expirations=["2027-01-08"],
        base_dir=tmp_path / "case2",
        facts_cache=facts_cache_2,
    )
    assert res_poison_cal.status != "ok", res_poison_cal
    assert not any(
        isinstance(k, tuple) and "calendar" in str(k).lower()
        for k in facts_cache_2
    ), facts_cache_2
    assert not facts_cache_2.get("calendar:fixture")

    # 3. Single-variable mismatched historical series DTOs (source, code, autype) MUST fail closed & zero cache write
    valid_empty_2027 = TradingCalendarReceipt(
        source="fixture",
        market="US",
        start="2027-01-01",
        end="2027-01-08",
        coverage_complete=True,
        pagination_complete=True,
        page_count=1,
        retcode=0,
        rows=(),
    )
    for label, overrides in (
        ("bad_source", {"series_source": "other"}),
        ("bad_code", {"series_code": "US.FOO"}),
        ("bad_autype", {"series_autype": "NONE"}),
    ):
        fc: dict[Any, Any] = {}
        case_dir = tmp_path / label
        res_bad_series = fetch_realized_volatility_snapshot(
            _DummySession(),
            quote_port=_RVFixturePort(next_year_receipt=valid_empty_2027, **overrides),
            quote_session=_DummySession(),
            provider_source="fixture",
            underlier_code="US.AAPL",
            market="US",
            trading_day=date(2026, 12, 31),
            expirations=["2027-01-08"],
            base_dir=case_dir,
            facts_cache=fc,
        )
        assert res_bad_series.status != "ok", f"{label}: {res_bad_series}"
        assert not fc.get("history:fixture"), fc
        assert list(case_dir.rglob("*.json")) == [], f"{label} wrote disk cache"

    # 4. Positive control: valid empty next-year calendar + matching QFQ series succeeds, and warm cache avoids re-fetch
    fc_ok: dict[Any, Any] = {}
    ok_port = _RVFixturePort(next_year_receipt=valid_empty_2027)
    ok_dir = tmp_path / "ok_case"
    res_ok = fetch_realized_volatility_snapshot(
        _DummySession(),
        quote_port=ok_port,
        quote_session=_DummySession(),
        provider_source="fixture",
        underlier_code="US.AAPL",
        market="US",
        trading_day=date(2026, 12, 31),
        expirations=["2027-01-08"],
        base_dir=ok_dir,
        facts_cache=fc_ok,
    )
    assert res_ok.status == "ok", res_ok
    assert ok_port.history_calls == 1
    res_warm = fetch_realized_volatility_snapshot(
        _DummySession(),
        quote_port=ok_port,
        quote_session=_DummySession(),
        provider_source="fixture",
        underlier_code="US.AAPL",
        market="US",
        trading_day=date(2026, 12, 31),
        expirations=["2027-01-08"],
        base_dir=ok_dir,
        facts_cache=fc_ok,
    )
    assert res_warm.status == "ok"
    assert ok_port.history_calls == 1


def test_finding10a_performance_fail_closed_on_conflict_and_known_market_code_option_quote_only() -> None:
    """Finding 10a R2: performance collection refuses conflicted/non-ok routes with zero open_session calls,
    and quote-only provider supports known market_code option positions without OptionChainPort.
    """
    from decimal import Decimal
    from domain.domain.performance.models import OptionInstrumentKey, OptionValuationPosition, StockInstrumentKey
    from src.application.performance import evidence_collection as ec

    open_calls: list[Any] = []

    class _ConflictPort:
        def __init__(self, provider_name: str, status: str = "conflict") -> None:
            self.provider_name = provider_name
            self._status = status

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return self.provider_name

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            return MarketQuoteRoute(
                provider=self.provider_name,
                source=self.provider_name,
                status=self._status,  # type: ignore[arg-type]
                errors=("conflicting endpoints",),
            )

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            open_calls.append(route)
            raise AssertionError("open_session must not be called when route is not ok")

    known_opt = OptionValuationPosition(
        lot_id="pos-known",
        account="lx",
        broker="futu",
        instrument=OptionInstrumentKey(
            symbol="NVDA",
            option_type="put",
            strike=Decimal("120"),
            expiration_ymd="2026-08-21",
            currency="USD",
            multiplier=Decimal("100"),
        ),
        position_side="short",
        contracts_open=1,
        open_price=Decimal("3.00"),
        open_fee_remaining=Decimal("1.00"),
        open_fee_quality="actual",
        opened_at_ms=1_784_000_000_000,
        market_code="US.NVDA260821P120000",
    )
    unresolved_opt = OptionValuationPosition(
        lot_id="pos-unres",
        account="lx",
        broker="futu",
        instrument=OptionInstrumentKey(
            symbol="NVDA",
            option_type="put",
            strike=Decimal("115"),
            expiration_ymd="2026-08-21",
            currency="USD",
            multiplier=Decimal("100"),
        ),
        position_side="short",
        contracts_open=1,
        open_price=Decimal("2.00"),
        open_fee_remaining=Decimal("1.00"),
        open_fee_quality="actual",
        opened_at_ms=1_784_000_000_000,
        market_code=None,
    )
    stock = StockInstrumentKey(symbol="NVDA", currency="USD")

    # 1. Non-OpenD conflict AND OpenD conflict MUST fail closed with ZERO open_session calls & emit diagnostics
    for prov_name, status in (("fixture", "conflict"), ("fixture", "missing"), ("opend", "conflict")):
        open_calls.clear()
        with override_market_provider_for_test(prov_name, quote_port=_ConflictPort(prov_name, status=status)):
            ev = ec.collect_current_performance_evidence(
                period_status="partial_current",
                refresh_quotes=True,
                option_positions=(known_opt, unresolved_opt),
                stock_instruments=(stock,),
                now_ms=1_784_905_200_000,
                capture_clock_ms=lambda: 1_784_905_200_000,
                cfg={"market_data": {"provider": prov_name}, "symbols": [{"symbol": "NVDA"}]},
                fx_payload_fetcher=lambda: None,
            )
            assert open_calls == [], f"{prov_name}/{status} unexpectedly opened session: {open_calls}"
            assert ev.valuation_marks == ()
            assert len(ev.diagnostics) >= 2

    # 2. Known market_code option position succeeds under quote-only provider (NO OptionChainPort registered)
    snap_closed: list[bool] = []

    class _KnownOptQuoteOnlyPort:
        provider_name = "quote_only_opt"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "quote_only_opt"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="quote_only_opt", source="quote_only_opt", status="ok", route_key="r-opt")

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            class _S:
                def close(self) -> None:
                    snap_closed.append(True)
            return _S()

        def fetch_option_snapshots(
            self, session: MarketQuoteSession, option_codes: Sequence[str], **options: Any,
        ) -> OptionSnapshotBatch:
            return OptionSnapshotBatch(
                source="quote_only_opt",
                snap_map={
                    "US.NVDA260821P120000": {
                        "code": "US.NVDA260821P120000",
                        "bid_price": 2.40,
                        "ask_price": 2.60,
                        "last_price": 2.50,
                        "update_time": "2026-07-24 11:00:00",
                        "quote_source": "quote_only_opt_snapshot",
                    }
                },
                requested_codes=frozenset(option_codes),
                returned_codes=frozenset({"US.NVDA260821P120000"}),
                missing_codes=frozenset(),
                unexpected_codes=frozenset(),
                complete=True,
                observed_at_utc="2026-07-24T15:00:00Z",
            )

    with override_market_provider_for_test("quote_only_opt", quote_port=_KnownOptQuoteOnlyPort()):
        ev_opt = ec.collect_current_performance_evidence(
            period_status="partial_current",
            refresh_quotes=True,
            option_positions=(known_opt,),
            stock_instruments=(),
            now_ms=1_784_905_200_000,
            capture_clock_ms=lambda: 1_784_905_200_000,
            cfg={"market_data": {"provider": "quote_only_opt"}, "symbols": [{"symbol": "NVDA"}]},
            fx_payload_fetcher=lambda: None,
        )
        assert len(ev_opt.valuation_marks) == 1
        assert ev_opt.valuation_marks[0].source == "realtime_snapshot"
        assert snap_closed == [True]


def test_finding10b_prefetch_dual_addressless_routes_isolation_and_session_release(tmp_path: Path) -> None:
    """Finding 10b R2: prefetch prefill, ProviderQuoteSessionPool, and fetch_symbol_with_provider
    resolve and preserve distinct address-less routes, isolate sessions, and close sessions on exit/error.
    """
    from datetime import datetime, timezone
    from src.application.multi_tick import required_data_prefetch as rdp
    from src.application.opening_quote_evidence import normalize_underlier_observation
    from src.ports.option_chain import OptionChainResult, SymbolOptionChainRequest

    resolve_calls: list[str | None] = []
    opened_sessions: list[Any] = []
    obs_requests: list[tuple[str | None, list[str]]] = []
    fetched_chain_routes: list[str | None] = []

    class _DualRouteSession:
        def __init__(self, route_key: str | None) -> None:
            self.route_key = route_key
            self.close_count = 0

        def close(self) -> None:
            self.close_count += 1

    class _StrictDualRouteQuotePort:
        provider_name = "strict_dual"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "strict_dual"

        def resolve_route(
            self,
            config: Mapping[str, Any],
            *,
            market: str | None = None,
            symbol: str | None = None,
            config_key: str | None = None,
        ) -> MarketQuoteRoute:
            resolve_calls.append(symbol)
            sym = str(symbol or "").strip().upper()
            if sym == "BAD":
                return MarketQuoteRoute(
                    provider="strict_dual", source="strict_dual", status="conflict", errors=("bad route",),
                )
            rkey = f"r-{sym.lower()}" if sym else "r-default"
            return MarketQuoteRoute(
                provider="strict_dual",
                source="strict_dual",
                status="ok",
                route_key=rkey,
                opaque_binding={},
            )

        def open_session(
            self,
            route: MarketQuoteRoute | None = None,
            *,
            config: Mapping[str, Any] | None = None,
            pool: Any | None = None,
            chain_cache: bool = True,
            deadline: float | None = None,
            cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            sess = _DualRouteSession(route.route_key if route is not None else None)
            opened_sessions.append(sess)
            return sess

        def get_underlier_observations(
            self,
            session: MarketQuoteSession,
            codes: Sequence[str],
            *,
            market: str,
            **options: Any,
        ) -> Mapping[str, Any]:
            rkey = getattr(session, "route_key", None)
            obs_requests.append((rkey, list(codes)))
            prices = {"r-nvda": 111.0, "r-aapl": 222.0}
            now = datetime(2026, 7, 24, 15, 0, tzinfo=timezone.utc)
            out: dict[str, Any] = {}
            for code in codes:
                out[code] = normalize_underlier_observation(
                    code=code,
                    market=market,
                    snapshot_row={
                        "code": code,
                        "last_price": prices[str(rkey)],
                        "update_time": "2026-07-24 11:00:00",
                        "sec_status": "NORMAL",
                        "suspension": False,
                    },
                    market_state_row={"code": code, "market_state": "MORNING"},
                    now_utc=now,
                )
            return out

    class _StrictDualRouteChainPort:
        provider_name = "strict_dual"

        def fetch_symbol_chain(self, request: SymbolOptionChainRequest, **kwargs: Any) -> Mapping[str, Any]:
            fetched_chain_routes.append(request.route.route_key if request.route is not None else None)
            return {
                "symbol": request.symbol,
                "route_key": request.route.route_key if request.route is not None else None,
                "meta": {"status": "ok"},
            }

        def fetch_option_chains(self, query: Any, *, session: Any) -> OptionChainResult:
            fetched_chain_routes.append(query.route.route_key if query.route is not None else None)
            return OptionChainResult(
                source="strict_dual",
                rows=(),
                status="ok",
                source_outcome="success_empty",
            )

    quote_port = _StrictDualRouteQuotePort()
    chain_port = _StrictDualRouteChainPort()

    with override_market_provider_for_test("strict_dual", quote_port=quote_port, option_chain_port=chain_port):
        # 1. _prefill_spot_observation_cache MUST call resolve_route, open TWO separate sessions,
        #    never merge NVDA and AAPL into one session, return distinct spots, and close BOTH sessions.
        spot_cache: dict[tuple[Any, ...], Any] = {}
        symbol_cfgs = [
            {"symbol": "NVDA", "sell_put": {"enabled": True}},
            {"symbol": "AAPL", "sell_put": {"enabled": True}},
        ]
        identities, failed = rdp._prefill_spot_observation_cache(
            symbol_cfgs=symbol_cfgs,
            base=tmp_path,
            opend_fetch_cfg={},
            snapshot_batch_size=10,
            spot_observation_cache=spot_cache,
            market_data_provider="strict_dual",
        )
        assert failed == set()
        assert sorted(resolve_calls) == ["AAPL", "NVDA"]
        assert len(opened_sessions) == 2
        assert {s.route_key for s in opened_sessions} == {"r-nvda", "r-aapl"}
        assert sorted(obs_requests) == [("r-aapl", ["US.AAPL"]), ("r-nvda", ["US.NVDA"])]
        assert all(s.close_count == 1 for s in opened_sessions)
        nvda_id = next(v for v in identities.values() if v.symbol == "NVDA")
        aapl_id = next(v for v in identities.values() if v.symbol == "AAPL")
        assert nvda_id.binding_key != aapl_id.binding_key
        assert spot_cache[nvda_id.cache_key].last_price == 111.0
        assert spot_cache[aapl_id.cache_key].last_price == 222.0

        # 2. ProviderQuoteSessionPool isolates non-OpenD sessions by route and closes ALL on exception exit
        opened_sessions.clear()
        pool = provider_admission.open_quote_session_pool(provider="strict_dual")
        try:
            s_nvda_1 = pool.open_session(quote_port, nvda_id.route, chain_cache=True)
            s_nvda_2 = pool.open_session(quote_port, nvda_id.route, chain_cache=True)
            s_aapl = pool.open_session(quote_port, aapl_id.route, chain_cache=True)
            assert s_nvda_1 is s_nvda_2
            assert s_nvda_1 is not s_aapl
            assert len(opened_sessions) == 2
            raise RuntimeError("simulated worker abort")
        except RuntimeError:
            pass
        finally:
            pool.close_registered()
        assert all(s.close_count == 1 for s in opened_sessions)

        # 3. fetch_symbol_with_provider resolves & preserves real route_key (never keyless), and fails closed on conflict
        res_nvda = provider_admission.fetch_symbol_with_provider("NVDA", market_data_provider="strict_dual")
        res_aapl = provider_admission.fetch_symbol_with_provider("AAPL", market_data_provider="strict_dual")
        assert res_nvda["route_key"] == "r-nvda"
        assert res_aapl["route_key"] == "r-aapl"
        assert fetched_chain_routes == ["r-nvda", "r-aapl"]
        with pytest.raises(PortRouteUnavailableError):
            provider_admission.fetch_symbol_with_provider("BAD", market_data_provider="strict_dual")

        # 4. Standalone _fetch_one_inprocess for non-OpenD resolves real route, passes neutral session, and closes on exit
        opened_sessions.clear()
        fetched_chain_routes.clear()
        standalone_res = rdp._fetch_one_inprocess(
            {"symbol": "NVDA"},
            base=tmp_path,
            shared_required=tmp_path / "required_data",
            opend_fetch_cfg={
                "option_chain": {"max_wait_sec": 5.0, "window_sec": 1.0, "max_calls": 10},
                "market_snapshot": {"max_wait_sec": 5.0, "window_sec": 1.0, "max_calls": 10},
                "option_expiration": {"max_wait_sec": 5.0, "window_sec": 1.0, "max_calls": 10},
                "history_kline": {"max_wait_sec": 5.0, "window_sec": 1.0, "max_calls": 10},
            },
            batch_cfg=SimpleNamespace(
                market_snapshot=10,
                market_snapshot_fallback_max_codes=10,
                market_snapshot_fallback_batch_size=5,
            ),
            market_data_provider="strict_dual",
        )
        assert len(opened_sessions) == 1
        assert opened_sessions[0].route_key == "r-nvda"
        assert opened_sessions[0].close_count == 1
        assert fetched_chain_routes == ["r-nvda"]
        assert standalone_res["symbol"] == "NVDA"


def test_finding13_trading_day_guard_rejects_out_of_range_stale_wrong_market_and_scheduler_does_not_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 13 R2: trading-day guard rejects out-of-range rows, wrong market/start/end, stale/fallback_cache,
    error fields, and conflicting rows as None (unknown) so scheduler never falsely skips the market.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from domain.domain.multi_tick import reduce_trading_day_guard
    from src.application import multi_account_tick as mat

    fixed_utc = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
    expected_us_day = fixed_utc.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    assert expected_us_day == "2026-12-30"

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc.replace(tzinfo=None)

    monkeypatch.setattr(mat, "datetime", _FixedDatetime)

    seen_queries: list[tuple[str, str, str]] = []
    next_receipt: dict[str, TradingCalendarReceipt] = {}

    class _S:
        def close(self) -> None:
            return None

    class _GuardPort:
        provider_name = "fixture"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "fixture"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="fixture", source="fixture", status="ok", route_key="r-guard")

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            return _S()

        def get_trading_days(
            self, session: MarketQuoteSession, *, market: str, start: str, end: str, **controls: Any,
        ) -> TradingCalendarReceipt:
            seen_queries.append((market, start, end))
            return next_receipt["val"]

    invalid_cases = {
        "prev_day_whole_row": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=({"time": "2026-12-29", "trade_date_type": "WHOLE"},),
        ),
        "wrong_market": TradingCalendarReceipt(
            source="fixture", market="HK", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=(),
        ),
        "wrong_start_end": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-29", end="2026-12-29",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=(),
        ),
        "stale_empty": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            stale=True, rows=(),
        ),
        "fallback_cache_empty": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            fallback_cache=True, rows=(),
        ),
        "error_code_present": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            error_code="PARTIAL", rows=(),
        ),
        "conflicting_duplicate_rows": TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=(
                {"time": "2026-12-30", "trade_date_type": "WHOLE"},
                {"time": "2026-12-30", "trade_date_type": "NO_TRADING"},
            ),
        ),
    }

    cfg = {"market_data": {"provider": "fixture"}}
    with override_market_provider_for_test("fixture", quote_port=_GuardPort()):
        for name, receipt in invalid_cases.items():
            next_receipt["val"] = receipt
            is_trading, mkt = mat._is_trading_day_guard_for_market(cfg, market="US")
            assert (is_trading, mkt) == (None, "US"), f"{name} returned {(is_trading, mkt)}"
            decision = reduce_trading_day_guard(
                markets_to_run=["US"],
                guard_results=[{"market": mkt, "is_trading_day": is_trading}],
            )
            assert decision["should_skip"] is False and decision["markets_to_run"] == ["US"], f"{name}: {decision}"

        # Proven valid empty same-day receipt -> (False, "US") -> scheduler skips US
        next_receipt["val"] = TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=(),
        )
        is_trading_closed, mkt_closed = mat._is_trading_day_guard_for_market(cfg, market="US")
        assert (is_trading_closed, mkt_closed) == (False, "US")
        decision_closed = reduce_trading_day_guard(
            markets_to_run=["US"],
            guard_results=[{"market": mkt_closed, "is_trading_day": is_trading_closed}],
        )
        assert decision_closed["should_skip"] is True and decision_closed["markets_to_run"] == []

        # Proven valid MORNING half-day -> (True, "US")
        next_receipt["val"] = TradingCalendarReceipt(
            source="fixture", market="US", start="2026-12-30", end="2026-12-30",
            coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            rows=({"time": "2026-12-30", "trade_date_type": "MORNING"},),
        )
        assert mat._is_trading_day_guard_for_market(cfg, market="US") == (True, "US")

    # Verify every query sent the exact market-local trading date
    assert all(q == ("US", "2026-12-30", "2026-12-30") for q in seen_queries), seen_queries


def test_finding04a_auto_intake_old_case_rebind_on_due_without_new_deals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 04a R3: old needs_review case without timing_policy recovers on due pass with zero new deals,
    via the same lazy quote_session_opener; zero quote opens when no case needs rebinding.
    """
    from datetime import datetime, timezone
    from domain.domain.ledger import ContractKey, TradeEvent
    from src.application.ledger.api import discover_expired_lifecycle_cases
    from src.application.ledger.writer import persist_trade_event_object
    from src.application.trades import auto_intake, lifecycle_runtime
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    open_ms = int(datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc).timestamp() * 1000)
    close_ms = int(datetime(2026, 8, 22, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="open-nvda-04a",
            event_type="open",
            event_time_ms=open_ms,
            contract_key=ContractKey.from_values(
                broker="富途",
                account="lx",
                underlying_symbol="NVDA",
                option_type="put",
                strike="100",
                expiration_ymd="2026-08-21",
            ),
            contracts=1,
            price="2.5",
            multiplier=100,
            currency="USD",
            source="futu",
            lot_id="lot-nvda-04a",
            raw_payload={"side": "sell", "futu_account_id": "1001"},
        ),
    )
    discover_expired_lifecycle_cases(
        repo, account="lx", observed_at_ms=close_ms, apply_changes=True
    )
    case = repo.list_trade_lifecycle_cases(account="lx")[0]
    case_id = str(case["case_id"])

    # Leave old case in needs_review with pending_contract_metadata and no timing_policy
    class _InitialFailGateway:
        def get_trading_days_with_receipt(self, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("initial quote outage")

    initial_fail = lifecycle_runtime.ensure_lifecycle_timing_after_intake(
        repo,
        payload={"code": "US.NVDA260821P100000"},
        result={"diagnostics": {"lifecycle_adoption": {"lifecycle_case": case}}},
        quote_gateway=_InitialFailGateway(),
        now_ms=close_ms,
        apply_changes=True,
    )
    assert initial_fail is not None and initial_fail["status"] == "needs_review"
    assert repo.get_trade_lifecycle_timing_policy(case_id) is None

    events: list[str] = []
    close_counts = {"history": 0, "portfolio": 0, "quote_session": 0}
    quote_mode = {"mode": "fail"}

    class _HistoryPort:
        broker_id = "futu"

        def fetch_history_deals_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            events.append("history_deals")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def fetch_history_orders_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            events.append("history_orders")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def close(self) -> None:
            close_counts["history"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _PortfolioPort:
        broker_id = "futu"

        def fetch_fresh_positions_receipt(
            self, *, physical_account_id: str, environment: str, refresh_cache: bool = True,
        ) -> dict[str, Any]:
            events.append("fresh_positions")
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def close(self) -> None:
            close_counts["portfolio"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _QuoteSession:
        def close(self) -> None:
            close_counts["quote_session"] += 1

        def release_idle(self, *, idle_before: float) -> None:
            return None

    class _LazyRebindQuotePort:
        provider_name = "fixture"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "fixture"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            return MarketQuoteRoute(provider="fixture", source="fixture", status="ok", route_key="r-04a")

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            events.append(f"quote_open:{quote_mode['mode']}")
            if quote_mode["mode"] == "fail":
                raise RuntimeError("qot_logined=False")
            return _QuoteSession()

        def get_trading_days(
            self, session: MarketQuoteSession, *, market: str, start: str, end: str, **controls: Any,
        ) -> TradingCalendarReceipt:
            events.append("trading_calendar")
            return TradingCalendarReceipt(
                source="fixture",
                market=market,
                start=start,
                end=end,
                rows=(
                    {"time": "2026-08-20", "trade_date_type": "WHOLE"},
                    {"time": "2026-08-21", "trade_date_type": "WHOLE"},
                    {"time": "2026-08-24", "trade_date_type": "WHOLE"},
                    {"time": "2026-08-25", "trade_date_type": "WHOLE"},
                ),
                coverage_complete=True,
                pagination_complete=True,
                page_count=1,
                retcode=0,
            )

    class _PushAdapter:
        broker_id = "futu"

        def start(self, *, cancel_event=None, on_wait=None) -> None:
            return None

        def check_health(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeHistoryClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            return None

    # Drive two real due-reconciliation rounds inside real _run_listener_source_loop with ZERO new deals
    real_reconcile = auto_intake.reconcile_due_lifecycle_cases_for_source
    round_state = {"count": 0}
    stop = threading.Event()
    timed_out = threading.Event()
    watchdog = threading.Timer(5.0, lambda: (timed_out.set(), stop.set()))
    watchdog.daemon = True

    monotonic_box = {"t": 100.0}
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: monotonic_box["t"])
    monkeypatch.setattr(auto_intake.time, "time", lambda: (close_ms + 300_000) / 1000.0)

    def _wrapped_reconcile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        round_state["count"] += 1
        if round_state["count"] == 1:
            # Startup/factory must NOT have opened quote session yet before due pass
            assert not any(e.startswith("quote_open:") for e in events), events
            res1 = real_reconcile(*args, **kwargs)
            # Round 1 failed to open quote -> metadata preserved, still needs_review, no timing_policy
            assert repo.get_trade_lifecycle_timing_policy(case_id) is None
            stored1 = repo.get_trade_lifecycle_case(case_id)
            assert stored1 is not None
            assert stored1["status"] == "needs_review"
            assert stored1["derived_summary"]["pending_contract_metadata"]["market"] == "US"
            # Switch quote port to healthy and advance monotonic clock by 65s for round 2
            quote_mode["mode"] = "ok"
            monotonic_box["t"] += 65.0
            return res1
        res2 = real_reconcile(*args, **kwargs)
        stop.set()
        return res2

    monkeypatch.setattr(auto_intake, "open_broker_settlement_ports", lambda *_a, **_kw: (_HistoryPort(), _PortfolioPort()))
    monkeypatch.setattr(auto_intake, "open_broker_trade_push_port", lambda *_a, **_kw: _PushAdapter())
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", _FakeHistoryClient)
    monkeypatch.setattr(auto_intake, "reconcile_due_lifecycle_cases_for_source", _wrapped_reconcile)
    monkeypatch.setattr(auto_intake, "append_lifecycle_attempt_checkpoint_seal", lambda *_a, **_kw: None)
    monkeypatch.setattr(auto_intake, "_write_listener_status", lambda *_a, **_kw: None)

    cfg = {
        "market_data": {"provider": "fixture"},
        "accounts": ["lx"],
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "offline", "port": 11111}},
        },
    }
    source = {
        "id": "lx",
        "account": "lx",
        "host": "offline",
        "port": 11111,
        "account_mapping": {"1001": "lx"},
        "futu_account_ids": ["1001"],
        "state_path": tmp_path / "state.json",
        "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json",
        "inbox_path": tmp_path / "inbox.sqlite3",
        "backfill_checkpoint_path": tmp_path / "backfill.json",
        "reconnect_sec": 1,
        "backfill": {"enabled": False},
        "receipt": {"enabled": False},
        "combo_reconciliation_mode": "off",
        "settlement_observation": {"enabled": True, "poll_interval_sec": 0.01},
    }
    watchdog.start()
    try:
        with override_market_provider_for_test("fixture", quote_port=_LazyRebindQuotePort()):
            rc = auto_intake._run_listener_source_loop(
                source=source,
                repo=repo,
                cfg=cfg,
                cfg_path=tmp_path / "config.json",
                runtime_root=tmp_path,
                runtime_root_source="test",
                intake_cfg={"mode": "apply", "enabled": True},
                apply_changes=True,
                receipt_callback=lambda _: {},
                process_lock=threading.RLock(),
                stop_event=stop,
            )
    finally:
        watchdog.cancel()

    assert not timed_out.is_set(), "listener loop hung"
    assert rc == 0
    assert round_state["count"] == 2
    assert events.count("quote_open:fail") == 1, events
    assert events.count("quote_open:ok") == 1, events
    assert repo.get_trade_lifecycle_timing_policy(case_id) is not None
    recovered = repo.get_trade_lifecycle_case(case_id)
    assert recovered is not None
    assert recovered["status"] == "waiting_settlement_evidence"
    assert "lifecycle_timing_policy_unavailable" not in (
        recovered["derived_summary"].get("lifecycle_reason_codes") or []
    )
    assert recovered["derived_summary"].get("pending_contract_metadata") is None
    assert close_counts == {"history": 1, "portfolio": 1, "quote_session": 1}

    # Control 2: ZERO quote_open calls when no case needs timing rebinding (empty repo and already-bound case)
    empty_repo = SQLiteOptionPositionsRepository(tmp_path / "empty_ledger.sqlite3")
    open_calls_noop: list[str] = []

    def _forbidden_open() -> Any:
        open_calls_noop.append("opened")
        raise AssertionError("quote_session_opener must not be called when no case needs rebinding")

    seals_noop: list[dict[str, Any]] = []
    lifecycle_runtime.reconcile_due_lifecycle_cases_for_source(
        empty_repo,
        source={**source, "inbox_path": tmp_path / "inbox_noop.sqlite3"},
        quote_port=_LazyRebindQuotePort(),
        quote_session=None,
        quote_session_opener=_forbidden_open,
        now_ms=close_ms + 400_000,
        apply_changes=True,
        settlement_collector_factory=lambda: lifecycle_runtime.build_settlement_observation_collector(
            repo=empty_repo,
            trade_history_port=_HistoryPort(),
            portfolio_port=_PortfolioPort(),
            quote_port=_LazyRebindQuotePort(),
            quote_session=None,
            quote_session_opener=_forbidden_open,
            futu_account_ids=["1001"],
            trd_env="REAL",
            now_ms_fn=lambda: close_ms + 400_000,
            source_id="lx",
        ),
        seal_sink=seals_noop.append,
    )
    assert open_calls_noop == []


def test_finding04b_settlement_control_exceptions_propagate_and_release_leases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 04b R3: concurrent.futures.CancelledError, asyncio.CancelledError, and FetchControlTimeout
    propagate unchanged from build_settlement_observation_collector.collect_outcome and
    reconcile_due_lifecycle_cases_for_source while releasing leases, whereas ordinary provider
    TimeoutError / RuntimeError become business retryable/unknown outcomes.
    """
    import asyncio
    import concurrent.futures
    from src.application.trades import lifecycle_runtime, settlement_observation
    from src.infrastructure.fetch_control import FetchControlTimeout
    from tests.test_settlement_observation import _repo_with_pending_case, lifecycle_case_read_model

    class _HistoryPort:
        broker_id = "futu"

        def fetch_history_deals_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

        def fetch_history_orders_receipt(self, *, physical_account_id: str, environment: str, start: str, end: str) -> dict[str, Any]:
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

    class _PortfolioPort:
        broker_id = "futu"

        def fetch_fresh_positions_receipt(
            self, *, physical_account_id: str, environment: str, refresh_cache: bool = True,
        ) -> dict[str, Any]:
            return {"retcode": 0, "rows": [], "coverage_complete": True, "pagination_complete": True, "page_count": 1}

    class _QuotePort:
        provider_name = "fixture"

        def get_trading_days(self, session: Any, *, market: str, start: str, end: str, **kw: Any) -> TradingCalendarReceipt:
            return TradingCalendarReceipt(
                source="fixture", market=market, start=start, end=end,
                rows=(), coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
            )

    # 1. Direct build_settlement_observation_collector.collect_outcome: all 3 control exceptions MUST propagate
    repo_dir, lifecycle_case, policy, _anchor_ms = _repo_with_pending_case(tmp_path / "direct")
    now_ms = int(policy["settlement_deadline_ms"]) + 1000
    read_model = lifecycle_case_read_model(repo_dir, case_id=str(lifecycle_case["case_id"]), now_ms=now_ms)

    for exc_cls in (
        concurrent.futures.CancelledError,
        asyncio.CancelledError,
        FetchControlTimeout,
    ):
        def _raise_control(cls: type[BaseException] = exc_cls) -> Any:
            raise cls("caller cancelled or deadline reached")

        collector = settlement_observation.build_settlement_observation_collector(
            repo=repo_dir,
            trade_history_port=_HistoryPort(),
            portfolio_port=_PortfolioPort(),
            quote_port=_QuotePort(),
            quote_session=None,
            quote_session_opener=_raise_control,
            futu_account_ids=["1001"],
            trd_env="REAL",
            now_ms_fn=lambda: now_ms,
            source_id="lx",
        )
        with pytest.raises(exc_cls):
            collector.collect_outcome(lifecycle_case, read_model)

    # 2. Ordinary provider TimeoutError & RuntimeError MUST NOT propagate; preserve 3 broker receipts & classify
    for exc_obj, expected_kind, expected_err_class in (
        (TimeoutError("OpenD quote connect timed out"), "retryable_error", "timeout"),
        (RuntimeError("qot_logined=False"), "unknown_error", "dependency_unavailable"),
    ):
        def _raise_provider(e: Exception = exc_obj) -> Any:
            raise e

        collector = settlement_observation.build_settlement_observation_collector(
            repo=repo_dir,
            trade_history_port=_HistoryPort(),
            portfolio_port=_PortfolioPort(),
            quote_port=_QuotePort(),
            quote_session=None,
            quote_session_opener=_raise_provider,
            futu_account_ids=["1001"],
            trd_env="REAL",
            now_ms_fn=lambda: now_ms,
            source_id="lx",
        )
        outcome = collector.collect_outcome(lifecycle_case, read_model)
        assert outcome.kind == expected_kind, (exc_obj, outcome)
        assert outcome.error_class == expected_err_class, (exc_obj, outcome)
        obs = collector(lifecycle_case, read_model)
        assert obs["source_receipts"]["history_deals"]["status"] == "complete"
        assert obs["source_receipts"]["history_orders"]["status"] == "complete"
        assert obs["source_receipts"]["fresh_positions"]["status"] == "complete"
        assert obs["source_receipts"]["trading_calendar"]["status"] == "incomplete"

    # 3. Caller side (reconcile_due_lifecycle_cases_for_source): control exceptions propagate AND stop/close leases
    #    without recording a business retry backoff.
    orig_guard_stop = lifecycle_runtime._SettlementClaimLeaseGuard.stop
    orig_batch_close = lifecycle_runtime._SettlementProviderBatchLease.close
    lease_events: list[str] = []

    def _tracked_guard_stop(self: Any) -> Any:
        lease_events.append("guard_stop")
        return orig_guard_stop(self)

    def _tracked_batch_close(self: Any) -> Any:
        lease_events.append("batch_close")
        return orig_batch_close(self)

    monkeypatch.setattr(lifecycle_runtime._SettlementClaimLeaseGuard, "stop", _tracked_guard_stop)
    monkeypatch.setattr(lifecycle_runtime._SettlementProviderBatchLease, "close", _tracked_batch_close)

    for idx, exc_cls in enumerate((
        concurrent.futures.CancelledError,
        asyncio.CancelledError,
        FetchControlTimeout,
    )):
        lease_events.clear()
        case_dir = tmp_path / f"caller_{idx}"
        repo_c, case_c, policy_c, _ = _repo_with_pending_case(case_dir)
        due_ms = int(policy_c["settlement_deadline_ms"]) + 1000
        inbox_path = case_dir / "inbox.sqlite3"
        source = {
            "id": "lx",
            "account": "lx",
            "futu_account_ids": ["1001"],
            "inbox_path": inbox_path,
            "settlement_observation": {"enabled": True},
        }

        def _raise_in_caller(cls: type[BaseException] = exc_cls) -> Any:
            raise cls("caller control signal")

        collector_c = settlement_observation.build_settlement_observation_collector(
            repo=repo_c,
            trade_history_port=_HistoryPort(),
            portfolio_port=_PortfolioPort(),
            quote_port=_QuotePort(),
            quote_session=None,
            quote_session_opener=_raise_in_caller,
            futu_account_ids=["1001"],
            trd_env="REAL",
            now_ms_fn=lambda: due_ms,
            source_id="lx",
        )
        with pytest.raises(exc_cls):
            lifecycle_runtime.reconcile_due_lifecycle_cases_for_source(
                repo_c,
                source=source,
                now_ms=due_ms,
                apply_changes=True,
                settlement_collector=collector_c,
                seal_sink=lambda _payload: None,
            )
        assert "guard_stop" in lease_events, (exc_cls, lease_events)
        assert "batch_close" in lease_events, (exc_cls, lease_events)
        # Control exception MUST NOT be turned into a business retry backoff
        from src.application.trades.inbox import list_settlement_attempt_states

        states = list_settlement_attempt_states(
            inbox_path, source_id="lx", account="lx", case_ids=(str(case_c["case_id"]),),
        )
        state = states.get(str(case_c["case_id"])) or {}
        assert state.get("outcome_kind") not in {"unknown_error", "retryable_error"}, (exc_cls, state)
        assert state.get("next_attempt_at_ms") is None, (exc_cls, state)


def test_finding06_rv_calendar_validates_before_commit_shared_and_unshared(
    tmp_path: Path,
) -> None:
    """Finding 06 R3: RV memory cache (both unshared and shared_calendar) commits coverage only after
    full semantic validation (including trade_date_type and next-year conflict), protects existing
    coverage on rejected increments, re-queries after bad->good recovery, handles legal empty
    next-year calendars, cold/warm history, and allows MORNING + AFTERNOON on the same day.
    """
    from datetime import date, timedelta
    from src.application.short_vol_metrics import fetch_realized_volatility_snapshot

    days_2025_2026: list[str] = []
    cur = date(2025, 1, 2)
    while cur <= date(2026, 12, 31):
        if cur.weekday() < 5:
            days_2025_2026.append(cur.isoformat())
        cur += timedelta(days=1)

    nvda_closes = tuple(
        {"code": "US.NVDA", "time_key": f"{d} 00:00:00", "close": 120.0 + (idx % 7) * 0.5}
        for idx, d in enumerate(days_2025_2026)
    )
    aapl_closes = tuple(
        {"code": "US.AAPL", "time_key": f"{d} 00:00:00", "close": 200.0 + (idx % 7) * 0.5}
        for idx, d in enumerate(days_2025_2026)
    )

    class _DummySession:
        def close(self) -> None:
            return None

    def _new_cache(shared: bool) -> dict[Any, Any]:
        return {"shared_calendar": {"lock": threading.Lock()}} if shared else {}

    def _cal_bucket(cache: dict[Any, Any], key: str) -> Any:
        target = cache["shared_calendar"] if "shared_calendar" in cache else cache
        return target.get(key)

    for shared in (False, True):
        # 1. Exact R3 counterexample: BROKEN trade_date_type MUST NOT commit to cache; bad -> good re-queries
        #    and accepts MORNING + AFTERNOON on the same day; warm call reuses validated cache.
        cal_calls: list[tuple[str, str]] = []
        hist_calls: list[str] = []
        cal_mode = {"state": "broken"}

        class _Port1:
            provider_name = "fixture"

            def source_name(self, *, legacy_alias: str | None = None) -> str:
                return "fixture"

            def get_trading_days(self, session: Any, *, market: str, start: str, end: str, **kw: Any) -> TradingCalendarReceipt:
                cal_calls.append((start, end))
                if cal_mode["state"] == "broken":
                    rows = ({"time": end, "trade_date_type": "BROKEN"},)
                else:
                    built: list[dict[str, str]] = []
                    for d in days_2025_2026:
                        if start <= d <= end:
                            if d == "2026-07-24":
                                built.append({"time": d, "trade_date_type": "MORNING"})
                                built.append({"time": d, "trade_date_type": "AFTERNOON"})
                            else:
                                built.append({"time": d, "trade_date_type": "WHOLE"})
                    rows = tuple(built)
                return TradingCalendarReceipt(
                    source="fixture", market=market, start=start, end=end,
                    coverage_complete=True, pagination_complete=True, page_count=1, retcode=0, rows=rows,
                )

            def fetch_historical_closes(self, session: Any, *, code: str, start: str, end: str, **kw: Any) -> HistoricalCloseSeries:
                hist_calls.append(code)
                return HistoricalCloseSeries(
                    source="fixture", code=code, autype="QFQ", pagination_complete=True,
                    rows=tuple(r for r in nvda_closes if start <= r["time_key"][:10] <= end),
                )

        fc1 = _new_cache(shared)
        case_dir1 = tmp_path / f"broken_{shared}"
        res_bad = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-08-21"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_bad.status == "error"
        assert _cal_bucket(fc1, "calendar:fixture") is None, f"shared={shared} polluted cache: {fc1}"
        assert len(cal_calls) == 1

        # Same bad response again MUST re-query (not serve polluted cache)
        res_bad2 = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-08-21"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_bad2.status == "error"
        assert len(cal_calls) == 2

        # Recover to good (with MORNING + AFTERNOON on 2026-07-24) -> succeeds & caches
        cal_mode["state"] = "good"
        res_good = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-08-21"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_good.status == "ok", res_good
        assert len(cal_calls) == 3
        assert len(hist_calls) == 1
        assert _cal_bucket(fc1, "calendar:fixture") is not None

        # Warm repeat -> zero new calendar or history queries
        res_warm = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-08-21"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_warm.status == "ok"
        assert len(cal_calls) == 3
        assert len(hist_calls) == 1

        # 2. Rejected incremental extension MUST preserve existing valid coverage intact
        cal_mode["state"] = "broken"
        res_inc_bad = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-09-18"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_inc_bad.status == "error"
        preserved = _cal_bucket(fc1, "calendar:fixture")
        assert preserved is not None and preserved["end"] == date(2026, 8, 21), preserved
        cal_mode["state"] = "good"
        res_inc_ok = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_Port1(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.NVDA", market="US",
            trading_day=date(2026, 7, 24), expirations=["2026-09-18"],
            base_dir=case_dir1, facts_cache=fc1,
        )
        assert res_inc_ok.status == "ok"
        assert _cal_bucket(fc1, "calendar:fixture")["end"] == date(2026, 9, 18)

        # 3. Next-year conflict MUST NOT commit to cache (shared or unshared); recovery with legal empty
        #    and with valid rows both work; rejected next-year increment preserves prior valid coverage.
        future_mode = {"state": "conflict"}
        future_calls: list[tuple[str, str]] = []

        class _PortFuture:
            provider_name = "fixture"

            def source_name(self, *, legacy_alias: str | None = None) -> str:
                return "fixture"

            def get_trading_days(self, session: Any, *, market: str, start: str, end: str, **kw: Any) -> TradingCalendarReceipt:
                if start.startswith("2027-"):
                    future_calls.append((start, end))
                    if future_mode["state"] == "conflict":
                        conflict_day = "2027-01-04" if start <= "2027-01-04" <= end else "2027-01-11"
                        rows = ({"time": conflict_day, "trade_date_type": "NON_TRADING"},)
                    elif future_mode["state"] == "empty":
                        rows = ()
                    else:
                        rows = tuple(
                            {"time": d, "trade_date_type": "WHOLE"}
                            for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08")
                            if start <= d <= end
                        )
                    return TradingCalendarReceipt(
                        source="fixture", market=market, start=start, end=end,
                        coverage_complete=True, pagination_complete=True, page_count=1, retcode=0, rows=rows,
                    )
                rows = tuple({"time": d, "trade_date_type": "WHOLE"} for d in days_2025_2026 if start <= d <= end)
                return TradingCalendarReceipt(
                    source="fixture", market=market, start=start, end=end,
                    coverage_complete=True, pagination_complete=True, page_count=1, retcode=0, rows=rows,
                )

            def fetch_historical_closes(self, session: Any, *, code: str, start: str, end: str, **kw: Any) -> HistoricalCloseSeries:
                return HistoricalCloseSeries(
                    source="fixture", code=code, autype="QFQ", pagination_complete=True,
                    rows=tuple(r for r in aapl_closes if start <= r["time_key"][:10] <= end),
                )

        fc_fut = _new_cache(shared)
        case_dir_f = tmp_path / f"future_{shared}"
        res_f_conflict = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_PortFuture(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.AAPL", market="US",
            trading_day=date(2026, 12, 31), expirations=["2027-01-08"],
            base_dir=case_dir_f, facts_cache=fc_fut,
        )
        assert res_f_conflict.status != "ok"
        assert res_f_conflict.trading_calendar_evidence.get("future_reason") == "calendar_source_conflict"
        assert _cal_bucket(fc_fut, "calendar_future:fixture") is None, f"shared={shared} cached conflicted future"

        # Turn good with legal empty next-year calendar -> re-queries, succeeds, and caches legal empty table
        future_mode["state"] = "empty"
        res_f_empty = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_PortFuture(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.AAPL", market="US",
            trading_day=date(2026, 12, 31), expirations=["2027-01-08"],
            base_dir=case_dir_f, facts_cache=fc_fut,
        )
        assert res_f_empty.status == "ok", res_f_empty
        assert len(future_calls) == 2
        fut_bucket = _cal_bucket(fc_fut, "calendar_future:fixture")
        assert fut_bucket is not None and fut_bucket["rows"] == [] and fut_bucket["end"] == date(2027, 1, 8), fut_bucket

        # Warm hit on cached legal empty next-year table makes zero extra provider calls
        res_f_empty_warm = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_PortFuture(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.AAPL", market="US",
            trading_day=date(2026, 12, 31), expirations=["2027-01-08"],
            base_dir=case_dir_f, facts_cache=fc_fut,
        )
        assert res_f_empty_warm.status == "ok", res_f_empty_warm
        assert len(future_calls) == 2

        # Conflicting incremental next-year extension MUST fail and preserve prior valid coverage (2027-01-08)
        future_mode["state"] = "conflict"
        res_f_inc_bad = fetch_realized_volatility_snapshot(
            _DummySession(), quote_port=_PortFuture(), quote_session=_DummySession(),
            provider_source="fixture", underlier_code="US.AAPL", market="US",
            trading_day=date(2026, 12, 31), expirations=["2027-01-29"],
            base_dir=case_dir_f, facts_cache=fc_fut,
        )
        assert res_f_inc_bad.status != "ok"
        assert res_f_inc_bad.trading_calendar_evidence.get("future_reason") == "calendar_source_conflict"
        assert len(future_calls) == 3
        fut_preserved = _cal_bucket(fc_fut, "calendar_future:fixture")
        assert fut_preserved is not None and fut_preserved["end"] == date(2027, 1, 8), fut_preserved


def test_finding10b1_prefetch_neutral_route_identity_merge_conflict_and_warmup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 10b-1 R3: prefetch sealing, merging, warmup, and formal fetch use neutral route_key
    identity; dual routes for one symbol explicitly conflict in either order (address-less and
    same-address different key), same-route merges cleanly, and warmup degrades conflicting symbols.
    """
    from datetime import datetime, timezone
    import json
    from src.application import opend_utils
    from src.application.multi_tick import required_data_prefetch as rdp
    from src.application.opening_quote_evidence import normalize_underlier_observation
    from src.application.required_data_prefetch_planning import build_prefetch_symbol_plan
    from src.ports.option_chain import OptionChainQuery, OptionChainResult, OptionExpirationDiscovery, SymbolOptionChainRequest

    now_utc = datetime(2026, 7, 24, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(opend_utils, "get_trading_date", lambda _market: now_utc.date())

    opened_routes: list[str | None] = []
    closed_sessions: list[str | None] = []
    fetched_routes: list[str | None] = []
    warmed_routes: list[str | None] = []

    class _Session:
        def __init__(self, rkey: str | None) -> None:
            self.route_key = rkey
            self.close_count = 0

        def close(self) -> None:
            self.close_count += 1
            closed_sessions.append(self.route_key)

    class _StrictVenueQuotePort:
        provider_name = "strict_venue"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "strict_venue"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            syms = list(config.get("symbols") or [])
            item = syms[0] if syms and isinstance(syms[0], Mapping) else {}
            venue = str(item.get("venue") or "").strip()
            fetch_rk = str((item.get("fetch") or {}).get("route_key") or "").strip() if isinstance(item.get("fetch"), Mapping) else ""
            rkey = f"venue-{venue.lower()}" if venue else (fetch_rk or "venue-default")
            return MarketQuoteRoute(
                provider="strict_venue",
                source="strict_venue",
                status="ok",
                route_key=rkey,
                opaque_binding={"private_secret": f"secret-{rkey}"},
            )

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            assert route is not None and route.route_key, f"strict provider requires route_key, got {route}"
            opened_routes.append(route.route_key)
            return _Session(route.route_key)

        def get_underlier_observations(
            self, session: MarketQuoteSession, codes: Sequence[str], *, market: str, **options: Any,
        ) -> Mapping[str, Any]:
            rkey = getattr(session, "route_key", None)
            price = 101.0 if rkey == "venue-a" else 202.0
            return {
                code: normalize_underlier_observation(
                    code=code,
                    market=market,
                    snapshot_row={
                        "code": code, "last_price": price,
                        "update_time": "2026-07-24 11:00:00", "sec_status": "NORMAL", "suspension": False,
                    },
                    market_state_row={"code": code, "market_state": "MORNING"},
                    now_utc=now_utc,
                )
                for code in codes
            }

        def prefetch_earnings_calendars(self, **options: Any) -> Mapping[str, Any]:
            return {"markets": {}}

    class _StrictVenueChainPort:
        provider_name = "strict_venue"

        def discover_expirations(self, symbol: str, *, route: MarketQuoteRoute | None = None, **options: Any) -> OptionExpirationDiscovery:
            assert route is not None and route.route_key, f"discover requires route_key, got {route}"
            sym = str(symbol).upper()
            return OptionExpirationDiscovery(
                source="strict_venue",
                symbol=sym,
                outcome="success_rows",
                expirations=("2026-08-21",),
                reason_code=None,
                observed_at_utc="2026-07-24T15:00:00Z",
                completed_at_utc="2026-07-24T15:00:00Z",
                request_identity={
                    "symbol": sym,
                    "underlier": f"US.{sym}",
                    "source": "strict_venue",
                    "route_key": route.route_key,
                    "trading_date": "2026-07-24",
                },
            )

        def fetch_option_chains(self, query: OptionChainQuery, *, session: MarketQuoteSession) -> OptionChainResult:
            assert query.route is not None and query.route.route_key
            assert getattr(session, "route_key", None) == query.route.route_key
            warmed_routes.append(query.route.route_key)
            return OptionChainResult(
                source="strict_venue",
                rows=(),
                status="ok",
                source_outcome="success_rows",
                expiration_statuses={exp: "fetched" for exp in query.expirations},
            )

        def fetch_symbol_chain(self, request: SymbolOptionChainRequest, **kwargs: Any) -> Mapping[str, Any]:
            from tests.test_required_data_prefetch_inprocess import _strict_success_rows_for_fetch

            assert request.route is not None and request.route.route_key
            fetched_routes.append(request.route.route_key)
            built = _strict_success_rows_for_fetch(
                request.symbol,
                dict(request.payload),
                meta={"source": "strict_venue", "route_key": request.route.route_key},
            )
            built["meta"].pop("host", None)
            built["meta"].pop("port", None)
            return built

    qport = _StrictVenueQuotePort()
    cport = _StrictVenueChainPort()

    with override_market_provider_for_test("strict_venue", quote_port=qport, option_chain_port=cport):
        # 1. Dual routes for NVDA (address-less AND same-address different key), in BOTH [A, B] and [B, A] orders
        for variant_name, fetch_block in (
            ("addressless", {}),
            ("same_address_diff_key", {"source": "strict_venue", "host": "127.0.0.1", "port": 11111}),
        ):
            cfg_a = {"symbol": "NVDA", "venue": "A", "fetch": dict(fetch_block), "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}}
            cfg_b = {"symbol": "NVDA", "venue": "B", "fetch": dict(fetch_block), "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}}
            for order_name, pair in (("AB", [cfg_a, cfg_b]), ("BA", [cfg_b, cfg_a])):
                opened_routes.clear()
                closed_sessions.clear()
                spot_cache: dict[tuple[Any, ...], Any] = {}
                identities, failed = rdp._prefill_spot_observation_cache(
                    symbol_cfgs=pair,
                    base=tmp_path,
                    opend_fetch_cfg={},
                    snapshot_batch_size=10,
                    spot_observation_cache=spot_cache,
                    market_data_provider="strict_venue",
                )
                assert "NVDA" in failed, f"{variant_name}/{order_name} failed to report route conflict"
                assert not any(v.symbol == "NVDA" for v in identities.values()), identities
                assert opened_routes == [], f"{variant_name}/{order_name} opened session despite conflict: {opened_routes}"

                plan = build_prefetch_symbol_plan(pair, market_data_provider="strict_venue")
                assert plan.unique_count == 2, f"{variant_name}/{order_name} collapsed distinct routes"
                assert any(c.get("symbol") == "NVDA" for c in getattr(plan, "route_conflicts", ())), (variant_name, order_name, plan)

                # Formal prefetch MUST fail closed with explicit route conflict
                with pytest.raises(RuntimeError, match="route_conflict|identity incomplete"):
                    rdp.prefetch_required_data(
                        vpy=tmp_path / "unused",
                        base=tmp_path / f"conflict_{variant_name}_{order_name}",
                        cfg={
                            "market_data": {"provider": "strict_venue"},
                            "runtime": {"prefetch_max_workers": 1},
                            "symbols": pair,
                        },
                        shared_required=tmp_path / f"conflict_req_{variant_name}_{order_name}",
                        scan_at_utc=now_utc,
                    )

        # 2. Same symbol + SAME route_key merges cleanly, and formal prefetch seals neutral route_key
        #    without leaking opaque_binding or requiring host/port!
        opened_routes.clear()
        closed_sessions.clear()
        fetched_routes.clear()
        same_pair = [
            {"symbol": "NVDA", "venue": "A", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}},
            {"symbol": "NVDA", "venue": "A", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 45, "max_strike": 98}},
        ]
        same_plan = build_prefetch_symbol_plan(same_pair, market_data_provider="strict_venue")
        assert same_plan.unique_count == 1 and same_plan.deduped_count == 1
        assert getattr(same_plan, "route_conflicts", ()) == ()

        ok_base = tmp_path / "same_route_ok"
        ok_req = tmp_path / "same_route_req"
        res_ok = rdp.prefetch_required_data(
            vpy=tmp_path / "unused",
            base=ok_base,
            cfg={
                "market_data": {"provider": "strict_venue"},
                "runtime": {"prefetch_max_workers": 1},
                "symbols": same_pair,
            },
            shared_required=ok_req,
            scan_at_utc=now_utc,
            producer_run_id="run-10b1",
        )
        assert res_ok["fetched_ok"] == 1, res_ok.get("results") or res_ok
        assert fetched_routes == ["venue-a"]
        assert all(r == "venue-a" for r in opened_routes)
        assert len(closed_sessions) == len(opened_routes)
        sym_entry = res_ok["global_required_data_plan"]["symbols"][0]
        assert sym_entry["fetch_binding"]["route_key"] == "venue-a"
        assert "host" not in sym_entry["fetch_binding"] and "port" not in sym_entry["fetch_binding"]
        serialized_plan = json.dumps(res_ok["global_required_data_plan"], sort_keys=True)
        assert "private_secret" not in serialized_plan and "secret-venue-a" not in serialized_plan

        # 3. Warmup degrades conflicting NVDA while still warming non-conflicting AAPL on its own route_key
        opened_routes.clear()
        closed_sessions.clear()
        warmed_routes.clear()
        warm_base = tmp_path / "warmup_base"
        warm_cfg = {
            "market_data": {"provider": "strict_venue"},
            "accounts": ["lx"],
            "symbols": [
                {"symbol": "NVDA", "venue": "A", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}},
                {"symbol": "NVDA", "venue": "B", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}},
                {"symbol": "AAPL", "venue": "A", "sell_put": {"enabled": True, "min_dte": 1, "max_dte": 60, "max_strike": 100}},
            ],
        }
        warm_cfg_path = warm_base / "config.us.json"
        warm_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        warm_cfg_path.write_text(json.dumps(warm_cfg), encoding="utf-8")
        monkeypatch.setattr(rdp, "build_account_runtime_config", lambda **_kw: dict(warm_cfg))
        monkeypatch.setattr(rdp, "_warmup_hints", lambda *_a, **_kw: ({}, []))
        warm_summary = rdp._warm_required_data_chain_cache_inprocess(
            base=warm_base,
            base_cfg=warm_cfg,
            cfg_path=warm_cfg_path,
            accounts=["lx"],
            markets_to_run=["US"],
            symbols_arg=None,
            next_formal_target_utc="2099-01-01T00:05:00Z",
            worker_stop_at_utc="2099-01-01T00:04:00Z",
            lock_release_by_utc="2099-01-01T00:04:30Z",
        )
        assert warm_summary["status"] == "degraded", warm_summary
        assert warm_summary["completed_symbols"] == 1
        assert warmed_routes == ["venue-a"]
        assert len(closed_sessions) == len(opened_routes)


def test_finding10b2_close_advice_position_only_and_frozen_roll_preserve_route_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 10b-2 R3: close_advice planning, enrichment, position-only merge, conflict rejection,
    and frozen short-put roll + refresh preserve neutral route_key without requiring host/port or
    writing opaque_binding into plans.
    """
    from datetime import datetime, timezone
    import json
    from src.application import close_advice_required_data as card
    from src.application import close_advice_runner as runner
    from src.application import roll_quote_refresh as rqr
    from src.application import short_put_roll as spr
    from src.application.required_data_prefetch_planning import merge_close_advice_requirements_into_prefetch_config
    from src.ports.option_chain import SymbolOptionChainRequest

    run_started = datetime(2026, 7, 24, 15, 0, tzinfo=timezone.utc)
    open_session_routes: list[MarketQuoteRoute] = []
    refresh_fetch_routes: list[MarketQuoteRoute] = []

    class _Session:
        def __init__(self, rkey: str) -> None:
            self.route_key = rkey
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _StrictAddresslessPort:
        provider_name = "strict_ca"

        def source_name(self, *, legacy_alias: str | None = None) -> str:
            return "strict_ca"

        def resolve_route(
            self, config: Mapping[str, Any], *, market: str | None = None, symbol: str | None = None, config_key: str | None = None,
        ) -> MarketQuoteRoute:
            syms = list(config.get("symbols") or [])
            item = syms[0] if syms and isinstance(syms[0], Mapping) else {}
            venue = str(item.get("venue") or "").strip()
            fetch_rk = str((item.get("fetch") or {}).get("route_key") or "").strip() if isinstance(item.get("fetch"), Mapping) else ""
            if not venue and not fetch_rk:
                return MarketQuoteRoute(provider="strict_ca", source="strict_ca", status="missing", errors=("no venue",))
            rkey = f"venue-{venue.lower()}" if venue else fetch_rk
            return MarketQuoteRoute(
                provider="strict_ca",
                source="strict_ca",
                status="ok",
                route_key=rkey,
                opaque_binding={"secret_token": f"private-{rkey}"},
            )

        def open_session(
            self, route: MarketQuoteRoute | None = None, *, config: Mapping[str, Any] | None = None,
            pool: Any | None = None, chain_cache: bool = True, deadline: float | None = None, cancelled: Any | None = None,
        ) -> MarketQuoteSession:
            assert route is not None and route.route_key, f"strict_ca requires route_key, got {route}"
            open_session_routes.append(route)
            return _Session(route.route_key)

        def get_trading_days(self, session: Any, *, market: str, start: str, end: str, **kw: Any) -> TradingCalendarReceipt:
            return TradingCalendarReceipt(
                source="strict_ca", market=market, start=start, end=end,
                coverage_complete=True, pagination_complete=True, page_count=1, retcode=0,
                rows=(
                    {"time": start, "trade_date_type": "WHOLE"},
                    {"time": end, "trade_date_type": "WHOLE"},
                ),
            )

        def get_quote_rights(self, session: Any, *, market: str, **kw: Any) -> Mapping[str, Any]:
            return {"status": "ok", "market": market, "underlier_right": "LV1", "option_right": "LV1"}

        def get_market_state(self, session: Any, codes: Sequence[str], **kw: Any) -> Sequence[Mapping[str, Any]]:
            return [{"code": code, "market_state": "MORNING"} for code in codes]

    class _StrictAddresslessChainPort:
        provider_name = "strict_ca"

        def fetch_symbol_chain(self, request: SymbolOptionChainRequest, **kwargs: Any) -> Mapping[str, Any]:
            assert request.route is not None and request.route.route_key, f"fetch requires route_key, got {request.route}"
            refresh_fetch_routes.append(request.route)
            return {
                "symbol": request.symbol,
                "rows": [
                    {
                        "symbol": request.symbol,
                        "option_type": "put",
                        "expiration": "2026-08-21",
                        "strike": 100.0,
                        "bid": 2.0,
                        "ask": 2.2,
                        "snapshot_received_at_utc": "2026-07-24T15:05:00Z",
                        "spot_observed_at_utc": "2026-07-24T15:05:00Z",
                    }
                ],
                "meta": {"status": "ok", "source": "strict_ca", "route_key": request.route.route_key},
            }

    def _ledger_pos(account: str, lot_id: str) -> dict[str, Any]:
        return {
            "record_id": lot_id,
            "fields": {
                "contract_key": {
                    "broker": "富途",
                    "account": account,
                    "underlying_symbol": "NVDA",
                    "option_type": "put",
                    "strike": "100",
                    "expiration_ymd": "2026-08-21",
                    "asset_type": "option",
                },
                "status": "open",
                "position_side": "short",
                "contracts_opened": 1,
                "contracts_open": 1,
                "multiplier": 100,
                "currency": "USD",
                "premium_open": "3.000000",
                "opened_at_ms": int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1000),
            },
        }

    def _pos(account: str, lot_id: str) -> dict[str, Any]:
        return {
            "lot_id": lot_id,
            "account": account,
            "broker": "富途",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "strike": 100.0,
            "expiration_ymd": "2026-08-21",
            "contracts_open": 1,
            "multiplier": 100,
            "currency": "USD",
            "avg_open_price": 3.0,
            "status": "open",
        }

    with override_market_provider_for_test(
        "strict_ca",
        quote_port=_StrictAddresslessPort(),
        option_chain_port=_StrictAddresslessChainPort(),
    ):
        # 1. Address-less config (NO fetch host/port!) builds ready plan with roll_scope & route_key,
        #    and NEVER leaks opaque_binding into serialized plan!
        cfg_a_addrless = {
            "market_data": {"provider": "strict_ca"},
            "close_advice": {"enabled": True},
            "portfolio": {"broker": "富途"},
            "symbols": [{"symbol": "NVDA", "venue": "A", "sell_put": {"enabled": True, "min_dte": 7, "max_dte": 45}}],
        }
        cfg_b_addrless = {
            "market_data": {"provider": "strict_ca"},
            "close_advice": {"enabled": True},
            "portfolio": {"broker": "富途"},
            "symbols": [{"symbol": "NVDA", "venue": "B", "sell_put": {"enabled": True, "min_dte": 7, "max_dte": 45}}],
        }
        plan_a = card.build_close_advice_required_data_plan(
            run_id="run-10b2",
            run_started_at_utc=run_started,
            account_configs={"lx": cfg_a_addrless},
            base_config=cfg_a_addrless,
            markets_to_run=["US"],
            position_records_by_account={"lx": [_ledger_pos("lx", "lot-a")]},
            include_roll_candidates=True,
        )
        req_a = plan_a["accounts"]["lx"]["requirements"][0]
        assert req_a["planning_status"] == "ready", req_a
        assert isinstance(req_a.get("roll_scope"), dict) and req_a["roll_scope"]["max_dte"] == 45
        assert req_a["fetch_binding"]["route_key"] == "venue-a"
        assert "host" not in req_a["fetch_binding"] and "port" not in req_a["fetch_binding"]
        plan_json = json.dumps(plan_a, sort_keys=True)
        assert "secret_token" not in plan_json and "private-venue-a" not in plan_json

        # 2. Same-address different route_key produces DISTINCT binding_ids
        cfg_a_same = {
            **cfg_a_addrless,
            "symbols": [{"symbol": "NVDA", "venue": "A", "fetch": {"source": "strict_ca", "host": "127.0.0.1", "port": 11111}, "sell_put": {"enabled": True, "max_dte": 45}}],
        }
        cfg_b_same = {
            **cfg_b_addrless,
            "symbols": [{"symbol": "NVDA", "venue": "B", "fetch": {"source": "strict_ca", "host": "127.0.0.1", "port": 11111}, "sell_put": {"enabled": True, "max_dte": 45}}],
        }
        binding_same_a, err_sa = card.resolve_position_fetch_binding(symbol="NVDA", account_config=cfg_a_same, base_config=cfg_a_same)
        binding_same_b, err_sb = card.resolve_position_fetch_binding(symbol="NVDA", account_config=cfg_b_same, base_config=cfg_b_same)
        assert err_sa is None and err_sb is None
        assert binding_same_a is not None and binding_same_b is not None
        assert binding_same_a["route_key"] == "venue-a" and binding_same_b["route_key"] == "venue-b"
        assert binding_same_a["binding_id"] != binding_same_b["binding_id"]

        # 3. enrich_close_advice_required_data_plan reconstructs route WITH route_key (and separates A vs B)
        plan_dual = card.build_close_advice_required_data_plan(
            run_id="run-10b2-dual",
            run_started_at_utc=run_started,
            account_configs={"lx": cfg_a_addrless, "sy": cfg_b_addrless},
            base_config={"market_data": {"provider": "strict_ca"}},
            markets_to_run=["US"],
            position_records_by_account={"lx": [_ledger_pos("lx", "lot-a")], "sy": [_ledger_pos("sy", "lot-b")]},
            include_roll_candidates=True,
        )
        plan_path = tmp_path / "close_advice_plan.json"
        card.publish_close_advice_required_data_plan(path=plan_path, payload=plan_dual)
        enriched = card.enrich_close_advice_required_data_plan(
            plan_path=plan_path, expected_run_id="run-10b2-dual",
        )
        assert {r.route_key for r in open_session_routes} == {"venue-a", "venue-b"}
        assert enriched["accounts"]["lx"]["requirements"][0]["trading_calendar_status"] == "ok"
        assert enriched["accounts"]["lx"]["requirements"][0]["market_state_after_snapshot"] == "MORNING"
        assert enriched["accounts"]["sy"]["requirements"][0]["trading_calendar_status"] == "ok"

        # 4a. Position-only merge preserves route_key without crashing on address-less binding
        empty_cand = {"market_data": {"provider": "strict_ca"}, "symbols": []}
        merged_pos_only, merged_plan_only = merge_close_advice_requirements_into_prefetch_config(
            candidate_config=empty_cand,
            requirements_plan=plan_a,
        )
        assert merged_plan_only["accounts"]["lx"]["requirements"][0]["planning_status"] == "ready"
        assert merged_pos_only["symbols"][0]["fetch"]["route_key"] == "venue-a"
        assert "host" not in merged_pos_only["symbols"][0]["fetch"]

        # 4b. Position-only conflict (two accounts on A vs B) MUST reject both with required_data_route_conflict
        _merged_dual, merged_plan_dual = merge_close_advice_requirements_into_prefetch_config(
            candidate_config=empty_cand,
            requirements_plan=enriched,
        )
        assert merged_plan_dual["accounts"]["lx"]["requirements"][0]["planning_status"] == "unavailable"
        assert merged_plan_dual["accounts"]["lx"]["requirements"][0]["planning_reason"] == "required_data_route_conflict"
        assert merged_plan_dual["accounts"]["sy"]["requirements"][0]["planning_status"] == "unavailable"
        assert merged_plan_dual["accounts"]["sy"]["requirements"][0]["planning_reason"] == "required_data_route_conflict"

        # 4c. Candidate on same address route A + position on same address route B MUST reject with conflict!
        plan_b_same = card.build_close_advice_required_data_plan(
            run_id="run-10b2-conflict",
            run_started_at_utc=run_started,
            account_configs={"sy": cfg_b_same},
            base_config=cfg_b_same,
            markets_to_run=["US"],
            position_records_by_account={"sy": [_ledger_pos("sy", "lot-b")]},
            include_roll_candidates=True,
        )
        _merged_conf, merged_plan_conf = merge_close_advice_requirements_into_prefetch_config(
            candidate_config=cfg_a_same,
            requirements_plan=plan_b_same,
        )
        assert merged_plan_conf["accounts"]["sy"]["requirements"][0]["planning_status"] == "unavailable"
        assert merged_plan_conf["accounts"]["sy"]["requirements"][0]["planning_reason"] == "required_data_route_conflict"

        # 5. Frozen roll + point-of-use refresh works with address-less route_key (preserves route_key on refresh)
        roll_res = spr.evaluate_frozen_position_roll(
            position=_pos("lx", "lot-a"),
            positions_context={},
            portfolio_context=None,
            requirement=req_a,
            quotes=[],
            provenance={"expected_fetch_contract": {"fetch_binding": req_a["fetch_binding"]}},
            config=cfg_a_addrless,
            now=run_started,
        )
        # Must NOT fail with roll_scope_not_planned (address-less plan had valid roll_scope!)
        assert "roll_scope_not_planned" not in roll_res.get("reason_codes", []), roll_res

        open_session_routes.clear()
        refresh_fetch_routes.clear()
        key = runner._quote_key("NVDA", "put", "2026-08-21", 100.0, base_dir=tmp_path)
        quotes_map = {
            key: {
                "symbol": "NVDA",
                "option_type": "put",
                "expiration": "2026-08-21",
                "strike": 100.0,
                "snapshot_received_at_utc": "2026-07-24T14:50:00Z",
                "spot_observed_at_utc": "2026-07-24T14:50:00Z",
            }
        }
        ev_map, _rec_map = runner._roll_quote_refresh(
            refresh_fn=rqr.refresh_roll_quote_evidence,
            quotes=quotes_map,
            quote_keys_by_symbol={"NVDA": [key]},
            positions=[_pos("lx", "lot-a")],
            requirements={runner.advice_position_key(_pos("lx", "lot-a")): req_a},
            provenance={"NVDA": {"expected_fetch_contract": {"fetch_binding": req_a["fetch_binding"]}}},
            market_dates={"US": run_started.date()},
            config=cfg_a_addrless,
            base_dir=tmp_path,
            now=run_started,
        )
        assert ev_map["NVDA"]["status"] == "refreshed", ev_map
        assert [r.route_key for r in refresh_fetch_routes] == ["venue-a"]
        assert [r.route_key for r in open_session_routes] == ["venue-a"]
