from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace


def _futu_stock_payload(**overrides) -> dict:
    payload = {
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
    payload.update(overrides)
    return payload


import json
import pytest

from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.trades import auto_intake
from src.application.trades.deal_identity import broker_deal_key_from_payload
from src.application.trades.inbox import enqueue_trade_payload, read_trade_payload
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from tests.pm_legacy_fixture import seed_legacy_refresh, refresh_rows


@pytest.mark.parametrize("config", [
    {"portfolio_management": {"enabled": True}},
    {"trade_intake": {"holdings_sync": {"enabled": True}}},
])
@pytest.mark.parametrize("market,asset,code", [
    ("US", "stock", "US.VOO"), ("HK", "stock", "HK.00700"),
    ("US", "option", "US.NVDA260918P100000"),
    ("HK", "option", "HK.TCH260918P440000"),
])
@pytest.mark.parametrize("source", ["push", "backfill"])
def test_raw_futu_trade_processes_and_retries_without_pm(tmp_path, monkeypatch, config, market, asset, code, source):
    import urllib.request
    from src.application import portfolio_management
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    path = resolve_execution_inbox_path(repo, tmp_path / "unused.sqlite3")
    calls = []
    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("trade intake must never contact PM")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(portfolio_management, "resolve_portfolio_management_client", forbidden)
    payload = _futu_stock_payload(code=code, deal_id="raw-retry", status="OK", trd_market=market,
                                 trd_side="SELL_SHORT" if asset == "option" else "BUY",
                                 qty=1, price=2, contract_multiplier=100)
    kwargs = dict(repo=repo, state_path=tmp_path / "state.json", audit_path=tmp_path / "audit.jsonl",
                  account_mapping={"900000000000000001": "sy"}, futu_account_ids=["900000000000000001"],
                  apply_changes=True, host="127.0.0.1", port=11111, allow_external_lookup=False,
                  config=config, source=source)
    # Seed a genuinely pending historical row in each PM handoff state, preserving raw JSON spacing.
    ids = []
    for index, metadata in enumerate([(None, None, None, None),
                                     ('{ "account":"sy", "request_id":"old-1" }', None, None, None),
                                     ('{ "account":"sy", "request_id":"old-2" }', 11, None, None),
                                     ('{ "account":"sy", "request_id":"old-3" }', 12, "old-group", None),
                                     ('{ "account":"sy", "request_id":"old-4" }', 13, "accepted-group", 14)]):
        raw = {**payload, "deal_id": f"raw-{index}"}
        inbox_id = enqueue_trade_payload(path, payload=raw, source=source, repo=repo,
            broker_deal_key=broker_deal_key_from_payload(raw, account_mapping=kwargs["account_mapping"]))
        seed_legacy_refresh(path, inbox_id=inbox_id, intent=metadata[0], attempted=metadata[1],
                            handoff=metadata[2], accepted=metadata[3])
        ids.append((inbox_id, raw))
    before = refresh_rows(path)
    original = auto_intake.resolve_trade_deal
    attempts = []
    def fail_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            from src.application.trades.lifecycle import LifecycleContextReadError
            import sqlite3
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise LifecycleContextReadError(error)
        return original(*args, **kwargs)
    monkeypatch.setattr(auto_intake, "resolve_trade_deal", fail_once)
    first = auto_intake._process_payload(ids[0][1], **kwargs)
    assert first["status"] == "failed"
    assert read_trade_payload(path, inbox_id=ids[0][0])["status"] == "pending"
    for inbox_id, raw in ids:
        result = auto_intake._process_payload(raw, **kwargs, retry_failed_deal=True)
        assert result["status"] == ("applied" if asset == "option" else "skipped"), result
        assert read_trade_payload(path, inbox_id=inbox_id)["status"] == "handled"
        assert "portfolio_refresh_intent" not in result
    assert refresh_rows(path) == before
    assert len(repo.list_trade_events()) == (5 if asset == "option" else 0)
    for inbox_id, raw in ids:
        replay = auto_intake._process_payload(raw, **kwargs)
        assert "portfolio_refresh_intent" not in replay
        assert read_trade_payload(path, inbox_id=inbox_id)["status"] == "handled"
    assert refresh_rows(path) == before
    assert len(repo.list_trade_events()) == (5 if asset == "option" else 0)
    assert calls == []
    audit = (tmp_path / "audit.jsonl").read_text()
    assert "portfolio_refresh" not in audit
    assert "last_portfolio_refresh_recovery_error" not in audit


from tests.pm_legacy_fixture import no_pm_refresh
pytestmark = pytest.mark.usefixtures("no_pm_refresh")


def test_refresh_write_surfaces_are_retired():
    from src.application.trades import intake, inbox, backfill
    import inspect
    assert not hasattr(intake, "_build_portfolio_refresh_intent")
    assert "portfolio_management_enabled" not in inspect.signature(intake.process_trade_payload).parameters
    assert "dispatch_portfolio_refresh_fn" not in inspect.signature(backfill.run_history_backfill).parameters
    assert not hasattr(auto_intake, "_dispatch_portfolio_refresh_intent")
    for name in (
        "record_trade_payload_refresh_intent", "claim_trade_payload_refresh_intent",
        "claim_trade_payload_refresh_intents", "list_pending_trade_payload_refresh_handoffs",
        "list_unclaimed_trade_payload_refresh_intents", "accept_trade_payload_refresh_handoff",
    ):
        assert not hasattr(inbox, name)
