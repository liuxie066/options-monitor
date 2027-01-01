"""Retired assignment/buyback pending inference: live funds never infer it, old briefs still read it.

Funds capacity counts the aggregate pending asset once and deducts withdrawal
reserves (docs/WITHDRAWAL_RESERVES.md). The order-history matcher that used to
credit assignment or buyback pending cash is gone; ``funds.assignment_pending``
survives only as historical brief data and as a cache-rejection signal
(tests/test_cash_snapshot_contract.py).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

import pytest


def cnh_balance(**overrides):
    return {
        "currency": "CNH",
        "us_cash": -9745,
        "hk_cash": 0,
        "cn_cash": 0,
        "pending_asset": 68215,
        "fund_assets": 560000,
        **overrides,
    }


def verified_mmf_payload(observed):
    return {
        "schema": "futu.mmf-funding.v1",
        "account": "lx",
        "status": "verified",
        "environment": "REAL",
        "account_fingerprint": "sha256:" + sha256(b"123").hexdigest(),
        "observed_at": observed.isoformat(),
        "snapshot_id": "fixture",
        "cash": {"CNY": 0, "HKD": 0, "USD": -9745},
        "fund_assets_cny": "560000",
        "adjustments": {"USD": "9745"},
        "transfers": [{
            "receipt_id": "fixture-1",
            "direction": "redemption",
            "currency": "USD",
            "amount": "9745",
            "source_debit": "9745",
            "target_credit": "0",
        }],
    }


def fetch_live(monkeypatch, cnh_row, *, account="lx"):
    """Run the real Futu funds entry with a gateway that rejects order-history evidence."""
    from src.adapters.futu import portfolio_context as fc
    monkeypatch.setattr("src.application.withdrawal_reserve.observe", lambda **_: {
        "status": "available", "reserved_by_currency": {}, "flow_complete": True})

    class Gateway:
        def __init__(self):
            self.balance_currencies = []
            self.closed = False

        def get_account_balance(self, **kwargs):
            self.balance_currencies.append(kwargs["currency"])
            return [cnh_row]

        def get_history_orders(self, **kwargs):
            pytest.fail("funds capacity must not read order history")

        def get_order_fees(self, **kwargs):
            pytest.fail("funds capacity must not query close-order fees")

        def get_positions(self, **kwargs):
            return []

        def close(self):
            self.closed = True

    gateway = Gateway()
    monkeypatch.setattr(fc, "build_ready_futu_broker_gateway", lambda **_: gateway)
    context = fc.fetch_futu_portfolio_context(
        cfg={"portfolio": {"futu": {"host": "test", "port": 1, "trd_env": "REAL"}},
             "account_settings": {account: {"futu": {"account_id": "123"}}}},
        account=account, exchange_rate_observation=None,
    )
    assert gateway.closed
    assert gateway.balance_currencies == ["CNH"]
    assert "assignment_pending" not in context
    for currency, amount in context["cash_by_currency"].items():
        assert context["cash_capacity_by_currency"][currency]["amount"] == amount
    return context


@pytest.mark.parametrize("raw,expected", [
    (0, Decimal("0")),
    (-9745, Decimal("-9745")),
    ("9745.25", Decimal("9745.25")),
    (10.5, Decimal("10.5")),
    (Decimal("12.34"), Decimal("12.34")),
    (True, None),
    (False, None),
    (None, None),
    ("", None),
    ("not-a-number", None),
    ("NaN", None),
    ("inf", None),
    ("-inf", None),
    (float("nan"), None),
    (float("inf"), None),
])
def test_retained_number_parser_accepts_finite_decimals_only(raw, expected):
    from src.application.portfolio_context_qualification import _finite_decimal

    assert _finite_decimal(raw) == expected


def test_buyback_debit_is_not_credited_from_order_history(monkeypatch):
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    balance = cnh_balance(us_cash=-10.51, fund_assets=7000, pending_asset=70)
    context = fetch_live(monkeypatch, balance, account="sy")
    # The aggregate pending asset is counted once, in the funds response currency.
    assert context["cash_by_currency"]["CNY"] == 7070
    assert context["cash_by_currency"]["USD"] == pytest.approx(-10.51)


def test_multi_currency_deficits_keep_native_cash_and_aggregate_pending_once(monkeypatch):
    monkeypatch.delenv("FUTU_MMF_FUNDING_DIR", raising=False)
    balance = cnh_balance(hk_cash=-2500, pending_asset=70000)
    context = fetch_live(monkeypatch, balance)
    assert context["cash_by_currency"]["USD"] == -9745
    assert context["cash_by_currency"]["HKD"] == -2500
    assert context["cash_by_currency"]["CNY"] == 630000


def test_old_shared_mmf_opt_in_neither_gates_nor_doubles_funds(tmp_path, monkeypatch):
    # A missing shared-file directory must not gate the current policy.
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", "/nonexistent/old-mmf-file")
    balance = cnh_balance()
    context = fetch_live(monkeypatch, balance)
    assert context["cash_by_currency"]["USD"] == -9745
    assert context["cash_by_currency"]["CNY"] == 628215

    # Even when a valid verified shared MMF file is present, live funds must not double-credit it.
    observed = datetime.now(timezone.utc)
    (tmp_path / "lx.json").write_text(json.dumps(verified_mmf_payload(observed)))
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(tmp_path))
    context_with_file = fetch_live(monkeypatch, balance)
    assert context_with_file["cash_by_currency"]["USD"] == -9745
    assert context_with_file["cash_by_currency"]["CNY"] == 628215


def test_brief_service_preserves_pending_warning_without_invalidating_cash(monkeypatch):
    from src.application import daily_decision_brief_service as brief
    from src.application.daily_decision_brief_renderer import _fund_views
    from tests.cash_evidence_helpers import cash_portfolio
    portfolio = cash_portfolio({"cash_by_currency": {"USD": -9745}})
    portfolio["assignment_pending"] = {"status": "unmatched", "currency": "USD",
                                       "pending_amount": 9745, "adjustment": 0}
    monkeypatch.setattr(brief, "cash_snapshot_is_usable", lambda _: True)
    funds, reliable = brief._build_funds(portfolio_context=portfolio, option_positions_context={}, data_gaps=[])
    assert reliable
    assert funds["cash_total_by_currency"] == portfolio["cash_by_currency"]
    assert "未纳入开仓额度" in "".join(_fund_views({"funds": funds}))


def test_confirmed_shared_funding_is_preserved_but_stale_file_does_not_gate_new_policy(tmp_path, monkeypatch):
    from src.application.portfolio_context_qualification import verified_shared_funding
    balance = cnh_balance()
    observed = datetime.now(timezone.utc)
    payload = verified_mmf_payload(observed)
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(tmp_path))
    target = tmp_path / "lx.json"
    target.write_text(json.dumps(payload))
    kwargs = dict(account="lx", account_id="123", environment="REAL", observed_at=observed.isoformat())
    assert verified_shared_funding([balance], **kwargs) == payload
    payload["observed_at"] = (observed - timedelta(hours=1)).isoformat()
    target.write_text(json.dumps(payload))
    assert verified_shared_funding([balance], **kwargs) is None


@pytest.mark.parametrize("status,text", [("unmatched", "未纳入开仓额度"), ("matched", "已补入开仓资金"), ("verified_mmf", "现有核实凭证")])
def test_pending_survives_canonical_brief_normalization(status, text):
    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from src.application.daily_decision_brief_renderer import _fund_views
    brief = normalize_daily_decision_brief({"schema_version": "daily_decision_brief.v1",
        "account": "lx", "market": "US", "market_trading_date": "2026-11-23", "revision": 1,
        "funds": {"assignment_pending": {
        "status": status, "currency": "USD", "pending_amount": 9745, "adjustment": 9745,
    }}})
    assert text in "".join(_fund_views(brief))


def test_historical_close_pending_brief_keeps_its_reconciled_wording():
    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from src.application.daily_decision_brief_renderer import _fund_views
    brief = normalize_daily_decision_brief({"schema_version": "daily_decision_brief.v1",
        "account": "sy", "market": "US", "market_trading_date": "2026-11-24", "revision": 1,
        "funds": {"assignment_pending": {
            "status": "matched", "reason": "close_pending_reconciled", "currency": "USD",
            "pending_amount": 10.51, "adjustment": 10.51, "order_ids": ["close"],
        }}})
    assert "平仓匹配在途：$10.51 已补入开仓资金" in "".join(_fund_views(brief))


def test_historical_pending_brief_with_unknown_amount_renders_fallback_label():
    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from src.application.daily_decision_brief_renderer import _fund_views
    brief = normalize_daily_decision_brief({"schema_version": "daily_decision_brief.v1",
        "account": "lx", "market": "US", "market_trading_date": "2026-11-23", "revision": 1,
        "funds": {"assignment_pending": {
            "status": "unmatched", "reason": "assignment_evidence_unavailable", "currency": "USD",
            "pending_amount": None, "adjustment": 0,
        }}})
    rendered = "".join(_fund_views(brief))
    assert "金额未知" in rendered and "未纳入开仓额度" in rendered


def test_multi_currency_pending_normalizes_and_reports_each_currency():
    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from src.application.daily_decision_brief_renderer import _fund_views
    brief = normalize_daily_decision_brief({"schema_version": "daily_decision_brief.v1",
        "account": "lx", "market": "US", "market_trading_date": "2026-11-23", "revision": 1,
        "funds": {"assignment_pending": {
            "status": "unmatched", "reason": "multiple_currency_reconciliation", "currency": "",
            "pending_amount": None, "adjustment": None, "items": [
                {"status": "matched", "reason": "assignment_pending_inferred", "currency": "USD",
                 "pending_amount": 9745, "adjustment": 9745},
                {"status": "unmatched", "reason": "assignment_amount_mismatch", "currency": "HKD",
                 "pending_amount": 2500, "adjustment": 0},
            ],
        }}})
    rendered = "".join(_fund_views(brief))
    assert "指派匹配在途：$9,745.00" in rendered
    assert "未纳入开仓额度" in rendered and "HK$2,500.00" in rendered
