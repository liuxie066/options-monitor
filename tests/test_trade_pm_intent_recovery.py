import json
import multiprocessing
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.trades import auto_intake
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.trades.inbox import (enqueue_trade_payload, list_retryable_trade_payloads, mark_trade_payload_handled, read_trade_payload)


def _inbox(tmp_path):
    return resolve_execution_inbox_path(
        SimpleNamespace(db_path=tmp_path / "ledger.sqlite3"), tmp_path / "legacy-uncreated.sqlite3",)


def _stock(execution_id="stock-1", *, physical="123", account="lx"):
    return {"schema_version": "trade_execution.v1", "status": "OK", "acc_id": physical,
        "broker_account_ref": {"broker_id": "futu", "external_account_id": physical,
            "environment": "REAL", "broker_account_id": f"futu:REAL:{physical}", "account_label": account},
        "instrument_ref": {"asset_type": "stock", "market": "US", "symbol": "NVDA", "currency": "USD"},
        "external_id_namespace": "futu.deal", "external_execution_id": execution_id,
        "side": "buy", "quantity": "1", "price": "100", "currency": "USD", "occurred_at_utc": "2026-09-07T02:30:00Z",}


def _core(tmp_path, payload, *, source="push"):
    return auto_intake._process_payload(payload, repo=SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3"),
        state_path=tmp_path / "state.json", audit_path=tmp_path / "audit.jsonl",
        account_mapping={"123": "lx", "456": "sy"}, futu_account_ids=["123", "456"],
        apply_changes=True, host="127.0.0.1", port=11111, source=source, allow_external_lookup=False,)


def _loop(tmp_path, monkeypatch, *, payload=None, client=None, apply_changes=True, account_mapping=None, cycles=1, config=None):
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(tmp_path / "isolated-inbound.sqlite3"))
    account_mapping = {"123": "lx"} if account_mapping is None else account_mapping
    stop = threading.Event()
    health_cycles = [0]
    if cycles > 1:
        monkeypatch.setattr(auto_intake, "time", SimpleNamespace(
            monotonic=lambda: health_cycles[0] * 61.0, time=time.time, sleep=time.sleep,
        ))
    class Listener:
        def __init__(self, *, on_deal, **kwargs):
            self.on_deal = on_deal
        def start(self, **kwargs):
            if payload is not None:
                self.on_deal(payload)
        def check_health(self):
            health_cycles[0] += 1
            if health_cycles[0] >= cycles:
                stop.set()
        def close(self):
            pass
    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", Listener)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", lambda **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("src.application.trades.futu_detail_lookup.enrich_trade_push_payload_with_account_id", lambda raw, **kwargs: raw)
    monkeypatch.setattr(auto_intake, "append_lifecycle_attempt_checkpoint_seal", lambda *args, **kwargs: None)
    monkeypatch.setattr(auto_intake, "reconcile_due_lifecycle_cases_for_source", lambda *args, **kwargs: {})
    monkeypatch.setattr(auto_intake, "resolve_portfolio_management_client", lambda *args, **kwargs: client, raising=False)
    source = {"id": "lx", "account": "lx", "host": "127.0.0.1", "port": 11111,
        "state_path": tmp_path / "state.json", "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json", "inbox_path": _inbox(tmp_path),
        "account_mapping": account_mapping, "futu_account_ids": list(account_mapping),
        "backfill": {"enabled": False}, "settlement_observation": {"enabled": False}}
    return auto_intake._run_listener_source_loop(
        source=source, repo=SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3"), cfg=config or {},
        cfg_path=tmp_path / "config.json", runtime_root=tmp_path, runtime_root_source="test",
        intake_cfg={"mode": "apply" if apply_changes else "dry-run", "enabled": True},
        apply_changes=apply_changes, receipt_callback=lambda context: {},
        process_lock=threading.RLock(), stop_event=stop,)


@pytest.mark.parametrize("legacy_inbox", [False, True])
def test_saved_inbox_public_preview_uses_authority_and_legacy_guard(tmp_path, monkeypatch, capsys, legacy_inbox):
    import shutil
    from src.interfaces.cli.main import main as public_main

    monkeypatch.setattr(auto_intake, "is_portfolio_management_enabled", lambda cfg: True, raising=False)
    stored = _core(tmp_path, _stock())
    ledger = tmp_path / "ledger.sqlite3"
    source = {"id": "lx", "account": "lx", "host": "127.0.0.1", "port": 11111,
        "state_path": tmp_path / "state.json", "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json", "inbox_path": tmp_path / "configured-inbox.sqlite3",
        "account_mapping": {"123": "lx"}, "futu_account_ids": ["123"]}
    intake_cfg = {"enabled": True, "mode": "apply", "state_path": tmp_path / "state.json",
        "audit_path": tmp_path / "audit.jsonl", "status_path": tmp_path / "status.json",
        "receipt": {"enabled": False}, "backfill": {"enabled": False},
        "account_mapping": {"123": "lx"}, "futu_account_ids": ["123"], "sources": [source]}
    monkeypatch.setattr("src.application.trades.process_supervisor.run_trade_intake_process", auto_intake.main)
    monkeypatch.setattr(auto_intake, "load_config", lambda **kwargs: {})
    monkeypatch.setattr(auto_intake, "resolve_trade_intake_config", lambda *args, **kwargs: intake_cfg)
    monkeypatch.setattr(auto_intake, "resolve_position_ledger_sqlite_path", lambda **kwargs: ledger)
    def unexpected_open(**kwargs):
        pytest.fail("saved Inbox preview must not open a write-capable Ledger")
    monkeypatch.setattr(auto_intake, "open_position_ledger_from_runtime_config", unexpected_open)
    if legacy_inbox:
        shutil.copy2(_inbox(tmp_path), source["inbox_path"])
    before = ledger.read_bytes()
    result = public_main(["run", "trade-intake", "--config", str(tmp_path / "config.json"),
        "--runtime-root", str(tmp_path), "--inbox-id", stored["inbox_id"]])
    output = capsys.readouterr().out
    if legacy_inbox:
        assert result == 2
        assert "legacy_inbox_migration_required" in output
    else:
        assert result == 0
        assert json.loads(output)["inbox_id"] == stored["inbox_id"]
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("kind", ["pending_retry", "verification_pending"])
def test_resumed_unclaimed_work_keeps_processing_and_verification_owners(tmp_path, monkeypatch, kind):
    from src.application.trades.deal_identity import broker_deal_key_from_payload
    from src.application.trades.inbox import (
        begin_trade_receipt_attempt, claim_trade_payload, finish_trade_receipt_attempt,
        list_trade_receipt_recovery_rows, mark_trade_payload_retryable, resume_trade_payload,)

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    path = _inbox(tmp_path)
    payload = _stock()
    key = broker_deal_key_from_payload(payload, account_mapping={"123": "lx"})
    inbox_id = enqueue_trade_payload(path, payload=payload, source="push", broker_deal_key=key, repo=repo)
    claim = claim_trade_payload(path, inbox_id=inbox_id, repo=repo)
    mark_trade_payload_retryable(path, inbox_id=inbox_id, claim=claim, error="offline interrupted processing",
        result={"status": "failed", "receipt_kind": kind,
                "diagnostics": {"retryable": kind == "pending_retry", "verification_pending": kind == "verification_pending"}})
    attempt = begin_trade_receipt_attempt(path, inbox_id=inbox_id, result_key=kind,
        route={"provider": "wechat_clawbot", "channel": "wechat_clawbot", "target": "wechat:offline-test"}, message="offline notice")
    assert attempt["claimed"]
    finish_trade_receipt_attempt(path, inbox_id=inbox_id, attempt_id=attempt["attempt_id"], result={"delivery_confirmed": True})
    assert resume_trade_payload(path, inbox_id=inbox_id, operator="offline-test", repo=repo)
    row = read_trade_payload(path, inbox_id=inbox_id)
    assert row["attempt_count"] == 0 and row["result"]["receipt_kind"] == kind
    assert row["receipt"]["status"] == "sent"
    after_due = time.time() + 61
    monkeypatch.setattr("src.application.trades.inbox.time.time", lambda: after_due)
    recovery = list_trade_receipt_recovery_rows(path, account_ids=["123"])
    assert [item["inbox_id"] for item in recovery] == ([inbox_id] if kind == "verification_pending" else [])
    assert bool(claim_trade_payload(path, inbox_id=inbox_id, repo=repo)) is (kind == "pending_retry")


from tests.pm_legacy_fixture import seed_legacy_refresh, refresh_rows


@pytest.mark.parametrize("config", [
    {"portfolio_management": {"enabled": True}},
    {"trade_intake": {"holdings_sync": {"enabled": True}}},
])
def test_listener_restarts_process_pending_rows_without_resending_legacy_pm(tmp_path, monkeypatch, config):
    import urllib.request
    from src.application import portfolio_management
    from src.application.trades.deal_identity import broker_deal_key_from_payload
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    path = _inbox(tmp_path)
    ids = []
    for index, (attempted, handoff, accepted) in enumerate([
        (None, None, None), (11, None, None), (12, "handoff-old", None), (13, "accepted-old", 14),
    ]):
        payload = _stock(f"old-listener-{index}")
        inbox_id = enqueue_trade_payload(path, payload=payload, source="push", repo=repo,
            broker_deal_key=broker_deal_key_from_payload(payload, account_mapping={"123": "lx"}))
        seed_legacy_refresh(path, inbox_id=inbox_id,
            intent=f'{{ "account": "lx", "request_id": "old-{index}" }}',
            attempted=attempted, handoff=handoff, accepted=accepted)
        ids.append(inbox_id)
    before = refresh_rows(path)
    calls = []
    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("listener must not contact PM or revive old refresh work")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(portfolio_management, "resolve_portfolio_management_client", forbidden)
    # Also catch a reintroduced dispatcher/claim path without requiring those APIs to exist.
    monkeypatch.setattr(auto_intake, "_dispatch_portfolio_refresh_intent", forbidden, raising=False)
    assert _loop(tmp_path, monkeypatch, cycles=2, config=config) == 0
    assert all(read_trade_payload(path, inbox_id=i)["status"] == "handled" for i in ids)
    assert refresh_rows(path) == before
    assert _loop(tmp_path, monkeypatch, config=config) == 0
    assert refresh_rows(path) == before
    assert calls == []
    assert "portfolio_refresh" not in (tmp_path / "audit.jsonl").read_text()
    assert "last_portfolio_refresh_recovery_error" not in json.loads((tmp_path / "status.json").read_text())


from tests.pm_legacy_fixture import no_pm_refresh
pytestmark = pytest.mark.usefixtures("no_pm_refresh")
