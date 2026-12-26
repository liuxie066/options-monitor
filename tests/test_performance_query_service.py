from src.application import query_cursor
from argparse import Namespace
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
from threading import Thread

import pytest

from src.application.agent_tool_contracts import AgentToolError
from src.application.performance.query_contracts import PerformanceQueryError
from src.application.agent_tools import materialization_impl, positions
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import query, query_http
from src.application.tool_execution import execute_tool
from src.infrastructure import option_performance_client as client
from src.interfaces.cli import option_performance
from test_performance_service_v2 import _event


TOKEN = "isolated-performance-test-token"
QUERY = {"period": "month", "month": "2026-09", "config_key": "us"}


@contextmanager
def _running(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
        assert not thread.is_alive()


@pytest.fixture
def service(tmp_path, monkeypatch, request):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)
    path = tmp_path / "output_shared/state/option_positions.sqlite3"
    writer = SQLiteOptionPositionsRepository(path)
    for n in range(3):
        event = _event(f"open-{n}", "open", "2026-09-01T10:00:00")
        if getattr(request, "param", None) == "explicit_csp":
            event = replace(event, raw_payload={**event.raw_payload, "strategy": "csp"})
        writer.upsert_trade_event(
            replace(event, lot_id=f"lot-{n}", contract_key=replace(event.contract_key, underlying_symbol=f"TEST{n}"))
        )
        close = _event(f"close-{n}", "close", "2026-09-02T10:00:00", target_lot_id=f"lot-{n}")
        if getattr(request, "param", False) is True:
            from test_performance_weighted_reducer import _event as economic_event
            close = economic_event(f"close-{n}", "close", "2026-09-02T10:00:00",
                                   target_lot_id=f"lot-{n}", price=0, close_type="cause_pending")
        writer.upsert_trade_event(replace(close, contract_key=replace(close.contract_key, underlying_symbol=f"TEST{n}")))
    cfg = {"accounts": ["lx", "sy"], "portfolio": {}}
    monkeypatch.setattr(query_http, "load_runtime_config", lambda **kw: (tmp_path / "config.us.json", cfg))
    monkeypatch.setattr(
        query_http, "resolve_public_data_config_path", lambda *args: tmp_path / "portfolio.runtime.json"
    )
    server = query_http.create_performance_query_server(
        config_key="us", config_path=tmp_path / "config.us.json", token=TOKEN, port=0
    )
    with _running(server) as url:
        yield url, writer, path, cfg


def _request(url, payload, *, token=TOKEN, method="POST", path=client.QUERY_PATH, headers=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    connection = HTTPConnection("127.0.0.1", int(url.rsplit(":", 1)[1]), timeout=3)
    try:
        connection.request(
            method,
            path,
            body=body,
            headers=headers or {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _remote(url, payload=QUERY):
    return client.query_option_performance(payload, url=url, token=TOKEN)


def _forbid(*args, **kwargs):
    raise AssertionError("service consumer entered a local dependency")


@pytest.mark.parametrize("service", [False, True], indirect=True)
def test_real_client_cli_tool_and_bot_use_the_canonical_result(service, monkeypatch, request):
    pending = request.node.callspec.params["service"]
    url, writer, path, cfg = service
    data, warnings, meta = _remote(url, {**QUERY, "include_rows": True})
    with writer._connect() as conn:
        before = list(conn.iterdump())
    expected, _, _ = query.option_performance_report_tool(
        {**QUERY, "include_rows": True},
        load_runtime_config=lambda **kw: (path.parent / "config.us.json", cfg),
        resolve_public_data_config_path=lambda *args: path.parent / "portfolio.runtime.json",
        normalize_broker=positions.normalize_broker,
        resolve_option_positions_repo=lambda **kw: (path, writer),
        build_option_period_performance=positions.build_option_period_performance,
        repo_base=lambda: path.parent,
        mask_path=lambda p: "<bound-runtime>",
    )
    assert data == expected and warnings == []
    assert data["schema_version"] == "option_performance.report.v4"
    amount = 600 if pending else 300
    assert data["terminated_option_net_income"]["by_currency"]["USD"]["amount"] == amount
    if pending:
        assert data["quality"]["status"] == "partial"
        assert "close_reason_pending" in data["quality"]["missing"]
        assert data["sell_option_win_rate"]["rate"] is None
        assert data["option_return"]["by_currency"]["USD"]["rate"] is not None
        assert data["terminated_option_net_income"]["by_currency"]["USD"]["status"] == "observed"
        assert data["terminated_option_net_income"]["cny_total"]["amount"] == 4200
        assert all(row["terminated_option_net_income"] == 200 and row["status"] == "partial"
                   for row in data["rows"])
        for dimension in ("accounts", "symbols"):
            rows = data["breakdowns"][dimension]
            assert sum(row["terminated_option_net_income"]["by_currency"]["USD"]["amount"] for row in rows) == amount
            assert all(row["option_return"]["by_currency"]["USD"]["rate"] is not None for row in rows)
    status, envelope = _request(url, QUERY)
    assert status == 200
    assert envelope["schema_version"] == "option_performance.api.v1"
    assert envelope["data"]["schema_version"] == data["schema_version"]
    assert str(path) not in json.dumps(meta)
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    for owner in (positions, option_performance):
        for name in (
            "load_runtime_config",
            "resolve_public_data_config_path",
            "open_performance_query_ledger_from_data_config",
            "build_option_period_performance",
            "repo_base",
        ):
            monkeypatch.setattr(owner, name, _forbid)
    assert positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**QUERY, "include_rows": True})[0] == expected
    args = Namespace(
        option_performance_command="report",
        config_key="us",
        config_path=None,
        data_config=None,
        account=None,
        broker=None,
        period="month", basis="terminated",
        month="2026-09",
        year=None,
        as_of_date=None,
        include_rows=True,
    )
    assert option_performance.handle_option_performance_command(args) == expected
    with query.option_performance_report_now_ms(1):
        response = execute_tool("option_performance_report", QUERY)
    assert response["ok"] and response["data"]["terminated_option_net_income"] == expected["terminated_option_net_income"]
    from src.application.bot.control.renderer import render_canonical_tool_result

    rendered = render_canonical_tool_result(renderer_key="option_performance", tool_result=response,
                                             data=response["data"])
    assert f"USD 合计 {amount:.2f}" in rendered
    if pending:
        assert "close_reason_pending" in rendered
    for key in ("schema_version", "metric_semantics", "basis"):
        assert response["data"][key] == expected[key]
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize(
    "payload,status,code",
    [
        ({**QUERY, "config_key": "hk"}, 403, "SCOPE_ERROR"),
        ({**QUERY, "account": "unknown"}, 403, "SCOPE_ERROR"),
        ({**QUERY, "config_path": "/private/data"}, 400, "INPUT_ERROR"),
        ({**QUERY, "data_config": "/private/data"}, 400, "INPUT_ERROR"),
        ({**QUERY, "now_ms": 1}, 400, "INPUT_ERROR"),
        ({**QUERY, "include_rows": "true"}, 400, "INPUT_ERROR"),
        ({**QUERY, "account": []}, 400, "INPUT_ERROR"),
        ({**QUERY, "limit": True}, 400, "INPUT_ERROR"),
        ([], 400, "INPUT_ERROR"),
        (b"{", 400, "INPUT_ERROR"),
        (b'{"year": NaN}', 400, "INPUT_ERROR"),
        (b'{"account":"lx","account":"sy"}', 400, "INPUT_ERROR"),
        (b" " * (client.MAX_REQUEST_BYTES + 1), 400, "INPUT_ERROR"),
    ],
)
def test_server_rejects_invalid_requests_before_ledger_reads(service, monkeypatch, payload, status, code):
    url, _, _, _ = service
    monkeypatch.setattr(query_http, "build_option_period_performance", _forbid)
    actual, response = _request(url, payload)
    assert actual == status and response["error"]["code"] == code
    assert TOKEN not in json.dumps(response)


@pytest.mark.parametrize("token", ["", "wrong"])
def test_invalid_auth_rejects_without_query(service, monkeypatch, token):
    monkeypatch.setattr(query_http, "build_option_period_performance", _forbid)
    status, response = _request(service[0], QUERY, token=token)
    assert status == 401 and response["error"]["code"] == "AUTH_ERROR"


@pytest.mark.parametrize("method,path,status", [("GET", client.QUERY_PATH, 405), ("POST", "/other", 404)])
def test_exact_route_and_method(service, method, path, status):
    assert _request(service[0], QUERY, method=method, path=path)[0] == status


def test_read_failures_and_unhandled_errors_are_distinct_and_sanitized(service, monkeypatch):
    url, _, path, _ = service
    monkeypatch.setattr(
        query_http,
        "build_option_period_performance",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(str(path) + TOKEN)),
    )
    status, body = _request(url, QUERY)
    assert status == 500 and body["error"]["code"] == "INTERNAL_ERROR"
    assert str(path) not in json.dumps(body) and TOKEN not in json.dumps(body)


def test_missing_ledger_returns_read_error_and_does_not_create(service):
    url, _, path, _ = service
    path.unlink()
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(url)
    assert exc.value.code == "READ_ERROR" and exc.value.details["reason_codes"] == ["ledger_read_failed"]
    assert not path.exists()


def test_cursor_keeps_server_time_and_detects_source_change(service, monkeypatch):
    from datetime import datetime, timezone

    url, writer, _, _ = service
    fixed = int(datetime(2026, 9, 2, 12, tzinfo=timezone.utc).timestamp() * 1000)

    class Clock(datetime):
        instant = fixed

        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(cls.instant / 1000, tz=tz)

    monkeypatch.setattr(query, "datetime", Clock)
    from src.application.agent_tools import project_reader

    monkeypatch.setattr(query_cursor, "_key", lambda: "isolated-cursor-key")
    request = {**QUERY, "view": "rows", "limit": 1}
    first = _remote(url, request)[0]
    assert first["pagination"]["has_more"] and first["next_cursor"]
    Clock.instant += 86400000
    second = _remote(url, {**request, "cursor": first["next_cursor"]})[0]
    assert first["period"] == second["period"]
    assert first["rows"][0]["fact_id"] != second["rows"][0]["fact_id"]
    writer.upsert_trade_event(replace(_event("new", "open", "2026-09-02T10:00:00"), lot_id="lot-new"))
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(url, {**request, "cursor": second["next_cursor"]})
    assert exc.value.code == "READ_ERROR" and exc.value.message == "source_changed"


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:1",
        "http://example.com:1",
        "http://127.0.0.1:1/",
        "http://test-user@127.0.0.1:1",
        "http://127.0.0.1:1?q=x",
        "http://127.0.0.1:1#x",
        "http://127.0.0.1",
    ],
)
def test_client_rejects_non_loopback_or_ambiguous_origins(url):
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(url)
    assert exc.value.code == "INPUT_ERROR"


def test_unavailable_service_never_falls_back(monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    deps = {
        name: _forbid
        for name in (
            "load_runtime_config",
            "resolve_public_data_config_path",
            "normalize_broker",
            "resolve_option_positions_repo",
            "build_option_period_performance",
            "repo_base",
            "mask_path",
        )
    }
    with pytest.raises(PerformanceQueryError) as exc:
        materialization_impl.option_performance_report_tool(QUERY, **deps)
    assert exc.value.code == "SERVICE_ERROR"
    assert exc.value.details["reason_codes"] == ["service_unavailable"]


@pytest.mark.parametrize(
    "body,status",
    [
        (b"not json", 200),
        (b"{}", 200),
        (json.dumps({"schema_version": "old", "ok": True, "data": {}, "meta": {}, "warnings": []}).encode(), 200),
        (
            json.dumps(
                {"schema_version": client.API_VERSION, "ok": True, "data": {}, "meta": {}, "warnings": []}
            ).encode(),
            503,
        ),
        (
            json.dumps(
                {"schema_version": client.API_VERSION, "ok": False, "error": {"code": "READ_ERROR", "message": "x"}}
            ).encode(),
            200,
        ),
        (b"x" * (client.MAX_RESPONSE_BYTES + 1), 200),
        (b"{}", 302),
    ],
    ids=["invalid-json", "missing-schema", "legacy-schema", "status-mismatch",
         "error-status-mismatch", "oversized-response", "redirect"],
)
def test_client_rejects_bad_envelopes_and_redirects(body, status):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Location", "http://example.com/")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with _running(HTTPServer(("127.0.0.1", 0), Handler)) as url:
        with pytest.raises(PerformanceQueryError) as exc:
            _remote(url)
        assert exc.value.details["reason_codes"] == ["service_protocol_invalid"]


def _service_page_response(monkeypatch, data, request_payload, *, token, allow_nan, direct=False):
    origin = "http://127.0.0.1:1"
    envelope = {"schema_version": client.API_VERSION, "ok": True,
                "data": data, "meta": {}, "warnings": []}
    raw = json.dumps(envelope, allow_nan=allow_nan).encode("utf-8")
    requests, local_reads = [], []

    class Response(BytesIO):
        code = 200

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            return Response(raw)

    def forbidden_local_read(*args, **kwargs):
        local_reads.append((args, kwargs))
        raise AssertionError("service response must not fall back to local report dependencies")

    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", origin)
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", token)
    monkeypatch.setattr(client, "build_opener", lambda *handlers: Opener())
    for name in (
        "load_runtime_config", "resolve_public_data_config_path",
        "open_performance_query_ledger_from_data_config", "build_option_period_performance", "repo_base",
    ):
        monkeypatch.setattr(positions, name, forbidden_local_read)
    response = (
        client.query_option_performance(request_payload, url=origin, token=token)
        if direct else execute_tool("option_performance_report", request_payload)
    )
    evidence = json.dumps({
        "input": request_payload, "http_status": 200, "wire_envelope": envelope,
        "public_output": response, "local_calls": [True for _ in local_reads],
        "transport_calls": [{"url": request.full_url, "method": request.get_method(),
                             "payload": json.loads(request.data), "timeout": timeout}
                            for request, timeout in requests],
    }, ensure_ascii=False, sort_keys=True)
    assert local_reads == [], evidence
    assert len(requests) == 1, evidence
    request, timeout = requests[0]
    assert request.full_url == origin + client.QUERY_PATH, evidence
    assert request.get_method() == "POST", evidence
    assert request.get_header("Authorization") == "Bearer " + token, evidence
    assert timeout == client.CLIENT_TIMEOUT_SECONDS, evidence
    assert json.loads(request.data) == request_payload, evidence
    return response, evidence


def _execute_service_page(monkeypatch, data, *, view, payload=None, direct=False):
    request_payload = {**QUERY, **(payload or {})}
    if view is not None:
        request_payload["view"] = view
    return _service_page_response(
        monkeypatch, data, request_payload, token=TOKEN, allow_nan=True, direct=direct,
    )[0]


@pytest.mark.parametrize("view", ["rows", "summary", "breakdowns"])
def test_public_tool_rejects_incomplete_service_pages(monkeypatch, view):
    response = _execute_service_page(monkeypatch, {"view": view}, view=view)
    assert response["ok"] is False
    assert response["error"]["code"] == "SERVICE_ERROR"
    assert response["error"]["details"]["reason_codes"] == ["service_protocol_invalid"]


@pytest.mark.parametrize("view,field,value", [
    ("rows", "rows", None),
    ("rows", "rows", {}),
    ("rows", "rows", [None]),
    ("rows", "pagination", None),
    ("rows", "pagination.has_more", "yes"),
    ("rows", "pagination.returned_count", True),
    ("rows", "pagination.page_cursor", 23),
    ("rows", "next_cursor", 17),
    ("rows", "source", []),
    ("rows", "period", None),
    ("summary", "scope", []),
    ("summary", "coverage", None),
    ("summary", "freshness", []),
    ("summary", "quality", "ready"),
    ("summary", "metric_semantics", []),
    ("summary", "breakdowns", []),
    ("summary", "breakdowns", {"symbols": None}),
    ("summary", "option_return", []),
    ("breakdowns", "rows", [1]),
    ("breakdowns", "group_by", "accounts"),
])
def test_public_tool_rejects_malformed_service_pages(service, monkeypatch, view, field, value):
    page = _remote(service[0], {**QUERY, "view": view})[0]
    if "." in field:
        parent, key = field.split(".")
        page[parent][key] = value
    else:
        page[field] = value
    response = _execute_service_page(monkeypatch, page, view=view)
    assert response["ok"] is False
    assert response["error"]["code"] == "SERVICE_ERROR"
    assert response["error"]["details"]["reason_codes"] == ["service_protocol_invalid"]


@pytest.mark.parametrize("view,field", [
    ("summary", "view"), ("rows", "view"), ("breakdowns", "view"),
    ("rows", "rows"), ("rows", "pagination"), ("rows", "source"), ("rows", "next_cursor"),
    ("summary", "basis"), ("summary", "terminated_option_net_income"),
    ("summary", "sell_option_win_rate"), ("summary", "buy_option_win_rate"),
    ("summary", "option_return"), ("summary", "daily_occupied_capital"),
    ("summary", "breakdowns"), ("breakdowns", "group_by"),
])
def test_public_tool_rejects_missing_service_fields(service, monkeypatch, view, field):
    page = _remote(service[0], {**QUERY, "view": view})[0]
    del page[field]
    response = _execute_service_page(monkeypatch, page, view=view)
    assert response["ok"] is False
    assert response["error"]["code"] == "SERVICE_ERROR"
    assert response["error"]["details"]["reason_codes"] == ["service_protocol_invalid"]


@pytest.mark.parametrize("requested,returned", [("rows", "summary"), ("summary", "rows")])
def test_public_tool_rejects_service_view_mismatch(service, monkeypatch, requested, returned):
    page = _remote(service[0], {**QUERY, "view": returned})[0]
    response = _execute_service_page(monkeypatch, page, view=requested)
    assert response["ok"] is False
    assert response["error"]["code"] == "SERVICE_ERROR"
    assert response["error"]["details"]["reason_codes"] == ["service_protocol_invalid"]


@pytest.mark.parametrize("view,extra", [
    (None, {}), (None, {"group_by": "accounts"}), (None, {"limit": 1}),
    ("summary", {}), ("summary", {"month": "2026-08"}), ("summary", {"include_rows": True}),
    ("rows", {}), ("rows", {"month": "2026-08"}), ("rows", {"limit": 1}),
    ("breakdowns", {}), ("breakdowns", {"month": "2026-08"}), ("breakdowns", {"limit": 1}),
    ("breakdowns", {"group_by": "accounts"}),
])
def test_public_tool_accepts_canonical_service_pages(service, monkeypatch, view, extra):
    payload = {**QUERY, **extra}
    if view is not None:
        payload["view"] = view
    page = _remote(service[0], payload)[0]
    if view in {"rows", "breakdowns"} and extra.get("month") == "2026-08":
        assert page["rows"] == []
    if "limit" in extra:
        assert page["pagination"]["has_more"] is True
    response = _execute_service_page(monkeypatch, page, view=view, payload=payload)
    assert response["ok"] is True


@pytest.mark.parametrize("view", [None, "summary", "rows", "breakdowns"])
def test_client_preserves_service_page_extensions(service, monkeypatch, view):
    payload = dict(QUERY)
    if view is not None:
        payload["view"] = view
    page = _remote(service[0], payload)[0]
    page["future_field"] = {"supported": True}
    if "pagination" in page:
        page["pagination"]["future_field"] = "preserved"
    data, warnings, meta = _execute_service_page(monkeypatch, page, view=view, direct=True)
    assert data == page
    assert warnings == [] and meta == {}


def test_client_timeout_is_explicit(service, monkeypatch):
    monkeypatch.setattr(client, "CLIENT_TIMEOUT_SECONDS", 0.001)
    import time

    original = query_http.build_option_period_performance

    def slow(*args, **kw):
        time.sleep(0.05)
        return original(*args, **kw)

    monkeypatch.setattr(query_http, "build_option_period_performance", slow)
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(service[0])
    assert exc.value.details["reason_codes"] == ["service_unavailable"]


def test_missing_token_prevents_listen(monkeypatch):
    monkeypatch.setattr(query_http, "load_runtime_config", _forbid)
    with pytest.raises(PerformanceQueryError, match="TOKEN"):
        query_http.create_performance_query_server(config_key="us", config_path=Path("/never"), token="", port=0)


def test_integer_year_and_client_path_rejection(service):
    assert _remote(service[0], {"period": "year", "year": 2025})[0]["period"]["kind"] == "year"
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(service[0], {**QUERY, "data_config": "/private/server-path"})
    assert exc.value.code == "INPUT_ERROR"


def test_partial_pagination_without_existing_cursor_key(service):
    data = _remote(service[0], {**QUERY, "view": "rows", "limit": 1})[0]
    assert data["next_cursor"] is None
    assert data["continuation_status"] == "continuation_unavailable"
    assert data["coverage"]["status"] == "partial"


def test_corrupt_service_ledger_is_read_error(service):
    url, writer, _, _ = service
    with writer._connect() as conn:
        conn.execute("DROP TABLE trade_events")
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(url)
    assert exc.value.code == "READ_ERROR"


def test_public_cli_entry_routes_without_local_report_dependencies(service, monkeypatch, capsys):
    from src.interfaces.cli.main import main

    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", service[0])
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    monkeypatch.setattr(option_performance, "load_runtime_config", _forbid)
    monkeypatch.setattr(option_performance, "open_performance_query_ledger_from_data_config", _forbid)
    assert main(["option-performance", "report", "--period", "month", "--month", "2026-09"]) == 0
    assert json.loads(capsys.readouterr().out)["period"]["kind"] == "month"


def test_serve_public_entry_binds_operator_config_and_closes(monkeypatch):
    from src.interfaces.cli.main import main

    captured = {}

    class Server:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            captured["closed"] = True

        def serve_forever(self):
            raise KeyboardInterrupt

    def create(**kw):
        captured.update(kw)
        return Server()

    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    monkeypatch.setattr(query_http, "create_performance_query_server", create)
    assert (
        main(
            [
                "option-performance",
                "serve",
                "--config-key",
                "hk",
                "--config-path",
                "/isolated/config.hk.json",
                "--data-config",
                "/isolated/portfolio.runtime.json",
                "--port",
                "0",
            ]
        )
        == 0
    )
    assert captured == {
        "config_key": "hk",
        "config_path": "/isolated/config.hk.json",
        "data_config": "/isolated/portfolio.runtime.json",
        "port": 0,
        "token": TOKEN,
        "closed": True,
    }


def test_response_limit_is_a_read_failure(service, monkeypatch):
    monkeypatch.setattr(query_http, "MAX_RESPONSE_BYTES", 1000)
    with pytest.raises(PerformanceQueryError) as exc:
        _remote(service[0])
    assert exc.value.code == "READ_ERROR" and "paged" in exc.value.message


def test_existing_generated_config_startup_is_read_only(example_config_path, monkeypatch):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    server = query_http.create_performance_query_server(
        config_key="us", config_path=example_config_path, token=TOKEN, port=0
    )
    with _running(server) as url:
        with pytest.raises(PerformanceQueryError) as exc:
            _remote(url)
        assert exc.value.code == "READ_ERROR"
    assert not (example_config_path.parent / "output_shared/state/option_positions.sqlite3").exists()


def test_request_header_framing_rejects_before_read(service):
    url = service[0]
    for extra in ({"Content-Length": "9" * 5000}, {"Transfer-Encoding": "chunked"}, {"Content-Type": "text/plain"}):
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", **extra}
        status, body = _request(url, QUERY, headers=headers)
        assert status == 400 and body["error"]["code"] == "INPUT_ERROR"


@pytest.mark.parametrize("raw", [b'{"x":1e999}', b'{"x":1,"x":2}', b'{"x":Infinity}'])
def test_strict_wire_json_rejects_duplicate_and_nonfinite_numbers(raw):
    with pytest.raises(ValueError):
        client.decode_protocol_json(raw)


def test_income_control_projects_trusted_paths_and_rejects_identity_mismatch(service, monkeypatch):
    from src.application.bot import config_scope
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.contracts import BotInboundRequest, ControlCommand

    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", service[0])
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    monkeypatch.setattr(
        config_scope, "resolve_trusted_config_scope", lambda **kw: ("us", "/trusted/config.us.json", "test-authority")
    )
    command = ControlCommand("option_performance_report", {"period": "month", "month": "2026-09"})
    request = BotInboundRequest(text="/income 2026-09", sender_id="test", config_path="/trusted/config.us.json")
    result = execute_explicit_control(command, request=request, command_id="isolated-test", operation_store=None)
    assert result.ok and result.payload == QUERY
    with pytest.raises(AgentToolError) as exc:
        execute_explicit_control(
            command, request=replace(request, config_key="hk"), command_id="isolated-test", operation_store=None
        )
    assert exc.value.code == "SCOPE_ERROR"

    def fail(**kw):
        raise config_scope.BotConfigScopeError("config_missing")

    monkeypatch.setattr(config_scope, "resolve_trusted_config_scope", fail)
    with pytest.raises(AgentToolError) as exc:
        execute_explicit_control(command, request=request, command_id="isolated-test", operation_store=None)
    assert exc.value.code == "SCOPE_ERROR" and "/trusted/" not in exc.value.message


def _service_business_page(payload):
    """Produce a canonical empty page from synthetic in-memory config."""
    from src.application.performance.service import build_option_period_performance

    class Ledger:
        def list_trade_events(self):
            return []

        def list_position_lots(self):
            return []

    data, _, _ = query.option_performance_report_tool(
        payload,
        load_runtime_config=lambda **kw: (
            Path("/synthetic/config.us.json"),
            {"accounts": ["synthetic"], "portfolio": {}},
        ),
        resolve_public_data_config_path=lambda *args: Path("/synthetic/portfolio.runtime.json"),
        normalize_broker=positions.normalize_broker,
        resolve_option_positions_repo=lambda **kw: (Path("/synthetic/portfolio.runtime.json"), Ledger()),
        build_option_period_performance=build_option_period_performance,
        repo_base=lambda: Path("/synthetic"),
        mask_path=lambda path: "<synthetic>",
        now_ms=1791000000000,
    )
    return data


def _service_business_page_execute(monkeypatch, wire_data, *, payload=None):
    if payload is None:
        payload = {**QUERY, **({"view": wire_data["view"]} if "view" in wire_data else {})}
    return _service_page_response(
        monkeypatch, wire_data, payload, token="synthetic-performance-token", allow_nan=False,
    )


@pytest.mark.parametrize("view", [None, "rows", "summary", "breakdowns"])
@pytest.mark.parametrize("variant", ["zero-result", "compatible-extension", "older-body"])
def test_service_business_page_accepts_valid_empty_pages(monkeypatch, view, variant):
    from copy import deepcopy

    # Fixture signing must never consult a real credential backend.
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-performance-page-key")
    wire_data = _service_business_page({**QUERY, **({"view": view} if view else {})})
    if variant == "compatible-extension":
        wire_data["additive_future_field"] = {"accepted": True}
        wire_data["quality"]["additive_future_field"] = ["accepted"]
    elif variant == "older-body":
        for name in ("schema_version", "metric_semantics", "basis"):
            wire_data.pop(name, None)
    if variant == "older-body":
        result, evidence = _service_business_page_execute(monkeypatch, wire_data)
        assert not result["ok"] and result["error"]["code"] == "SERVICE_ERROR", evidence
        return
    expected = deepcopy(wire_data)
    if view in {"rows", "breakdowns"}:
        expected["pagination"].pop("page_cursor")
    result, evidence = _service_business_page_execute(monkeypatch, wire_data)
    assert result["ok"] is True and result["error"] is None, evidence
    assert result["data"] == expected, evidence
    assert result["warnings"] == [] and result["meta"] == {}, evidence
    if view in {None, "summary"}:
        assert result["data"]["terminated_option_net_income"]["cny_total"]["amount"] == 0, evidence
        assert all(rows == [] for rows in result["data"]["breakdowns"].values()), evidence
    else:
        assert result["data"]["rows"] == [], evidence
        assert result["data"]["pagination"]["has_more"] is False, evidence
        assert result["data"]["next_cursor"] is None, evidence


@pytest.mark.parametrize(
    "view,path,value",
    [
        pytest.param("summary", ("period",), ..., id="missing-period"),
        pytest.param("summary", ("scope",), [], id="invalid-scope"),
        pytest.param("summary", ("coverage",), None, id="null-coverage"),
        pytest.param("summary", ("freshness",), ..., id="missing-freshness"),
        pytest.param("summary", ("quality",), [], id="invalid-quality"),
        pytest.param("summary", ("terminated_option_net_income",), ..., id="missing-income"),
        pytest.param("summary", ("sell_option_win_rate",), [], id="invalid-sell-win-rate"),
        pytest.param("summary", ("buy_option_win_rate",), None, id="null-buy-win-rate"),
        pytest.param("summary", ("option_return",), ..., id="missing-return"),
        pytest.param("summary", ("daily_occupied_capital",), None, id="null-capital"),
        pytest.param("summary", ("period_option_net_cashflow",), [], id="invalid-additive-metric"),
        pytest.param("summary", ("breakdowns",), [], id="invalid-breakdown-map"),
        pytest.param("summary", ("breakdowns", "symbols"), None, id="null-breakdown-group"),
        pytest.param("summary", ("breakdowns", "symbols"), [None], id="invalid-breakdown-row"),
        pytest.param("rows", ("view",), ..., id="missing-page-view"),
        pytest.param("rows", ("view",), "unknown", id="unknown-page-view"),
        pytest.param("rows", ("view",), "summary", id="response-view-mismatch"),
        pytest.param("rows", ("rows",), ..., id="missing-page-rows"),
        pytest.param("rows", ("rows",), None, id="null-page-rows"),
        pytest.param("rows", ("rows",), {}, id="object-page-rows"),
        pytest.param("rows", ("rows",), ["invalid"], id="invalid-page-row"),
        pytest.param("rows", ("pagination",), ..., id="missing-pagination"),
        pytest.param("rows", ("pagination",), [], id="invalid-pagination"),
        pytest.param("rows", ("pagination", "offset"), ..., id="missing-offset"),
        pytest.param("rows", ("pagination", "offset"), "0", id="string-offset"),
        pytest.param("rows", ("pagination", "matched_count"), True, id="bool-matched-count"),
        pytest.param("rows", ("pagination", "matched_count"), -1, id="negative-matched-count"),
        pytest.param("rows", ("pagination", "has_more"), 0, id="integer-has-more"),
        pytest.param("rows", ("pagination", "page_cursor"), 1, id="invalid-replay-cursor"),
        pytest.param("rows", ("next_cursor",), [], id="invalid-next-cursor"),
        pytest.param("rows", ("source",), ..., id="missing-source"),
        pytest.param("rows", ("source", "content_hash"), [], id="invalid-content-hash"),
        pytest.param("breakdowns", ("group_by",), ..., id="missing-breakdown-group"),
        pytest.param("breakdowns", ("group_by",), [], id="invalid-breakdown-group"),
        pytest.param("breakdowns", ("breakdowns", "symbols"), ..., id="missing-selected-breakdown"),
    ],
)
def test_service_business_page_rejects_malformed_canonical_pages(monkeypatch, view, path, value):
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-performance-page-key")
    payload = {**QUERY, "view": view}
    wire_data = _service_business_page(payload)
    target = wire_data
    for name in path[:-1]:
        target = target[name]
    if value is ...:
        target.pop(path[-1])
    else:
        target[path[-1]] = value
    result, evidence = _service_business_page_execute(monkeypatch, wire_data, payload=payload)
    assert result["ok"] is False, evidence
    assert result["error"]["code"] == "SERVICE_ERROR", evidence
    assert result["error"]["details"]["reason_codes"] == ["service_protocol_invalid"], evidence


@pytest.mark.parametrize(
    "selectors",
    [
        {},
        {"include_rows": True},
        {"view": "summary"},
        {"limit": 1},
        {"view": "rows"},
        {"group_by": "currencies"},
        {"view": "breakdowns", "group_by": "accounts"},
    ],
)
def test_service_business_page_preserves_query_view_defaults(monkeypatch, selectors):
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-performance-page-key")
    payload = {**QUERY, **selectors}
    wire_data = _service_business_page(payload)
    result, evidence = _service_business_page_execute(monkeypatch, wire_data, payload=payload)
    assert result["ok"] is True and result["error"] is None, evidence
    assert result["data"].get("view") == wire_data.get("view"), evidence
    if selectors.get("include_rows"):
        assert result["data"]["rows"] == [], evidence


def test_service_business_page_full_report_requires_requested_rows(monkeypatch):
    payload = {**QUERY, "include_rows": True}
    wire_data = _service_business_page(payload)
    wire_data.pop("rows")
    result, evidence = _service_business_page_execute(monkeypatch, wire_data, payload=payload)
    assert result["ok"] is False, evidence
    assert result["error"]["code"] == "SERVICE_ERROR", evidence
    assert result["error"]["details"]["reason_codes"] == ["service_protocol_invalid"], evidence


@pytest.mark.parametrize("view", ["rows", "breakdowns"])
def test_service_business_page_preserves_nonempty_pagination(service, monkeypatch, view):
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-performance-page-key")
    url, writer, _, _ = service
    for index in range(3):
        event = _event(f"page-open-{index}", "open", "2026-09-01T10:00:00")
        writer.upsert_trade_event(replace(
            event,
            contract_key=replace(event.contract_key, underlying_symbol=f"SYM{index}"),
            lot_id=f"page-lot-{index}",
        ))
    payload = {**QUERY, "view": view, "limit": 1}
    count = 6
    for offset in range(count):
        data, warnings, meta = _remote(url, payload)
        assert len(data["rows"]) == 1
        assert data["pagination"]["offset"] == offset
        assert data["pagination"]["matched_count"] == count
        assert data["pagination"]["has_more"] is (offset < count - 1)
        assert data["coverage"]["omitted_count"] == count - 1
        assert warnings == [] and meta["config_path"] == "<bound-runtime>"
        if view == "breakdowns":
            assert data["breakdowns"]["symbols"] == data["rows"]
        payload = {**payload, "cursor": data["next_cursor"]}
    assert data["next_cursor"] is None


@pytest.mark.parametrize(
    "wire_data",
    [
        {"view": "rows"},
        {"view": "summary"},
        {"view": "rows", "rows": None},
        {"view": "summary", "breakdowns": []},
    ],
    ids=["original-missing-rows", "original-hollow-summary", "null-rows", "wrong-summary-breakdowns-type"],
)
def test_service_business_page_regression_success_envelope_requires_business_page(monkeypatch, wire_data):
    result, evidence = _service_business_page_execute(monkeypatch, wire_data)
    assert result["ok"] is False, evidence
    error = result.get("error") or {}
    assert error.get("code") == "SERVICE_ERROR", evidence
    assert "service_protocol_invalid" in error.get("details", {}).get("reason_codes", []), evidence
    assert result["data"] == {}, evidence


@pytest.mark.parametrize("basis,metric", [("terminated", "terminated_option_net_income"),
                                           ("cashflow", "period_option_net_cashflow"),
                                           ("opening_cohort", "option_net_cashflow")])
def test_income_basis_survives_control_service_tool_and_model(service, monkeypatch, basis, metric):
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.contracts import BotInboundRequest, ControlCommand

    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", service[0])
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
    payload = {**QUERY, "basis": basis}
    command = ControlCommand("option_performance_report", {"period": "month", "month": "2026-09", "basis": basis})
    result = execute_explicit_control(command, request=BotInboundRequest(text="/income", sender_id="test", config_key="us"),
                                      command_id="income-basis-test", operation_store=None)
    assert result.ok and result.payload == payload
    response = execute_tool("option_performance_report", {**payload, "view": "summary"})
    assert response["ok"]
    assert response["data"]["basis"] == basis and metric in response["data"]
    assert not (({"terminated_option_net_income", "period_option_net_cashflow", "option_net_cashflow"} - {metric})
                & response["data"].keys())


def test_query_server_infers_hk_from_custom_config_path_and_enforces_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)
    path = tmp_path / "output_shared/state/option_positions.sqlite3"
    writer = SQLiteOptionPositionsRepository(path)
    event = _event("open-hk", "open", "2026-09-01T10:00:00")
    writer.upsert_trade_event(replace(event, lot_id="lot-hk"))
    close = _event("close-hk", "close", "2026-09-02T10:00:00", target_lot_id="lot-hk")
    writer.upsert_trade_event(close)

    custom_hk = tmp_path / "custom.json"
    custom_hk.write_text(
        json.dumps(
            {
                "_generated": {
                    "schema_version": "runtime_config.generated.v1",
                    "source_format": "yaml",
                    "market": "hk",
                },
                "accounts": ["lx"],
                "portfolio": {
                    "account": "lx",
                    "accounts": {"lx": {"type": "futu"}},
                },
            }
        ),
        encoding="utf-8",
    )

    # Blank or missing config_path with config_key=None fails closed with INPUT_ERROR.
    for bad_path in (None, "", "   "):
        with pytest.raises(PerformanceQueryError) as caught:
            query_http.create_performance_query_server(
                config_key=None, config_path=bad_path, token=TOKEN, port=0
            )
        assert caught.value.code == "INPUT_ERROR"

    # Uninferable market after load_runtime_config fails closed with INPUT_ERROR (never defaults to "us").
    monkeypatch.setattr(
        query_http,
        "load_runtime_config",
        lambda **_kw: (tmp_path / "opaque.json", {"accounts": ["lx"], "portfolio": {}}),
    )
    with pytest.raises(PerformanceQueryError) as uninferable:
        query_http.create_performance_query_server(
            config_key=None, config_path=tmp_path / "opaque.json", token=TOKEN, port=0
        )
    assert uninferable.value.code == "INPUT_ERROR"
    monkeypatch.undo()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)

    # Non-standard filename HK config binds hk scope cleanly.
    server = query_http.create_performance_query_server(
        config_key=None, config_path=custom_hk, token=TOKEN, port=0
    )
    with _running(server) as url:
        status_hk, body_hk = _request(url, {"period": "month", "month": "2026-09", "config_key": "hk"})
        assert status_hk == 200 and body_hk["ok"] is True
        assert body_hk["data"]["scope"]["config_key"] == "hk"

        status_us, body_us = _request(url, {"period": "month", "month": "2026-09", "config_key": "us"})
        assert status_us == 403 and body_us["error"]["code"] == "SCOPE_ERROR"

        status_omitted, body_omitted = _request(url, {"period": "month", "month": "2026-09"})
        assert status_omitted == 403 and body_omitted["error"]["code"] == "SCOPE_ERROR"
