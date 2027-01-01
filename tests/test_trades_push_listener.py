from __future__ import annotations

import logging
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

from src.infrastructure.futu_trade_push import OpenDTradePushListener


@pytest.fixture(autouse=True)
def _open_port(monkeypatch):
    """Tests mock the futu SDK; keep the port pre-check passing."""

    from src.infrastructure import futu_gateway as mod

    monkeypatch.setattr(mod, "port_open", lambda host, port: True)
    monkeypatch.setattr(
        mod, "_start_futu_query_context",
        lambda kind, kwargs, *, deadline=None, cancelled=None: mod._FutuQueryContext(
            mod._create_futu_sdk_context(kind, kwargs),
            deadline=deadline, cancelled=cancelled,
        ),
    )
    yield


class _FakeHandlerBase:
    pass


def _install_fake_sdk(monkeypatch, context) -> None:
    monkeypatch.setitem(
        sys.modules,
        "futu",
        SimpleNamespace(RET_OK=0, OpenSecTradeContext=context, TradeDealHandlerBase=_FakeHandlerBase),
    )


def _health_context(get_global_state):
    """Fake OpenSecTradeContext whose instance count and health answer are observable."""

    class _Context:
        instances = 0

        def __init__(self, **_kwargs):
            _Context.instances += 1

        def get_sync_conn_id(self):
            return 1

        def set_sync_query_connect_timeout(self, timeout):
            assert timeout in (8, 2)
            self.connect_timeout = timeout

        def set_handler(self, _handler):
            return None

        def start(self):
            return None

        def get_global_state(self):
            return get_global_state()

        def close(self):
            return None

    return _Context


def _connection_reset():
    raise ConnectionResetError("connection reset")


def _blocking_context(release: threading.Event, *, log_phone_verification: bool = False):
    """Fake OpenSecTradeContext whose constructor blocks until `release` is set."""

    class _BlockingContext:
        def __init__(self, **_kwargs):
            if log_phone_verification:
                assert self._init_connect_sync() == 0
            release.wait(5)

        def _wait_reconnect(self, delay):
            assert delay == 0
            self._init_connect_sync()

        def _init_connect_sync(self):
            return self._send_init_connect_sync()[0]

        def _send_init_connect_sync(self):
            return -1, "需要手机验证码"

        def set_sync_query_connect_timeout(self, _timeout):
            pass

        def get_sync_conn_id(self):
            return 1

        def close(self):
            pass

    return _BlockingContext


def test_trade_push_listener_isolates_callback_exception(monkeypatch) -> None:
    class _FakeData:
        def to_dict(self, orient: str) -> list[dict]:
            assert orient == "records"
            return [{"deal_id": "bad"}, {"deal_id": "good"}]

    class _FakeHandlerBase:
        def on_recv_rsp(self, _rsp_pb):
            return 0, _FakeData()

    class _FakeContext:
        def __init__(self, **_kwargs):
            self.handler = None

        def get_sync_conn_id(self):
            return 1

        def set_sync_query_connect_timeout(self, timeout):
            assert timeout in (8, 2)
            self.connect_timeout = timeout

        def set_handler(self, handler):
            self.handler = handler

        def start(self):
            return None

        def close(self):
            return None

    monkeypatch.setitem(
        sys.modules,
        "futu",
        SimpleNamespace(OpenSecTradeContext=_FakeContext, TradeDealHandlerBase=_FakeHandlerBase),
    )
    seen: list[str] = []

    def _callback(row: dict) -> None:
        seen.append(str(row["deal_id"]))
        if row["deal_id"] == "bad":
            raise RuntimeError("boom")

    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=_callback)
    _ctx, handler = listener._build_default_context()

    ret, _data = handler.on_recv_rsp(None)

    assert ret == 0
    assert seen == ["bad", "good"]


def test_trade_push_listener_health_uses_existing_trade_context(monkeypatch) -> None:
    context = _health_context(
        lambda: (0, {"program_status_type": "READY", "trd_logined": True, "qot_logined": False})
    )
    _install_fake_sdk(monkeypatch, context)
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)

    listener.start()
    listener.check_health()

    assert context.instances == 1


def test_trade_push_listener_health_raises_terminal_phone_verification(monkeypatch) -> None:
    from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired

    _install_fake_sdk(monkeypatch, _health_context(lambda: (-1, "需要手机验证码")))
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)
    listener.start()

    with pytest.raises(TradeIntakeAuthRequired) as _caught:
        listener.check_health()
    exc = _caught.value
    assert exc.error_code == "OPEND_NEEDS_PHONE_VERIFY"
    assert "需要手机验证码" in exc.detail


@pytest.mark.parametrize("message,code,auth_required", [
    ("quote not logged in", "OPEND_QOT_NOT_LOGINED", False),
    ("trade not logged in", "OPEND_TRD_NOT_LOGINED", False),
    ("not logged in", "OPEND_API_ERROR", False),
    ("not login", "OPEND_API_ERROR", False),
    ("需要手机验证码", "OPEND_NEEDS_PHONE_VERIFY", True),
    ("需要图形验证码", "OPEND_NEEDS_PIC_VERIFY", True),
    ("登录密码被修改,已退出登录", "OPEND_LOGIN_INVALID", True),
])
def test_trade_push_health_classifies_actual_login_evidence(monkeypatch, message, code, auth_required):
    from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired

    context = _health_context(lambda: (-1, message))
    closed = []
    monkeypatch.setattr(context, "close", lambda self: closed.append(self))
    _install_fake_sdk(monkeypatch, context)
    listener = OpenDTradePushListener(host="synthetic.invalid", port=1, on_deal=lambda _row: None)
    try:
        listener.start()
        with pytest.raises(RuntimeError) as caught:
            listener.check_health()
        assert isinstance(caught.value, TradeIntakeAuthRequired) is auth_required
        assert code in str(caught.value) and message in str(caught.value)
        assert context.instances == 1
    finally:
        listener.close()
    assert len(closed) == 1


def _track_listener_workers(monkeypatch):
    from src.infrastructure import futu_trade_push

    workers = []

    def create(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(futu_trade_push, "threading", SimpleNamespace(
        Thread=create, Lock=threading.Lock, Event=threading.Event,
    ))
    return workers


@pytest.mark.parametrize("message", ["not logged in", "trade not logged in"])
def test_trade_push_generic_init_log_uses_real_async_handshake_timeout(monkeypatch, message):
    from src.infrastructure import futu_gateway as gateway

    contexts = []
    clock = [0.0]
    workers = _track_listener_workers(monkeypatch)

    class Context:
        def __init__(self, **_kwargs):
            self.closed = 0
            self.scheduled = []
            contexts.append(self)
            # The subclass's real initial async hook must schedule instead of calling the base hook.
            assert self._init_connect_sync() == 0

        def _init_connect_sync(self):
            return self._send_init_connect_sync()[0]

        def _send_init_connect_sync(self):
            return -1, message

        def _wait_reconnect(self, delay):
            self.scheduled.append(delay)
            self.pending_connect = True

        def set_sync_query_connect_timeout(self, seconds):
            assert seconds == gateway.FUTU_QUERY_CONNECT_TIMEOUT_SEC

        def get_sync_conn_id(self):
            if self.pending_connect:
                self.pending_connect = False
                self._init_connect_sync()
            return 0

        def close(self):
            self.closed += 1

    _install_fake_sdk(monkeypatch, Context)
    monkeypatch.setattr(sys.modules["futu"], "RET_OK", 0, raising=False)
    monkeypatch.setattr(gateway.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    sdk_logger = logging.getLogger("FTConsoleLog")
    before = list(sdk_logger.handlers)
    listener = OpenDTradePushListener(host="synthetic.invalid", port=1, on_deal=lambda _row: None)
    try:
        with pytest.raises(gateway.FutuGatewayTransientError, match="connect timeout"):
            listener.start()
    finally:
        listener.close()
        for worker in workers:
            worker.join(2)
    assert len(contexts) == 1 and contexts[0].scheduled == [0] and contexts[0].closed == 1
    assert gateway.FUTU_QUERY_CONNECT_TIMEOUT_SEC <= clock[0] < gateway.FUTU_QUERY_CONNECT_TIMEOUT_SEC + 0.1
    assert list(sdk_logger.handlers) == before
    assert workers and all(not worker.is_alive() for worker in workers)


@pytest.mark.parametrize("message,auth_required", [("not logged in", False), ("需要手机验证码", True)])
def test_trade_push_init_log_cancellation_or_auth_closes_late_context(monkeypatch, message, auth_required):
    from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired, TradeIntakeStartCancelled

    release = threading.Event()
    emitted = threading.Event()
    stop = threading.Event()
    closed = []
    workers = _track_listener_workers(monkeypatch)

    class Context:
        def __init__(self, **_kwargs):
            assert self._init_connect_sync() == 0
            emitted.set()
            assert release.wait(2), "test did not release synthetic SDK constructor"

        def _wait_reconnect(self, delay):
            assert delay == 0
            self._init_connect_sync()

        def _init_connect_sync(self):
            return self._send_init_connect_sync()[0]

        def _send_init_connect_sync(self):
            return -1, message

        def get_sync_conn_id(self):
            return 1

        def set_sync_query_connect_timeout(self, _seconds):
            pass

        def close(self):
            closed.append(self)

    _install_fake_sdk(monkeypatch, Context)
    sdk_logger = logging.getLogger("FTConsoleLog")
    before = list(sdk_logger.handlers)
    listener = OpenDTradePushListener(host="synthetic.invalid", port=1, on_deal=lambda _row: None)
    expected = TradeIntakeAuthRequired if auth_required else TradeIntakeStartCancelled

    def cancel_after_log():
        assert emitted.wait(2), "test SDK constructor did not emit its log"
        stop.set()

    try:
        with pytest.raises(expected):
            listener.start(cancel_event=stop, on_wait=cancel_after_log)
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
        listener.close()
    assert len(closed) == 1
    assert list(sdk_logger.handlers) == before
    assert workers and all(not worker.is_alive() for worker in workers)


def test_trade_push_listener_health_keeps_disconnect_retryable(monkeypatch) -> None:
    _install_fake_sdk(monkeypatch, _health_context(_connection_reset))
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)
    listener.start()

    with pytest.raises(RuntimeError) as _caught:
        listener.check_health()
    exc = _caught.value
    assert "OPEND_API_ERROR" in str(exc)



@pytest.mark.parametrize("state", [
    {}, {"program_status_type": "READY"}, {"trd_logined": True},
    {"program_status_type": "READY", "trd_logined": "false"},
    {"program_status_type": "READY", "trd_logined": 1},
    {"program_status_type": "START", "trd_logined": True},
])
def test_trade_push_health_requires_explicit_ready_and_login(monkeypatch, state):
    _install_fake_sdk(monkeypatch, _health_context(lambda: (0, state)))
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)
    listener.start()
    with pytest.raises(RuntimeError):
        listener.check_health()
    listener.close()



@pytest.mark.parametrize("reason", ["cancel", "auth", "wait_error"])
def test_abandoned_initialization_closes_late_context(monkeypatch, reason):
    from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired, TradeIntakeStartCancelled

    entered, release, closed, stop = (threading.Event() for _ in range(4))

    class Context:
        def close(self):
            closed.set()

    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)

    def construct(*, on_init_connect_error=None):
        entered.set()
        if reason == "auth":
            on_init_connect_error("需要手机验证码")
        assert release.wait(3)
        return Context(), object()

    def on_wait():
        assert entered.wait(1)
        if reason == "wait_error":
            raise ValueError("wait hook failed")
        stop.set()

    monkeypatch.setattr(listener, "_build_default_context", construct)
    expected = TradeIntakeAuthRequired if reason == "auth" else ValueError if reason == "wait_error" else TradeIntakeStartCancelled
    try:
        with pytest.raises(expected):
            listener.start(cancel_event=stop, on_wait=on_wait)
    finally:
        release.set()
    assert closed.wait(1)
    assert listener._ctx is None



@pytest.mark.parametrize("failure", ["handler", "start"])
def test_initialization_failure_closes_owned_context(monkeypatch, failure):
    context = SimpleNamespace(
        close_calls=0,
        set_handler=lambda _handler: -1 if failure == "handler" else 0,
        start=lambda: (_ for _ in ()).throw(RuntimeError("start failed")),
    )
    context.close = lambda: setattr(context, "close_calls", context.close_calls + 1)
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)
    monkeypatch.setattr(listener, "_build_default_context", lambda **_kwargs: (context, object()))
    with pytest.raises(RuntimeError):
        listener.start()
    listener.close()
    assert context.close_calls == 1


def test_trade_push_listener_detects_auth_while_constructor_blocks(monkeypatch) -> None:
    from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired

    workers = _track_listener_workers(monkeypatch)
    release_constructor = threading.Event()

    _install_fake_sdk(
        monkeypatch, _blocking_context(release_constructor, log_phone_verification=True)
    )
    sdk_logger = logging.getLogger("FTConsoleLog")
    handlers_before = list(sdk_logger.handlers)
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)

    try:
        with pytest.raises(TradeIntakeAuthRequired) as caught:
            listener.start()
        assert caught.value.error_code == "OPEND_NEEDS_PHONE_VERIFY"
    finally:
        release_constructor.set()
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive(), "initializer outlived its fake SDK"

    assert list(sdk_logger.handlers) == handlers_before


def test_trade_push_listener_cancels_blocked_constructor_and_removes_handler(monkeypatch) -> None:
    from src.infrastructure.futu_trade_push import TradeIntakeStartCancelled

    workers = _track_listener_workers(monkeypatch)
    release_constructor = threading.Event()

    _install_fake_sdk(monkeypatch, _blocking_context(release_constructor))
    sdk_logger = logging.getLogger("FTConsoleLog")
    handlers_before = list(sdk_logger.handlers)
    cancel_event = threading.Event()
    cancel_event.set()
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)

    try:
        listener.start(cancel_event=cancel_event)
    except TradeIntakeStartCancelled:
        pass
    else:
        raise AssertionError("expected cancelled construction")
    finally:
        release_constructor.set()
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive(), "initializer outlived its fake SDK"

    assert list(sdk_logger.handlers) == handlers_before


def test_trade_push_listener_constructor_error_removes_handler(monkeypatch) -> None:
    class _FailingContext:
        def __init__(self, **_kwargs):
            raise ConnectionRefusedError("refused")

    _install_fake_sdk(monkeypatch, _FailingContext)
    sdk_logger = logging.getLogger("FTConsoleLog")
    handlers_before = list(sdk_logger.handlers)
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _row: None)

    with pytest.raises(RuntimeError) as _caught:
        listener.start()
    exc = _caught.value
    assert "failed to initialize" in str(exc)

    assert list(sdk_logger.handlers) == handlers_before


def test_listener_raises_typed_unreachable_when_port_closed(monkeypatch) -> None:
    from src.infrastructure import futu_gateway as mod
    from src.infrastructure.futu_gateway import FutuGatewayUnreachableError

    monkeypatch.setattr(mod, "port_open", lambda host, port: False)
    _install_fake_sdk(monkeypatch, object)

    listener = OpenDTradePushListener(host="127.0.0.9", port=11119, on_deal=lambda payload: None)
    with pytest.raises(FutuGatewayUnreachableError):
        listener._build_default_context()


def _mock_sdk_rows(monkeypatch, *, rows, accounts, stop=None, response=None, handler_base=None):
    class Frame:
        def __init__(self, values):
            self.values = values

        def to_dict(self, orient):
            assert orient == "records"
            return self.values

    class HandlerBase:
        def on_recv_rsp(self, _rsp):
            return 0, Frame(rows)

    class OrderBase:
        def on_recv_rsp(self, _rsp):
            return 0, Frame([])

    class Context:
        def __init__(self, **_kwargs):
            self.account_reads = 0
            self.handlers = []

        def get_acc_list(self):
            self.account_reads += 1
            return (0, Frame(accounts)) if accounts is not None else (-1, "unavailable")

        def get_sync_conn_id(self):
            return 1

        def set_sync_query_connect_timeout(self, timeout):
            assert timeout in (8, 2)
            self.connect_timeout = timeout

        def set_handler(self, handler):
            self.handlers.append(handler)

        def start(self):
            deal_handler = next(
                item for item in self.handlers
                if isinstance(item, handler_base or HandlerBase)
            )
            deal_handler.on_recv_rsp(response)
            if stop is not None:
                stop.set()

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenSecTradeContext=Context, TradeDealHandlerBase=handler_base or HandlerBase,
        TradeOrderHandlerBase=OrderBase,
        TrdEnv=SimpleNamespace(to_string2=lambda value: {0: "SIMULATE", 1: "REAL"}.get(value, "N/A")),
        TrdMarket=SimpleNamespace(to_string2=lambda value: {1: "HK", 2: "US"}.get(value, "N/A")),
    ))


def _push_response(**fields):
    return SimpleNamespace(s2c=SimpleNamespace(header=SimpleNamespace(
        HasField=lambda key: key in fields, **fields,
    )))


@pytest.mark.parametrize("physical,environment", [(123, "REAL"), (456, "SIMULATE")])
def test_push_header_selects_exact_visible_account_before_conversion(monkeypatch, physical, environment):
    response = _push_response(accID=physical, trdEnv=1 if environment == "REAL" else 0)
    row = {"deal_id": "fill-1", "order_id": "order-1", "trd_env": environment}
    _mock_sdk_rows(monkeypatch, rows=[row], response=response, accounts=[
        {"acc_id": "123", "trd_env": "REAL"}, {"acc_id": "456", "trd_env": "SIMULATE"},
    ])
    seen = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)
    listener.start()
    assert seen == [{**row, "acc_id": str(physical), "environment": environment,
                     "broker_account_id": f"futu:{environment}:{physical}",
                     "external_id_namespace": "futu.deal", "external_order_namespace": "futu.order",
                     "_trade_intake_push_header": {"accID": physical, "trdEnv": 1 if environment == "REAL" else 0}}]


@pytest.mark.parametrize("header,row,accounts,error", [
    ({"accID": 123, "trdEnv": 1}, {"acc_id": "456"}, [{"acc_id": "123", "trd_env": "REAL"}], "conflict:push_physical_account"),
    ({"accID": 123, "trdEnv": 1}, {"trd_env": "SIMULATE"}, [{"acc_id": "123", "trd_env": "REAL"}], "conflict:push_trd_env"),
    ({"accID": 123, "trdEnv": 0}, {}, [{"acc_id": "123", "trd_env": "REAL"}], "conflict:push_trd_env"),
    ({"accID": 123, "trdEnv": 1}, {}, [], "missing:source_account_environment"),
    ({"accID": 123, "trdEnv": 1}, {}, None, "missing:source_account_environment"),
    ({"trdEnv": 1}, {"acc_id": "123"}, [{"acc_id": "123", "trd_env": "REAL"}], "missing:push_header_physical_account"),
    ({"accID": 123}, {}, [{"acc_id": "123", "trd_env": "REAL"}], "missing:push_header_environment"),
    ({"accID": 0, "trdEnv": 1}, {}, [], "invalid:push_header_physical_account"),
    ({"accID": "123", "trdEnv": 1}, {}, [], "invalid:push_header_physical_account"),
    ({"accID": 123, "trdEnv": 7}, {}, [], "invalid:push_header_environment"),
    ({"accID": 123, "trdEnv": True}, {}, [], "invalid:push_header_environment"),
    ({"accID": 123, "trdEnv": 1}, {"acc_id": "123.0"}, [], "invalid:push_physical_account"),
])
def test_push_header_rejects_missing_invalid_conflicting_identity(monkeypatch, header, row, accounts, error):
    row = {"deal_id": "fill-1", **row}
    _mock_sdk_rows(monkeypatch, rows=[row], accounts=accounts, response=_push_response(**header))
    seen = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)
    listener.start()
    assert len(seen) == 1
    assert {key: seen[0][key] for key in row} == row
    assert error in seen[0]["_trade_intake_source_identity_errors"]
    assert seen[0]["_trade_intake_push_header"] == header
    assert "broker_account_id" not in seen[0]


def test_real_sdk_protobuf_header_survives_dataframe_conversion(monkeypatch, tmp_path):
    import os.path

    # Importing the SDK opens its logger; keep even that I/O in test storage.
    join = os.path.join
    monkeypatch.setattr(os.path, "join", lambda *parts: str(tmp_path / "sdk-log")
                        if parts[-1:] == (".com.futunn.FutuOpenD/Log",) else join(*parts))
    futu = pytest.importorskip("futu")
    from futu.common.pb import Trd_UpdateOrderFill_pb2

    response = Trd_UpdateOrderFill_pb2.Response()
    response.retType = 0
    response.s2c.header.accID = 123
    response.s2c.header.trdEnv = 1
    response.s2c.header.trdMarket = 2
    deal = response.s2c.orderFill
    deal.fillID = 321
    deal.fillIDEx = "321"
    deal.orderIDEx = "order-1"
    deal.trdSide = 1
    deal.code = "NVDA"
    deal.name = "NVIDIA"
    deal.qty = 1
    deal.price = 100
    deal.createTime = "2026-09-09 10:00:00"
    deal.secMarket = 2
    assert response.IsInitialized(), response.FindInitializationErrors()
    ret, frame = futu.TradeDealHandlerBase().on_recv_rsp(response)
    assert ret == 0
    assert "acc_id" not in frame.columns
    _mock_sdk_rows(monkeypatch, rows=None, accounts=[{"acc_id": "123", "trd_env": "REAL"}],
                   response=response, handler_base=futu.TradeDealHandlerBase)
    seen = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)
    listener.start()
    assert len(seen) == 1
    assert seen[0]["acc_id"] == "123"
    assert seen[0]["broker_account_id"] == "futu:REAL:123"
    assert "_trade_intake_source_identity_errors" not in seen[0]


def test_real_sdk_order_push_keeps_header_account_for_refresh_hint(monkeypatch, tmp_path):
    import os.path

    join = os.path.join
    monkeypatch.setattr(os.path, "join", lambda *parts: str(tmp_path / "sdk-log")
                        if parts[-1:] == (".com.futunn.FutuOpenD/Log",) else join(*parts))
    futu = pytest.importorskip("futu")
    from futu.common.pb import Trd_UpdateOrder_pb2

    response = Trd_UpdateOrder_pb2.Response()
    response.retType = 0
    response.s2c.header.accID = 123
    response.s2c.header.trdEnv = 1
    response.s2c.header.trdMarket = 1
    order = response.s2c.order
    order.orderID = 321
    order.orderIDEx = "o1"
    order.trdSide = 1
    order.orderType = 5
    order.orderStatus = 11
    order.code = "03690"
    order.name = "Meituan"
    order.qty = 1
    order.price = 2
    order.createTime = "2026-09-09 10:00:00"
    order.updateTime = "2026-09-09 10:00:01"
    order.secMarket = 1
    order.fillQty = 1
    assert response.IsInitialized(), response.FindInitializationErrors()
    _mock_sdk_rows(
        monkeypatch, rows=None, accounts=[{"acc_id": "123", "trd_env": "REAL"}],
        response=response, handler_base=futu.TradeDealHandlerBase,
    )
    import sys
    sdk = sys.modules["futu"]
    sdk.TradeOrderHandlerBase = futu.TradeOrderHandlerBase
    seen = []
    listener = OpenDTradePushListener(
        host="127.0.0.1", port=11111, on_deal=lambda _row: None,
        on_order_hint=seen.append,
    )
    ctx, _deal_handler = listener._build_default_context()
    listener._order_handler.on_recv_rsp(response)
    assert ctx.account_reads == 1
    assert seen == [{"futu_account_id": "123", "environment": "REAL",
                     "market": "HK", "order_id": "o1"}]


def test_start_wait_hook_runs_repeatedly_before_initialization_and_stops(monkeypatch):
    from src.infrastructure.futu_trade_push import TradeIntakeStartCancelled

    constructed = threading.Event()
    release_constructor = threading.Event()
    worker_finished = threading.Event()
    stop = threading.Event()
    calls = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=lambda _: None)

    def build(*, on_init_connect_error=None):
        constructed.set()
        try:
            assert release_constructor.wait(5)
            raise RuntimeError("test constructor released")
        finally:
            worker_finished.set()

    def on_wait():
        assert constructed.is_set()
        assert not release_constructor.is_set()
        assert not stop.is_set()
        calls.append(len(calls))
        if len(calls) == 3:
            stop.set()

    monkeypatch.setattr(listener, "_build_default_context", build)
    try:
        with pytest.raises(TradeIntakeStartCancelled):
            listener.start(cancel_event=stop, on_wait=on_wait)
        assert calls == [0, 1, 2]
    finally:
        release_constructor.set()
        assert worker_finished.wait(2)


def test_push_binds_only_matching_account_snapshot_and_preserves_order_alias(monkeypatch):
    row = {"acc_id": "000123", "deal_id": "fill-1", "orderID": "order-1", "trd_env": "TrdEnv.REAL"}
    _mock_sdk_rows(monkeypatch, rows=[row], accounts=[{"acc_id": "000123", "trd_env": "REAL"}])
    seen = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)
    ctx, handler = listener._build_default_context()
    handler.on_recv_rsp(None)
    assert ctx.account_reads == 1
    assert seen == [{**row, "environment": "REAL", "broker_account_id": "futu:REAL:000123",
                     "external_id_namespace": "futu.deal", "external_order_namespace": "futu.order"}]
    assert "environment" not in row


@pytest.mark.parametrize("field,value", [
    ("environment", "SIMULATE"), ("trd_env", "TrdEnv.SIMULATE"),
    ("broker_account_id", "futu:SIMULATE:123"),
    ("external_id_namespace", "other.deal"), ("execution_id_namespace", "other.deal"),
    ("external_order_namespace", "other.order"), ("order_id_namespace", "other.order"),
])
def test_push_known_identity_conflicts_are_retained_without_silent_overwrite(monkeypatch, field, value):
    row = {"acc_id": "123", "deal_id": "fill-1", "order_id": "order-1", field: value}
    _mock_sdk_rows(monkeypatch, rows=[row], accounts=[{"acc_id": "123", "trd_env": "REAL"}])
    seen = []
    listener = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)
    _ctx, handler = listener._build_default_context()
    handler.on_recv_rsp(None)
    assert len(seen) == 1
    assert {key: seen[0][key] for key in row} == row
    assert f"conflict:push_{field}" in seen[0]["_trade_intake_source_identity_errors"]
    assert seen[0]["_trade_intake_source_account_evidence"]["environment"] == "REAL"


@pytest.mark.parametrize("row,accounts,error", [
    ({"deal_id": "fill-1"}, [{"acc_id": "123", "trd_env": "REAL"}], "missing:push_physical_account"),
    ({"deal_id": "fill-1", "account": "lx"}, [{"acc_id": "123", "trd_env": "REAL"}], "missing:push_physical_account"),
    ({"deal_id": "fill-1", "acc_id": "123"}, None, "missing:source_account_environment"),
    ({"deal_id": "fill-1", "acc_id": "123", "futu_account_id": "456"}, [], "conflict:push_physical_account"),
    ({"deal_id": "fill-1", "acc_id": "123"}, [{"acc_id": "123", "trd_env": "REAL"}, {"acc_id": "123", "trd_env": "SIMULATE"}], "conflict:source_account_environment"),
])
def test_push_missing_or_ambiguous_physical_binding_is_not_inferred(monkeypatch, row, accounts, error):
    _mock_sdk_rows(monkeypatch, rows=[row], accounts=accounts)
    seen = []
    _ctx, handler = OpenDTradePushListener(host="127.0.0.1", port=11111, on_deal=seen.append)._build_default_context()
    handler.on_recv_rsp(None)
    assert len(seen) == 1
    assert {key: seen[0][key] for key in row} == row
    assert error in seen[0]["_trade_intake_source_identity_errors"]
    assert "environment" not in seen[0]
    assert "broker_account_id" not in seen[0]


@pytest.mark.parametrize("row", [
    {"deal_id": "fill-1", "code": "US.NVDA260918P100000"},
    {"deal_id": "fill-1", "acc_id": "123", "trd_env": "SIMULATE", "code": "US.NVDA260918P100000"},
])
def test_real_listener_source_loop_keeps_rejected_push_in_durable_review(monkeypatch, tmp_path, capsys, row):
    import json
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades import auto_intake

    stop = threading.Event()
    _mock_sdk_rows(monkeypatch, rows=[row], accounts=[{"acc_id": "123", "trd_env": "REAL"}], stop=stop)
    monkeypatch.setattr(auto_intake, "open_broker_trade_history_port", lambda *a, **kwargs: SimpleNamespace(close=lambda: None))
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    authoritative = tmp_path / "ledger.sqlite3.trade_intake_inbox.sqlite3"
    source = {"id": "lx", "account": "lx", "host": "127.0.0.1", "port": 11111,
              "state_path": tmp_path / "state.json", "audit_path": tmp_path / "audit.jsonl",
              "status_path": tmp_path / "status.json", "inbox_path": authoritative,
              "account_mapping": {"123": "lx"}, "futu_account_ids": ["123"],
              "backfill": {"enabled": False}, "settlement_observation": {"enabled": False}}
    result = auto_intake._run_listener_source_loop(
        source=source, repo=repo, cfg={}, cfg_path=tmp_path / "config.json", runtime_root=tmp_path,
        runtime_root_source="test", intake_cfg={"enabled": True, "mode": "apply", "backfill": {"enabled": False}},
        apply_changes=True, receipt_callback=lambda _context: pytest.fail("rejected push must not send"),
        process_lock=threading.RLock(), stop_event=stop,
    )
    assert result == 0
    assert repo.list_trade_events() == []
    with sqlite3.connect(authoritative) as conn:
        stored = conn.execute("SELECT payload_json, status, broker_deal_key FROM trade_inbox").fetchall()
    assert len(stored) == 1
    payload = json.loads(stored[0][0])
    assert {key: payload[key] for key in row} == row
    assert stored[0][1:] == ("identity_needs_review", None)
    assert "futu_account_id" not in payload
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["inbox"]["identity_attention"][0]["deal_id"] == "fill-1"
    output = capsys.readouterr()
    assert "TRADE_INTAKE_IDENTITY_REVIEW_REQUIRED" in output.out + output.err

    stop = threading.Event()
    _mock_sdk_rows(monkeypatch, rows=[], accounts=[], stop=stop)
    assert auto_intake._run_listener_source_loop(
        source=source, repo=repo, cfg={}, cfg_path=tmp_path / "config.json", runtime_root=tmp_path,
        runtime_root_source="test", intake_cfg={"enabled": True, "mode": "apply", "backfill": {"enabled": False}},
        apply_changes=True, receipt_callback=lambda _context: pytest.fail("quarantine must not send on restart"),
        process_lock=threading.RLock(), stop_event=stop,
    ) == 0
    restarted = json.loads((tmp_path / "status.json").read_text())
    assert restarted["inbox"]["identity_attention"] == status["inbox"]["identity_attention"]
    assert repo.list_trade_events() == []


def test_push_keeps_provider_fill_revision_dropped_by_sdk_dataframe(monkeypatch) -> None:
    row = {"acc_id": "123", "deal_id": "fill-revision", "order_id": "order-1"}
    response = _push_response(accID=123, trdEnv=1)
    response.s2c.orderFill = SimpleNamespace(
        HasField=lambda name: name == "updateTimestamp", updateTimestamp=1700000000.25,
    )
    _mock_sdk_rows(monkeypatch, rows=[row], response=response,
                   accounts=[{"acc_id": "123", "trd_env": "REAL"}])
    seen = []
    _ctx, handler = OpenDTradePushListener(
        host="127.0.0.1", port=11111, on_deal=seen.append
    )._build_default_context()
    handler.on_recv_rsp(response)
    assert seen[0]["update_timestamp"] == 1700000000.25
    assert "update_timestamp" not in row


def test_order_push_on_same_context_only_emits_bound_refresh_hint(monkeypatch) -> None:
    class Frame:
        def __init__(self, rows):
            self.rows = rows

        def to_dict(self, orient):
            assert orient == "records"
            return self.rows

    class DealBase:
        def on_recv_rsp(self, _response):
            return 0, Frame([])

    class OrderBase:
        row = {"order_id": "o1", "dealt_qty": 5, "trd_env": "REAL", "trd_market": "HK"}

        def on_recv_rsp(self, _response):
            return 0, Frame([self.row])

    class Context:
        instances = []

        def __init__(self, **_kwargs):
            self.handlers = []
            type(self).instances.append(self)

        def get_acc_list(self):
            return 0, Frame([{"acc_id": "123", "trd_env": "REAL"}])

        def get_sync_conn_id(self):
            return 1

        def set_sync_query_connect_timeout(self, _timeout):
            pass

        def set_handler(self, handler):
            self.handlers.append(handler)

        def start(self):
            pass

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenSecTradeContext=Context, TradeDealHandlerBase=DealBase,
        TradeOrderHandlerBase=OrderBase,
        TrdEnv=SimpleNamespace(to_string2=lambda value: {1: "REAL", 0: "SIMULATE"}[value]),
        TrdMarket=SimpleNamespace(to_string2=lambda value: {1: "HK", 2: "US"}[value]),
    ))
    hints = []
    listener = OpenDTradePushListener(
        host="127.0.0.1", port=11111, on_deal=lambda _row: None,
        on_order_hint=hints.append,
    )
    listener.start()
    assert len(Context.instances) == 1
    assert len(Context.instances[0].handlers) == 2
    order_handler = next(item for item in Context.instances[0].handlers if isinstance(item, OrderBase))
    order_handler.on_recv_rsp(_push_response(accID=123, trdEnv=1, trdMarket=1))
    order_handler.on_recv_rsp(_push_response(accID=456, trdEnv=1, trdMarket=1))
    order_handler.on_recv_rsp(_push_response(accID=123, trdEnv=1, trdMarket=2))
    OrderBase.row = {**OrderBase.row, "acc_id": "456"}
    order_handler.on_recv_rsp(_push_response(accID=123, trdEnv=1, trdMarket=1))
    assert hints == [{"futu_account_id": "123", "environment": "REAL", "market": "HK", "order_id": "o1"}]
    listener.close()

    def reject_order(self, handler):
        return -1 if isinstance(handler, OrderBase) else 0

    monkeypatch.setattr(Context, "set_handler", reject_order)
    listener = OpenDTradePushListener(
        host="127.0.0.1", port=11111, on_deal=lambda _row: None,
        on_order_hint=hints.append,
    )
    with pytest.raises(RuntimeError, match="order push handler registration failed"):
        listener.start()
    listener.close()
