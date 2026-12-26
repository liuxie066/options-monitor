from copy import deepcopy
from decimal import Decimal
import json

import pytest

from domain.domain.trade_execution import (
    EXECUTION_INPUT_VERSION,
    canonical_decimal,
    canonical_utc_instant,
    conflicting_execution_associations,
    epoch_milliseconds_instant,
    normalize_execution_input,
    normalize_persisted_execution_input,
)
from src.application.trades.normalizer import canonical_trade_execution_content, normalize_trade_deal


def execution_input() -> dict:
    return {
        "schema_version": EXECUTION_INPUT_VERSION,
        "broker_account_ref": {
            "broker_account_id": "account-1",
            "broker_id": "futu",
            "external_account_id": "900000000000000001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": "NVDA",
            "market": "US",
            "currency": "USD",
            "option_type": "put",
            "strike": "100.000",
            "expiration_ymd": "2026-09-18",
            "multiplier": "100",
            "deliverable": {"symbol": "NVDA", "quantity": "100"},
        },
        "external_id_namespace": "futu-us-deals",
        "external_execution_id": "fill-1",
        "external_order_namespace": "futu-orders",
        "external_order_id": "order-1",
        "side": "sell",
        "quantity": "1",
        "price": "0.123456789012345678901234567890123456789",
        "currency": "USD",
        "occurred_at_utc": "2026-09-07T01:02:03.123456789Z",
        "evidence_refs": ["synthetic-test-evidence"],
    }


def test_standard_input_stays_exact_and_offline(monkeypatch) -> None:
    def unexpected_provider_call(**_kwargs):
        pytest.fail("standard input must not query Futu or multiplier storage")

    monkeypatch.setattr("src.application.trades.normalizer.resolve_multiplier_with_source_and_diagnostics", unexpected_provider_call)
    payload = execution_input()
    deal = normalize_trade_deal(payload)
    assert deal.execution_input["errors"] == []
    assert deal.execution_input["price"] == payload["price"]
    assert deal.execution_input["occurred_at_utc"] == payload["occurred_at_utc"]
    assert deal.execution_input["broker_account_ref"]["external_account_id"] == "900000000000000001"
    assert deal.asset_type == "option"
    assert json.loads(json.dumps(deal.execution_input, allow_nan=False))["price"] == payload["price"]


def test_current_execution_requires_version_and_history_adapter_is_explicit() -> None:
    versionless = execution_input()
    versionless.pop("schema_version")

    assert "missing:schema_version" in normalize_execution_input(versionless)["errors"]
    persisted = normalize_persisted_execution_input(versionless)
    assert persisted["schema_version"] == EXECUTION_INPUT_VERSION
    assert "missing:schema_version" not in persisted["errors"]

def test_futu_aliases_match_standard_content_without_rounding() -> None:
    standard = execution_input()
    raw = {
        "broker_account_id": "account-1", "trd_acc_id": "900000000000000001", "trd_env": "REAL",
        "external_id_namespace": "futu-us-deals", "dealID": "fill-1",
        "external_order_namespace": "futu-orders", "orderID": "order-1",
        "code": "US.NVDA260918P100000", "trd_side": "SELL", "qty": "1.00",
        "dealt_price": standard["price"], "contract_multiplier": "100.00",
        "create_time": "2026-09-06 21:02:03.123456789", "deliverable": {"symbol": "NVDA", "quantity": "100.00"},
        "fee": "99", "strategy": "derived-csp", "diagnostics": "different-source",
    }
    left = canonical_trade_execution_content(standard)
    right = canonical_trade_execution_content(raw)
    assert left["errors"] == right["errors"] == []
    assert left["economic"] == right["economic"]
    assert conflicting_execution_associations(left, right) == []
    raw["create_time"] = "2026-09-06 21:02:03.123456788"
    assert canonical_trade_execution_content(raw)["economic"] != left["economic"]


@pytest.mark.parametrize("field,value,error", [
    ("quantity", "1.5", "invalid:quantity:integer_required"),
    ("quantity", "0", "invalid:quantity:must_be_positive"),
    ("price", "NaN", "invalid:price:non_finite_decimal"),
    ("price", "Infinity", "invalid:price:non_finite_decimal"),
    ("price", 1.5, "invalid:price:decimal_string_required"),
    ("price", None, "missing:price"),
    ("price", "-1", "invalid:price:must_be_nonnegative"),
    ("occurred_at_utc", "2026-09-07", "invalid:occurred_at_utc:timestamp_with_seconds_and_timezone_required"),
    ("external_id_namespace", None, "missing:external_id_namespace"),
    ("schema_version", "trade_execution.v0", "unsupported:schema_version"),
    ("data_type", "order_summary", "unsupported:data_type:execution_required"),
])
def test_incomplete_or_invalid_execution_keeps_specific_diagnostic(field, value, error) -> None:
    payload = execution_input()
    payload[field] = value
    normalized = normalize_execution_input(payload)
    assert error in normalized["errors"]
    assert payload[field] == value


def test_missing_zero_and_order_summary_are_not_fills() -> None:
    payload = execution_input()
    payload["price"] = "0.000"
    zero = canonical_trade_execution_content(payload)
    assert zero["errors"] == []
    payload.pop("price")
    assert canonical_trade_execution_content(payload)["economic"] != zero["economic"]
    deal = normalize_trade_deal({"deal_id": "summary", "code": "US.NVDA", "dealt_qty": "2", "dealt_avg_price": "100"})
    assert deal.contracts is None and deal.price is None
    assert "unsupported:data_type:execution_required" in deal.execution_input["errors"]


def test_asset_class_requires_source_evidence_and_stock_accepts_share_units() -> None:
    unknown = normalize_trade_deal({"symbol": "NVDA", "side": "buy", "qty": "1", "price": "1"})
    assert unknown.asset_type is None
    unsupported = normalize_trade_deal({"code": "HK.12345", "security_type": "WARRANT"})
    assert unsupported.asset_type is None
    stock = execution_input()
    stock["instrument_ref"] = {"asset_type": "stock", "symbol": "NVDA", "market": "US", "currency": "USD"}
    stock["quantity"] = "0.25"
    normalized = normalize_execution_input(stock)
    assert normalized["errors"] == [] and normalized["quantity_unit"] == "share"
    assert "multiplier" not in normalized["instrument_ref"]


def test_account_environment_instrument_and_known_associations_are_isolated() -> None:
    original = execution_input()
    left = canonical_trade_execution_content(original)
    for section, field, value in (
        ("broker_account_ref", "external_account_id", "another-account"),
        ("broker_account_ref", "environment", "SIMULATE"),
        ("instrument_ref", "multiplier", "10"),
        ("instrument_ref", "deliverable", {"symbol": "NVDA", "quantity": "10"}),
    ):
        changed = deepcopy(original)
        changed[section][field] = value
        assert canonical_trade_execution_content(changed)["economic"] != left["economic"]
    original["broker_account_ref"]["account_label"] = "sy"
    original["external_order_id"] = "order-2"
    original["position_effect"] = "open"
    right = canonical_trade_execution_content(original)
    assert right["economic"] == left["economic"]
    assert conflicting_execution_associations(left, right) == ["external_order_id"]
    left["associations"]["position_effect"] = "close"
    assert conflicting_execution_associations(left, right) == ["external_order_id", "position_effect"]


def test_exact_decimal_and_timestamp_helpers_do_not_use_decimal_context_or_float() -> None:
    number = Decimal("1.234567890123456789012345678901234567890000")
    assert canonical_decimal(number) == "1.23456789012345678901234567890123456789"
    assert canonical_decimal("1e-20") == "0.00000000000000000001"
    assert canonical_decimal("1.00") == canonical_decimal("1")
    assert canonical_utc_instant("2026-09-07T09:02:03.000000000123+08:00") == "2026-09-07T01:02:03.000000000123Z"
    assert epoch_milliseconds_instant("0.123456789012345678901234567890") == "1970-01-01T00:00:00.00012345678901234567890123456789Z"
    assert epoch_milliseconds_instant("-0.1") == "1969-12-31T23:59:59.9999Z"


def _futu_stock_row(**overrides) -> dict:
    row = {
        "broker_account_id": "futu:REAL:900000000000000001",
        "futu_account_id": "900000000000000001",
        "acc_id": "900000000000000001",
        "trd_env": "REAL",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "4583632043475634176",
        "order_id": "FH1D244146DA2E8000",
        "code": "US.VOO",
        "stock_name": "标普500ETF-Vanguard",
        "trd_market": "US",
        "trd_side": "BUY",
        "qty": 2.0,
        "price": 695.450589,
        "create_time": "2026-09-15 10:56:52.838",
    }
    row.update(overrides)
    return row


def test_futu_stock_row_derives_currency_from_symbol_identity() -> None:
    deal = normalize_trade_deal(_futu_stock_row(), allow_opend_refresh=False)
    assert deal.asset_type == "stock" and deal.symbol == "VOO"
    assert deal.execution_input["errors"] == []
    assert deal.execution_input["currency"] == "USD"
    assert deal.execution_input["instrument_ref"]["currency"] == "USD"
    assert deal.currency == deal.execution_input["currency"]

    hk = normalize_trade_deal(
        _futu_stock_row(code="HK.00700", deal_id="d-hk"), allow_opend_refresh=False
    )
    assert hk.execution_input["errors"] == []
    assert hk.currency == hk.execution_input["currency"] == "HKD"


def test_unresolvable_stock_symbol_keeps_currency_missing() -> None:
    deal = normalize_trade_deal(
        _futu_stock_row(code="600519.SH", deal_id="d-cn"), allow_opend_refresh=False
    )
    assert deal.currency is None
    assert "missing:currency" in deal.execution_input["errors"]
    assert "missing:instrument_ref.currency" in deal.execution_input["errors"]


@pytest.mark.parametrize("code", ["US.MET", "US.MET261016P45000"])
def test_futu_execution_collision_retains_us_economics(code) -> None:
    raw = {"broker_account_id": "account-1", "trd_acc_id": "900000000000000001", "trd_env": "REAL",
           "external_id_namespace": "futu-us-deals", "dealID": "synthetic-met",
           "external_order_namespace": "futu-orders", "orderID": "synthetic-order",
           "code": code, "security_type": "OPTION" if "261016" in code else "STOCK",
           "trd_side": "SELL", "qty": "1", "price": "1", "contract_multiplier": "100",
           "create_time": "2026-10-06 10:00:00"}
    content = canonical_trade_execution_content(raw)
    instrument = content["economic"]["instrument"]
    assert instrument["symbol"] == "MET.US"
    assert instrument["market"] == "US"
    assert instrument["currency"] == "USD"


@pytest.mark.parametrize(('field', 'aliases', 'value', 'valid'), [
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), 2, True, id='2-True-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), 2, True, id='2-True-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), 2.0, True, id='2.0-True-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), 2.0, True, id='2.0-True-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), Decimal('2.000'), True, id='value3-True-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), Decimal('2.000'), True, id='value3-True-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), '3', False, id='3-False-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), '3', False, id='3-False-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), True, False, id='True-False-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), True, False, id='True-False-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), 'NaN', False, id='NaN-False-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), 'NaN', False, id='NaN-False-price-aliases1'),
    pytest.param('quantity', ('contracts', 'qty', 'quantity'), 'bad', False, id='bad-False-quantity-aliases0'),
    pytest.param('price', ('price', 'execution_price', 'dealt_price'), 'bad', False, id='bad-False-price-aliases1'),
])
def test_futu_economic_aliases_cannot_hide_disagreement_or_invalid_values(field, aliases, value, valid):
    raw = {'acc_id': '123', 'broker_account_id': 'futu:REAL:123', 'environment': 'REAL',
           'deal_id': 'fill', 'external_id_namespace': 'futu.deal', 'code': 'US.NVDA261218P00100000',
           'qty': '2', 'price': '2', 'multiplier': '100', 'trd_side': 'SELL_SHORT',
           'create_time': '2026-10-21 10:30:00'}
    for alias in aliases:
        raw[alias] = '2'
    raw[aliases[-1]] = value
    errors = canonical_trade_execution_content(raw)['errors']
    assert bool([error for error in errors if error.startswith(f'invalid:{field}:')]) is not valid


@pytest.mark.parametrize('nested', [False, True])
@pytest.mark.parametrize('has_lookup_row', [False, True])
def test_lookup_raw_alias_errors_survive_standard_evidence_revalidation(nested, has_lookup_row):
    standard = execution_input()
    standard['errors'] = ['invalid:quantity:untrusted_stored_error']
    payload = {'execution_input': standard} if nested else standard
    payload['qty'] = '999'  # Arbitrary standard extras do not define raw Futu economics.
    if has_lookup_row:
        payload['_futu_detail_lookup_row'] = {'qty': '1', 'quantity': 'bad'}
    errors = canonical_trade_execution_content(payload)['errors']
    assert 'invalid:quantity:untrusted_stored_error' not in errors
    assert ('invalid:quantity:source_field:quantity' in errors) is has_lookup_row
    assert not any('source_alias_conflict' in error for error in errors)


@pytest.mark.parametrize(
    ("evidence_refs", "expect_invalid"),
    [
        (None, False),
        ([], False),
        (["ev-1", "ev-2"], False),
        ([""], True),
        (["   "], True),
        (["\t\n"], True),
        (["valid-ref", "  "], True),
        ([123], True),
        ("   ", True),
        ("", True),
        ({}, True),
        (0, True),
        (False, True),
        ((), True),
    ],
)
def test_trade_execution_rejects_blank_evidence_refs(evidence_refs, expect_invalid: bool) -> None:
    payload = execution_input()
    if evidence_refs is not None:
        payload["evidence_refs"] = deepcopy(evidence_refs)
    else:
        payload.pop("evidence_refs", None)
    original_refs = deepcopy(payload.get("evidence_refs"))

    normalized = normalize_execution_input(payload)
    persisted = normalize_persisted_execution_input(payload)
    canonical = canonical_trade_execution_content(payload)

    futu_raw = _futu_stock_row()
    if evidence_refs is not None:
        futu_raw["evidence_refs"] = deepcopy(evidence_refs)
    futu_canonical = canonical_trade_execution_content(futu_raw)
    futu_deal = normalize_trade_deal(futu_raw, allow_opend_refresh=False)

    assert payload.get("evidence_refs") == original_refs
    if expect_invalid:
        assert "invalid:evidence_refs" in normalized["errors"]
        assert normalized["evidence_refs"] == []
        assert "invalid:evidence_refs" in persisted["errors"]
        assert persisted["evidence_refs"] == []
        assert "invalid:evidence_refs" in canonical["errors"]
        assert "invalid:evidence_refs" in futu_canonical["errors"]
        assert "invalid:evidence_refs" in futu_deal.execution_input["errors"]
        assert futu_deal.execution_input["evidence_refs"] == []
    else:
        expected_refs = evidence_refs or []
        assert "invalid:evidence_refs" not in normalized["errors"]
        assert normalized["evidence_refs"] == expected_refs
        assert "invalid:evidence_refs" not in persisted["errors"]
        assert persisted["evidence_refs"] == expected_refs
        assert "invalid:evidence_refs" not in canonical["errors"]
        assert "invalid:evidence_refs" not in futu_canonical["errors"]
        assert "invalid:evidence_refs" not in futu_deal.execution_input["errors"]
        assert futu_deal.execution_input["evidence_refs"] == expected_refs


def test_trade_execution_accepts_explicit_none_evidence_refs() -> None:
    payload = execution_input()
    payload["evidence_refs"] = None
    futu_raw = _futu_stock_row()
    futu_raw["evidence_refs"] = None

    normalized = normalize_execution_input(payload)
    persisted = normalize_persisted_execution_input(payload)
    canonical = canonical_trade_execution_content(payload)
    futu_canonical = canonical_trade_execution_content(futu_raw)
    futu_deal = normalize_trade_deal(futu_raw, allow_opend_refresh=False)

    assert "invalid:evidence_refs" not in normalized["errors"]
    assert normalized["evidence_refs"] == []
    assert "invalid:evidence_refs" not in persisted["errors"]
    assert persisted["evidence_refs"] == []
    assert "invalid:evidence_refs" not in canonical["errors"]
    assert "invalid:evidence_refs" not in futu_canonical["errors"]
    assert "invalid:evidence_refs" not in futu_deal.execution_input["errors"]
    assert futu_deal.execution_input["evidence_refs"] == []
