from __future__ import annotations

import io
import json
import urllib.error

import pytest

from src.adapters.pm import PortfolioManagementClient
from src.application.portfolio_management_contract import (
    API_VERSION,
    PortfolioManagementConfigError,
    PortfolioManagementHTTPError,
    PortfolioManagementProtocolError,
    resolve_portfolio_service_origin,
)


class _Response:
    def __init__(
        self,
        payload: object,
        *,
        version: str = API_VERSION,
        status: int = 200,
    ) -> None:
        self._body = json.dumps(payload).encode()
        self.headers = {"X-PM-API-Version": version}
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _size: int) -> bytes:
        return self._body


def _valuation_receipt(accounts=None) -> dict:
    resolved = list(accounts or ["lx"])
    return {
        "success": True,
        "schema_version": "portfolio.valuation_evidence.v1",
        "status": "complete",
        "freshness": {
            "status": "fresh",
            "trust_status": "trusted",
            "observed_at_utc": "2026-07-24T01:00:00Z",
            "dataset_ids": [
                "pm.holdings_quantity",
                "pm.prices",
                "pm.fx",
            ],
            "reason_codes": [],
        },
        "retrieved_at_utc": "2026-07-24T01:00:01Z",
        "scope": {"accounts": resolved, "holdings_scope": "non_futu",
            "broker_inventory": {a: {"source": "sqlite", "source_rows": 0,
                "read_at_utc": "2026-07-24T01:00:00Z", "brokers": []} for a in resolved},
            "holding_counts": {a: {"source_rows": 0, "included": 0, "zero_quantity": 0,
                "excluded_futu": 0, "excluded_unknown_broker": 0, "unsupported": 0} for a in resolved}},
        "snapshot": {
            "snapshot_id": "valuation-1",
            "observed_at": "2026-07-24T01:00:00Z",
        },
        "holdings": [],
        "quotes": [],
        "account_status": [
            {"account": account, "status": "complete", "source_rows": [],
                "holding_counts": {"source_rows": 0, "included": 0, "zero_quantity": 0,
                    "excluded_futu": 0, "excluded_unknown_broker": 0, "unsupported": 0}}
            for account in resolved
        ],
        "warnings": [],
    }


def _non_futu_receipt() -> dict:
    receipt = _valuation_receipt()
    counts = {"source_rows": 2, "included": 1, "zero_quantity": 0,
              "excluded_futu": 1, "excluded_unknown_broker": 0, "unsupported": 0}
    read_at = "2026-07-24T01:00:00Z"
    receipt["scope"].update({
        "holdings_scope": "non_futu", "holding_counts": {"lx": counts},
        "broker_inventory": {"lx": {"source": "sqlite", "source_rows": 2, "read_at_utc": read_at,
                                    "brokers": [{"broker": "Futu", "classification": "futu", "row_count": 1},
                                                {"broker": "银行", "classification": "non_futu", "row_count": 1}]}},
    })
    receipt["account_status"][0].update({
        "holding_counts": counts,
        "source_rows": [{"record_id": "r1", "broker": "Futu", "classification": "futu", "source_read_at_utc": read_at},
                        {"record_id": "r2", "broker": "银行", "classification": "non_futu", "source_read_at_utc": read_at}],
    })
    receipt["holdings"] = [{"account": "lx", "broker": "银行", "code": "CNY-CASH",
                            "asset_type": "cash", "quantity": "1", "market_value_cny": "1",
                            "record_id": "r2", "source_read_at_utc": read_at}]
    return receipt


@pytest.mark.parametrize("mutation", [
    lambda receipt: receipt["scope"].pop("holdings_scope"),
    lambda receipt: receipt["scope"]["broker_inventory"]["lx"]["brokers"][0].update(classification="non_futu"),
    lambda receipt: receipt["scope"]["holding_counts"]["lx"].update(source_rows=1),
    lambda receipt: receipt["account_status"][0]["source_rows"][1].update(broker="manual"),
])
def test_non_futu_client_rejects_old_or_inconsistent_inventory(mutation) -> None:
    receipt = _non_futu_receipt()
    mutation(receipt)
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))
    with pytest.raises(PortfolioManagementProtocolError):
        client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10,
                                       holdings_scope="non_futu")


def test_non_futu_client_posts_scope_and_accepts_consistent_inventory() -> None:
    seen = []
    def open_pm(request, **_kwargs):
        seen.append(json.loads(request.data))
        return _Response(_non_futu_receipt())
    client = PortfolioManagementClient(urlopen_fn=open_pm)
    result = client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10,
                                            holdings_scope="non_futu")
    assert seen[0]["holdings_scope"] == "non_futu"
    assert result["scope"]["holding_counts"]["lx"]["included"] == 1


@pytest.mark.parametrize("status", ["unavailable", "partial"])
def test_non_futu_inventory_failure_preserves_source_warning(status) -> None:
    receipt = _valuation_receipt(["sy"])
    receipt.update(status=status, warnings=["sy: holdings read timed out"])
    receipt["scope"].update(holdings_scope="non_futu", broker_inventory={}, holding_counts={})
    receipt["account_status"][0].update(status="unavailable", warnings=receipt["warnings"])
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))

    with pytest.raises(PortfolioManagementProtocolError) as raised:
        client.read_valuation_evidence(
            accounts=["sy"], supplemental_codes=[], price_timeout=10, holdings_scope="non_futu"
        )

    assert "PM non_futu broker inventory account mismatch" in str(raised.value)
    assert "sy: holdings read timed out" in str(raised.value)


@pytest.mark.parametrize("mutation,error", [
    (lambda item: item["scope"].update(accounts=["sy"]), "account scope mismatch"),
    (lambda item: item["account_status"][0].update(account="sy"), "account status scope mismatch"),
    (lambda item: item.update(warnings=[{"error": "invalid warning"}]), "warnings must be strings"),
])
def test_non_futu_rejects_invalid_warning_envelope_before_inventory(mutation, error) -> None:
    receipt = _non_futu_receipt()
    receipt["scope"]["broker_inventory"] = {}
    receipt["warnings"] = ["unverified source warning"]
    mutation(receipt)
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))

    with pytest.raises(PortfolioManagementProtocolError, match=error) as raised:
        client.read_valuation_evidence(
            accounts=["lx"], supplemental_codes=[], price_timeout=10, holdings_scope="non_futu"
        )

    assert "unverified source warning" not in str(raised.value)


def _error_envelope(
    *,
    error_code: str = "PM_SERVICE_UNAVAILABLE",
    message: str = "broker unavailable",
) -> dict:
    return {
        "success": False,
        "error_code": error_code,
        "message": message,
        "request_id": "request-1",
        "details": {},
    }


def test_origin_accepts_ipv4_ipv6_and_rejects_remote_or_embedded_paths() -> None:
    assert resolve_portfolio_service_origin("http://127.0.0.1:8765") == "http://127.0.0.1:8765"
    assert resolve_portfolio_service_origin("http://[::1]:8765") == "http://[::1]:8765"
    for value in ("https://pm.example.com", "http://127.0.0.1:8765/api", "http://user@127.0.0.1"):
        with pytest.raises(PortfolioManagementConfigError):
            resolve_portfolio_service_origin(value)


def test_client_uses_v1_path_and_requires_version_header() -> None:
    seen = {}

    def open_ok(request, *, timeout):
        seen.update(url=request.full_url, method=request.method, timeout=timeout)
        return _Response({"success": True, "accounts": ["lx"]})

    result = PortfolioManagementClient(urlopen_fn=open_ok).read_cash_flows(account="lx", timeout=10)
    assert result["accounts"] == ["lx"]
    assert seen == {
        "url": "http://127.0.0.1:8765/api/v1/cash-flows?account=lx",
        "method": "GET",
        "timeout": 10.0,
    }

    with pytest.raises(PortfolioManagementProtocolError, match="version mismatch"):
        PortfolioManagementClient(
            urlopen_fn=lambda *_args, **_kwargs: _Response(
                {"success": True},
                version="",
            )
        ).read_cash_flows(account="lx", timeout=10)


def test_client_maps_http_error_without_retry() -> None:
    calls = 0

    def fail(request, *, timeout):
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(
            request.full_url,
            503,
            "unavailable",
            {"X-PM-API-Version": API_VERSION},
            io.BytesIO(json.dumps(_error_envelope()).encode()),
        )

    with pytest.raises(PortfolioManagementHTTPError) as raised:
        PortfolioManagementClient(urlopen_fn=fail).read_cash_flows(account="lx", timeout=10)
    assert raised.value.status == 503
    assert raised.value.error_code == "PM_SERVICE_UNAVAILABLE"
    assert calls == 1


@pytest.mark.parametrize(
    ("headers", "payload", "error"),
    [
        (
            {"X-PM-API-Version": "portfolio.api.v2"},
            _error_envelope(error_code="INPUT_VALIDATION_ERROR", message="invalid input"),
            "version mismatch",
        ),
        (
            {"X-PM-API-Version": API_VERSION},
            {"success": False, "error_code": "INPUT_VALIDATION_ERROR", "message": "invalid input"},
            "missing required fields",
        ),
    ],
)
def test_versioned_http_error_requires_version_and_public_schema(
    headers, payload, error
) -> None:
    def fail(request, *, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            422,
            "invalid",
            headers,
            io.BytesIO(json.dumps(payload).encode()),
        )

    with pytest.raises(PortfolioManagementProtocolError, match=error):
        PortfolioManagementClient(urlopen_fn=fail).read_cash_flows(account="lx", timeout=2)


def test_versioned_success_status_rejects_public_error_envelope() -> None:
    client = PortfolioManagementClient(
        urlopen_fn=lambda *_args, **_kwargs: _Response(_error_envelope(message="unavailable"))
    )

    with pytest.raises(PortfolioManagementProtocolError, match="success=true"):
        client.read_cash_flows(account="lx", timeout=2)


@pytest.mark.parametrize(
    "success_fields",
    [{}, {"success": None}, {"success": False}, {"success": "true"},
     {"success": "false"}, {"success": 0}, {"success": 1},
     {"success": []}, {"success": {}}],
    ids=["missing", "null", "false", "true-string", "false-string",
         "zero", "one", "list", "object"],
)
@pytest.mark.parametrize("endpoint", ["cash_flows", "valuation"])
def test_versioned_success_requires_boolean_true(endpoint, success_fields) -> None:
    receipt = _valuation_receipt() if endpoint == "valuation" else {"records": []}
    receipt.pop("success", None)
    receipt.update(success_fields)
    calls = []
    def respond(request, *, timeout):
        calls.append(request)
        return _Response(receipt)
    client = PortfolioManagementClient(urlopen_fn=respond)
    with pytest.raises(PortfolioManagementProtocolError, match="success=true"):
        if endpoint == "valuation":
            client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10)
        else:
            client.read_cash_flows(account="lx", timeout=2)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("mutator", "error"),
    [
        (lambda item: item.pop("freshness"), "missing required fields"),
        (
            lambda item: item["scope"].update(accounts=["sy"]),
            "account scope mismatch",
        ),
        (
            lambda item: item["snapshot"].update(snapshot_id=""),
            "snapshot id",
        ),
        (
            lambda item: item["snapshot"].update(observed_at="not-a-time"),
            "snapshot observed_at",
        ),
        (
            lambda item: item["freshness"].update(status="FRESH"),
            "freshness evidence is invalid",
        ),
    ],
)
def test_valuation_evidence_rejects_missing_or_misbound_contract(
    mutator,
    error,
) -> None:
    receipt = _valuation_receipt()
    mutator(receipt)
    client = PortfolioManagementClient(
        urlopen_fn=lambda *_args, **_kwargs: _Response(receipt)
    )

    with pytest.raises(PortfolioManagementProtocolError, match=error):
        client.read_valuation_evidence(
            accounts=["lx"],
            supplemental_codes=[],
            price_timeout=10,
        )


def test_cash_flows_read_uses_only_account_scoped_get():
    calls = []
    def open_request(request, **kwargs):
        calls.append((request.method, request.full_url, request.data))
        return _Response({"success": True, "records": []})
    client = PortfolioManagementClient(urlopen_fn=open_request)
    assert client.read_cash_flows(account="lx")["records"] == []
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][1].endswith("/api/v1/cash-flows?account=lx")
    assert calls[0][2] is None


@pytest.mark.parametrize("scope", [None, "all", "futu", "", 1, False])
def test_invalid_scope_is_rejected_before_http(scope):
    calls = []
    client = PortfolioManagementClient(urlopen_fn=lambda *a, **k: calls.append((a, k)))
    with pytest.raises(PortfolioManagementConfigError):
        client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10, holdings_scope=scope)
    assert calls == []


def test_default_scope_is_explicit_non_futu():
    calls = []
    def respond(request, **kwargs):
        calls.append(json.loads(request.data))
        return _Response(_non_futu_receipt())
    client = PortfolioManagementClient(urlopen_fn=respond)
    assert client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10)["scope"]["holdings_scope"] == "non_futu"
    assert calls[0]["holdings_scope"] == "non_futu"
    for name in ("read_view", "read_capital_facts", "request_holdings_refresh"):
        assert not hasattr(client, name)


def _read_retained(client, endpoint):
    if endpoint == "cash_flows":
        return client.read_cash_flows(account="lx", timeout=2)
    return client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10)


@pytest.mark.parametrize("endpoint", ["cash_flows", "valuation"])
@pytest.mark.parametrize("failure", [TimeoutError("timeout"), urllib.error.URLError("offline")])
def test_retained_reads_map_transport_failure_without_retry(endpoint, failure):
    from src.application.portfolio_management_contract import PortfolioManagementTransportError
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise failure
    with pytest.raises(PortfolioManagementTransportError):
        _read_retained(PortfolioManagementClient(urlopen_fn=fail), endpoint)
    assert calls == [1]


@pytest.mark.parametrize("endpoint", ["cash_flows", "valuation"])
@pytest.mark.parametrize("body", [b"invalid-json", b"[]", b"null", b"\xff"])
def test_retained_reads_reject_invalid_json_object(endpoint, body):
    response = _Response({})
    response._body = body
    with pytest.raises(PortfolioManagementProtocolError):
        _read_retained(PortfolioManagementClient(urlopen_fn=lambda *a, **k: response), endpoint)


@pytest.mark.parametrize("endpoint,limit", [("cash_flows", 8), ("valuation", 16)])
def test_retained_reads_bound_response_size(endpoint, limit):
    response = _Response({})
    response._body = b" " * (limit * 1024 * 1024 + 1)
    with pytest.raises(PortfolioManagementProtocolError, match="exceeds"):
        _read_retained(PortfolioManagementClient(urlopen_fn=lambda *a, **k: response), endpoint)


@pytest.mark.parametrize("endpoint", ["cash_flows", "valuation"])
@pytest.mark.parametrize("status", [422, 503])
def test_retained_reads_accept_public_error_and_never_retry(endpoint, status):
    calls = []
    def fail(request, **kwargs):
        calls.append(1)
        raise urllib.error.HTTPError(request.full_url, status, "synthetic error",
            {"X-PM-API-Version": API_VERSION}, io.BytesIO(json.dumps(_error_envelope()).encode()))
    with pytest.raises(PortfolioManagementHTTPError) as exc:
        _read_retained(PortfolioManagementClient(urlopen_fn=fail), endpoint)
    assert exc.value.status == status
    assert calls == [1]


@pytest.mark.parametrize("endpoint", ["cash_flows", "valuation"])
@pytest.mark.parametrize("version,status", [("", 200), ("portfolio.api.v2", 200), (API_VERSION, 202)])
def test_both_retained_reads_enforce_v1_and_200(endpoint, version, status):
    receipt = _valuation_receipt() if endpoint == "valuation" else {"success": True, "records": []}
    with pytest.raises(PortfolioManagementProtocolError):
        _read_retained(PortfolioManagementClient(urlopen_fn=lambda *a, **k: _Response(receipt, version=version, status=status)), endpoint)


@pytest.mark.parametrize("mutation", [
    lambda r: r["scope"].update(holdings_scope="all"),
    lambda r: r["scope"].pop("broker_inventory"),
    lambda r: r["scope"]["holding_counts"]["lx"].update(included=True),
    lambda r: r["scope"]["broker_inventory"]["lx"].update(source_rows=999),
    lambda r: r["freshness"].update(trust_status="invented"),
])
def test_core_validator_always_requires_non_futu_inventory_and_quality(mutation):
    from src.application.portfolio_management_contract import _validate_valuation_evidence_response
    receipt = _non_futu_receipt()
    mutation(receipt)
    with pytest.raises(PortfolioManagementProtocolError):
        _validate_valuation_evidence_response(receipt, requested_accounts=["lx"])


def _append_case_variant_duplicate(receipt: dict, account_variant: str = "LX") -> None:
    receipt["holdings"].append({**receipt["holdings"][0], "account": account_variant})


def _append_case_variant_unregistered(receipt: dict, account_variant: str = "LX") -> None:
    receipt["holdings"].append({
        **receipt["holdings"][0],
        "account": account_variant,
        "broker": "Futu",
        "code": "US.NVDA",
        "record_id": "unregistered-extra",
    })


def _two_source_rows_with_case_variant_duplicate_r2(receipt: dict) -> None:
    read_at = receipt["scope"]["broker_inventory"]["lx"]["read_at_utc"]
    receipt["scope"]["broker_inventory"]["lx"]["source_rows"] = 3
    receipt["scope"]["broker_inventory"]["lx"]["brokers"][1]["row_count"] = 2
    counts = {
        "source_rows": 3, "included": 2, "zero_quantity": 0,
        "excluded_futu": 1, "excluded_unknown_broker": 0, "unsupported": 0,
    }
    receipt["scope"]["holding_counts"]["lx"] = counts
    receipt["account_status"][0]["holding_counts"] = counts
    receipt["account_status"][0]["source_rows"].append({
        "record_id": "r3", "broker": "银行", "classification": "non_futu", "source_read_at_utc": read_at,
    })
    receipt["holdings"].append({**receipt["holdings"][0], "account": "LX"})


def _two_source_rows_with_case_variant_unregistered(receipt: dict) -> None:
    _two_source_rows_with_case_variant_duplicate_r2(receipt)
    receipt["holdings"][1]["record_id"] = "unregistered-r999"


@pytest.mark.parametrize("call_kwargs", [{}, {"holdings_scope": "non_futu"}], ids=["default_scope", "explicit_non_futu"])
@pytest.mark.parametrize("mutator,error", [
    (lambda r: _append_case_variant_duplicate(r, "LX"), "included holdings count mismatch"),
    (lambda r: _append_case_variant_duplicate(r, " LX "), "included holdings count mismatch"),
    (lambda r: _append_case_variant_unregistered(r, "LX"), "included holdings count mismatch"),
    (_two_source_rows_with_case_variant_duplicate_r2, "record provenance mismatch"),
    (_two_source_rows_with_case_variant_unregistered, "record provenance mismatch"),
    (lambda r: r["holdings"][0].update(account="LX", broker="Futu"), "holding source mismatch"),
    (lambda r: r["holdings"][0].update(account="LX", record_id="unregistered"), "record provenance mismatch"),
], ids=[
    "dup_r2_upper",
    "dup_r2_spaced_upper",
    "extra_unregistered_upper",
    "dup_r2_matching_count_upper",
    "unregistered_matching_count_upper",
    "single_upper_futu_broker",
    "single_upper_unregistered_id",
])
def test_non_futu_inventory_rejects_case_variant_extra_or_duplicate_holdings(call_kwargs, mutator, error) -> None:
    receipt = _non_futu_receipt()
    mutator(receipt)
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))
    with pytest.raises(PortfolioManagementProtocolError, match=error):
        client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10, **call_kwargs)


@pytest.mark.parametrize("call_kwargs", [{}, {"holdings_scope": "non_futu"}], ids=["default_scope", "explicit_non_futu"])
@pytest.mark.parametrize("holding_account,status_account", [
    ("lx", "lx"),
    ("LX", "lx"),
    (" lx ", "LX"),
], ids=["canonical", "upper_holding", "spaced_holding_and_upper_status"])
def test_non_futu_inventory_accepts_consistent_valid_holdings(call_kwargs, holding_account, status_account) -> None:
    receipt = _non_futu_receipt()
    receipt["holdings"][0]["account"] = holding_account
    receipt["account_status"][0]["account"] = status_account
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))
    result = client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10, **call_kwargs)
    assert len(result["holdings"]) == 1
    assert result["holdings"][0]["record_id"] == "r2"


@pytest.mark.parametrize(
    "source_mutation",
    [
        lambda inv: inv.update(source="feishu"),
        lambda inv: inv.update(source=""),
        lambda inv: inv.update(source=None),
        lambda inv: inv.update(source="SQLITE"),
        lambda inv: inv.update(source=" sqlite "),
        lambda inv: inv.update(source="unknown"),
        lambda inv: inv.update(source=123),
        lambda inv: inv.update(source=True),
        lambda inv: inv.pop("source"),
    ],
    ids=[
        "feishu",
        "empty",
        "none",
        "upper_sqlite",
        "spaced_sqlite",
        "unknown",
        "int",
        "bool",
        "missing_key",
    ],
)
def test_non_futu_inventory_rejects_non_sqlite_source(source_mutation) -> None:
    receipt = _non_futu_receipt()
    source_mutation(receipt["scope"]["broker_inventory"]["lx"])
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))
    with pytest.raises(PortfolioManagementProtocolError, match="PM non_futu source inventory is invalid"):
        client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10,
                                       holdings_scope="non_futu")


def test_non_futu_inventory_accepts_sqlite_source() -> None:
    receipt = _non_futu_receipt()
    assert receipt["scope"]["broker_inventory"]["lx"]["source"] == "sqlite"
    client = PortfolioManagementClient(urlopen_fn=lambda *_args, **_kwargs: _Response(receipt))
    result = client.read_valuation_evidence(accounts=["lx"], supplemental_codes=[], price_timeout=10,
                                            holdings_scope="non_futu")
    assert result["scope"]["broker_inventory"]["lx"]["source"] == "sqlite"
    assert result["scope"]["holding_counts"]["lx"]["included"] == 1
