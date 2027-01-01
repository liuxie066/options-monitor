from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from src.application import withdrawal_reserve as service
from src.application.withdrawal_correction import correction
from test_withdrawal_reserve import SOURCE, FLOW, expected_record, expected_state

NOW = datetime(2026, 11, 26, 3, tzinfo=timezone.utc)
CFG = {"_resolved": {"market": "us"}, "account_settings": {
    "lx": {"futu": {"account_id": "123", "host": "offline", "port": 11111, "trd_env": "REAL"}}}}


def pm(rows):
    return SimpleNamespace(read_cash_flows=lambda **kwargs: {
        "schema_version": "portfolio.cash_flows.v1", "account": "lx", "source_identity": "pm.cash_flow",
        "complete": True, "records": rows, "row_errors": [],
        "freshness": {"status": "fresh", "trust_status": "trusted", "observed_at_utc": NOW.isoformat()},
    })


class Gateway:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = []

    def get_cash_flows(self, **kwargs):
        self.calls.append(kwargs)
        return [row for row in self.rows if row["clearing_date"] == kwargs["clearing_date"]]

    def get_account_balance(self, **kwargs):
        return [{"hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "pending_asset": 0,
                 "currency": "CNH", "fund_assets": 0}]


def observe(path, *, rows=None, gateway=None, **kwargs):
    return service.observe(cfg={}, account="lx", account_id="123", environment="REAL",
                           gateway=gateway or Gateway(), client=pm(rows if rows is not None else [SOURCE]),
                           path=path, now=NOW, **kwargs)


def test_persistence_restart_and_actual_flow_scope(tmp_path):
    path = tmp_path / "reserve.db"
    assert observe(path)["reserved_by_currency"] == {"HKD": 10000}
    gateway = Gateway([FLOW])
    assert observe(path, gateway=gateway)["reserved_by_currency"] == {}
    assert all(call["acc_id"] == "123" and call["trd_env"] == "REAL" for call in gateway.calls)
    assert observe(path)["reserved_by_currency"] == {}


def test_save_failure_new_or_increased_blocks_release_failure_remains_reserved(tmp_path, monkeypatch):
    path = tmp_path / "reserve.db"
    observe(path)
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(service, "save_state", fail)
    assert observe(path, rows=[{**SOURCE, "amount": "-20000"}])["status"] == "unavailable"
    assert observe(path, gateway=Gateway([FLOW]))["reserved_by_currency"] == {"HKD": 10000}
    assert observe(tmp_path / "new.db")["status"] == "unavailable"


def test_pm_failure_never_treated_as_no_withdrawals(tmp_path):
    broken = SimpleNamespace(read_cash_flows=lambda **kwargs: {})
    result = service.observe(cfg={}, account="lx", account_id="123", environment="REAL", gateway=Gateway(),
                             client=broken, path=tmp_path / "reserve.db", now=NOW)
    assert result["status"] == "unavailable"
    assert result["reason"] == "withdrawal_pm_unavailable"


def test_manual_preview_confirm_idempotency_and_restore(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    kwargs = dict(cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=Gateway([FLOW]),
                  record_id="pm1", action="settle", flow_ids=["flow1"], reason="bank receipt", actor="operator",
                  path=path, client=pm([SOURCE]), now=NOW)
    preview = correction(**kwargs)
    assert not preview["applied"]
    applied = correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="request1")
    assert applied["applied"]
    assert correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="request1") == applied
    with pytest.raises(ValueError, match="preview changed"):
        correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="request2")


def test_apply_gross_and_net_are_distinct(tmp_path):
    context = {"cash_by_currency": {"HKD": 100000}, "cash_components_by_currency": {"HKD": {}},
               "cash_capacity_by_currency": {"HKD": {"amount": 100000}}}
    service.apply(context, observe(tmp_path / "reserve.db"), [{"currency": "HKD", "pending_asset": 5000}])
    assert context["cash_gross_by_currency"] == {"HKD": 105000}
    assert context["cash_by_currency"] == {"HKD": 95000}


def test_manual_source_change_invalidates_preview(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    kwargs = dict(cfg={}, account="lx", account_id="123", environment="REAL", gateway=Gateway([FLOW]),
                  record_id="pm1", action="cancel", flow_ids=[], reason="cancelled", actor="operator",
                  path=path, client=pm([SOURCE]), now=NOW)
    preview = correction(**kwargs)
    kwargs["client"] = pm([{**SOURCE, "amount": "-12000"}])
    with pytest.raises(ValueError, match="preview changed"):
        correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="cancel1")


def test_real_futu_adapter_reads_scoped_flows_and_never_writes(tmp_path):
    from src.infrastructure.futu_gateway import _FutuAPIClient

    class Trade:
        def __init__(self):
            self.calls, self.forbidden = [], []

        def get_acc_cash_flow(self, **kwargs):
            self.calls.append(kwargs)
            return 0, [FLOW] if kwargs["clearing_date"] == FLOW["clearing_date"] else []

        def place_order(self, **kwargs):
            self.forbidden.append(kwargs)
            raise AssertionError("broker writes forbidden")

    trade = Trade()
    gateway = _FutuAPIClient(SimpleNamespace(_ensure_trade_client=lambda: trade),
                             is_option_chain_cache_enabled=False)
    result = observe(tmp_path / "adapter.db", gateway=gateway)
    assert result["reserved_by_currency"] == {}
    assert trade.calls == [dict(acc_id=123, trd_env="REAL", clearing_date=day)
                           for day in ("2026-11-25", "2026-11-26")]
    assert trade.forbidden == []


def test_cancellation_propagates_and_does_not_save(tmp_path):
    from concurrent.futures import CancelledError

    def cancelled(**kwargs):
        raise CancelledError()
    with pytest.raises(CancelledError):
        observe(tmp_path / "cancel.db", gateway=SimpleNamespace(get_cash_flows=cancelled))


def test_invalid_refreshed_funds_keeps_matched_reservation(tmp_path):
    result = observe(tmp_path / "invalid.db", gateway=Gateway([FLOW]), refresh_funds=lambda: False)
    assert result["reserved_by_currency"] == {"HKD": 10000}
    assert result["statuses_by_currency"] == {"HKD": ["matched"]}


def test_public_correction_preview_and_confirmation_gate(monkeypatch):
    from src.application.agent_tools.withdrawals import TOOLS
    from src.application.agent_tools import permissions

    tool = TOOLS[0]
    payload = dict(account="lx", record_id="pm1", action="restore", reason="wrong match", actor="operator")
    tool.validate_input(payload)
    assert not tool.is_write_requested(payload)
    assert permissions.write_gate_error(tool, payload) is None
    monkeypatch.setattr(permissions, "write_tools_enabled_from_env", lambda: False)
    assert permissions.write_gate_error(tool, {**payload, "confirm": True}).code == "PERMISSION_DENIED"
    monkeypatch.setattr(permissions, "write_tools_enabled_from_env", lambda: True)
    assert permissions.write_gate_error(tool, {**payload, "confirm": True}) is None
    with pytest.raises(Exception):
        tool.validate_input({**payload, "confirm": "false"})


def test_pm_observation_after_request_start_is_accepted(tmp_path):
    def read(**kwargs):
        payload = pm([]).read_cash_flows()
        payload["freshness"]["observed_at_utc"] = datetime.now(timezone.utc).isoformat()
        return payload
    result = service.observe(cfg={}, account="lx", account_id="123", environment="REAL", gateway=Gateway(),
                             client=SimpleNamespace(read_cash_flows=read), path=tmp_path / "clock.db")
    assert result["status"] == "available"


def test_market_value_and_unchanged_scan_do_not_invalidate_manual_preview(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    gateway = Gateway([FLOW])
    kwargs = dict(cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=gateway,
                  record_id="pm1", action="settle", flow_ids=["flow1"], reason="bank receipt", actor="operator",
                  path=path, client=pm([SOURCE]), now=NOW)
    preview = correction(**kwargs)
    observe(path)
    old = gateway.get_account_balance
    gateway.get_account_balance = lambda **args: [{**old(**args)[0], "market_val": 123456}]
    applied = correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="stable")
    assert applied["applied"]


@pytest.mark.parametrize("status,complete,expected", [
    ("pending", True, "出金待确认｜HK$10,000.00 已预扣"),
    ("manual", True, "出金待核对｜HK$10,000.00 继续预扣"),
    ("matched", True, "出金已扣款｜HK$10,000.00 暂保留预扣"),
    ("pending", False, "出金核对失败｜HK$10,000.00 继续预扣"),
])
def test_approved_short_customer_copy(status, complete, expected):
    from src.application.daily_decision_brief_renderer import _fund_views
    reserve = dict(status="available", reserved_by_currency={"HKD": 10000},
                   statuses_by_currency={"HKD": [status]}, flow_complete=complete)
    assert expected in _fund_views({"funds": {"withdrawal_reserve": reserve}})


def test_unavailable_reserve_blocks_all_capacity_consumers():
    from src.application.sell_put_cash import sell_put_cash_context_unavailable_reason
    from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.futu_portfolio_context import build_futu_portfolio_context
    from src.application.portfolio_context_service import evaluate_account_cash_snapshot

    context = build_futu_portfolio_context(balance_rows=Gateway().get_account_balance(), position_rows=[],
                account="lx", cash_source_observed_at=NOW.isoformat(), futu_account_id="123",
                broker_account_identifiers={"123"}, trd_env="REAL", capacity_market="us")
    context["cash_snapshot"] = evaluate_account_cash_snapshot(context, config=CFG, account="lx", evaluated_at=NOW)
    context["withdrawal_reserve"] = {"status": "unavailable", "reason": "withdrawal_pm_unavailable"}
    assert sell_put_cash_context_unavailable_reason({}, context) == "withdrawal_reserve_unavailable"
    fact = build_shared_cash_capacity_fact(account="lx", portfolio_context=context, option_context={},
                                          wheel_read_model={}, fx_snapshot={})
    assert fact["status"] == "unavailable"
    funds, _ = _build_funds(portfolio_context=context, option_positions_context={}, data_gaps=[])
    assert funds["option_opening_available_cny"] is None
    assert not funds["option_opening_reliable"]


def test_read_only_query_never_writes_reservations(tmp_path):
    path = tmp_path / "readonly.db"
    assert observe(path, persist=False)["status"] == "unavailable"
    assert not path.exists()
    assert observe(path, rows=[], persist=False)["status"] == "available"
    assert not path.exists()
    observe(path)
    before = path.read_bytes()
    assert observe(path, gateway=Gateway([FLOW]), persist=False)["reserved_by_currency"] == {"HKD": 10000}
    assert observe(path, rows=[{**SOURCE, "amount": "-20000"}], persist=False)["status"] == "unavailable"
    assert path.read_bytes() == before


def test_refresh_failure_preserves_new_source_and_blocks_capacity(tmp_path):
    path = tmp_path / "new.db"
    def failed():
        raise OSError("funds unavailable")
    result = observe(path, gateway=Gateway([FLOW]), refresh_funds=failed)
    assert result["status"] == "unavailable"
    assert result["reserved_by_currency"] == {"HKD": 10000}
    with service.transaction(path, persist=False) as conn:
        assert service.read_state(conn, "lx")["records"]["pm1"]["status"] == "matched"


def test_manual_preview_readonly_and_offline_receipt_replay(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    kwargs = dict(cfg=CFG, account="lx", account_id="123", environment="REAL",
                  record_id="pm1", action="cancel", flow_ids=[], reason="cancelled", actor="operator",
                  path=path, client=pm([SOURCE]), now=NOW,
                  gateway_factory=lambda: pytest.fail("cancel or replay must not connect to OpenD"))
    original = path.read_bytes()
    preview = correction(**kwargs)
    assert path.read_bytes() == original
    assert preview["stored_record"]["source"] == preview["current_record"]["source"]
    result = correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="offline")
    kwargs["client"] = SimpleNamespace(read_cash_flows=lambda **kw: pytest.fail("receipt replay must not contact PM"))
    assert correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="offline") == result
    with pytest.raises(ValueError, match="identity reused"):
        correction(**kwargs, expected_hash="different", operation_id="offline")


def test_deleted_settled_source_cancellation_preview_confirm_preserves_audit(tmp_path):
    path = tmp_path / "output_shared" / "state" / "withdrawal_reserves.sqlite3"
    assert observe(path, gateway=Gateway([FLOW]))["reserved_by_currency"] == {}
    with service.transaction(path, persist=False) as conn:
        settled = service.read_state(conn, "lx")
    assert settled["records"]["pm1"]["status"] == "settled"

    missing = observe(path, rows=[], gateway=Gateway([FLOW]))
    assert missing["reason"] == "withdrawal_source_conflict"
    assert missing["status"] == "unavailable"
    assert missing["reserved_by_currency"] == {"HKD": 10000}
    with service.transaction(path, persist=False) as conn:
        before = service.read_state(conn, "lx")
    assert before["records"]["pm1"]["source_missing"] is True
    assert before["records"]["pm1"]["flows"] == ["flow1"]

    kwargs = dict(cfg=CFG, account="lx", account_id="123", environment="REAL",
                  record_id="pm1", action="cancel", flow_ids=[], actor="operator",
                  reason="explicitly confirmed cancellation after PM deletion",
                  path=path, client=pm([]), now=NOW,
                  gateway_factory=lambda: pytest.fail("cancellation must not connect to OpenD"))
    preview = correction(**kwargs)
    assert not preview["applied"]
    assert preview["after"]["status"] == "available"
    assert preview["after"]["reserved_by_currency"] == {}
    assert preview["flow_claims_before"] == preview["flow_claims_after"] == {"flow1": "pm1"}
    assert preview["stored_record"] == before["records"]["pm1"]
    assert preview["current_record"]["source_missing"] is True
    with service.transaction(path, persist=False) as conn:
        assert service.read_state(conn, "lx") == before

    receipt = correction(**kwargs, expected_hash=preview["preview_hash"], operation_id="cancel-deleted")
    assert receipt["applied"]
    assert receipt["request"]["reason"] == kwargs["reason"]
    assert receipt["request"]["actor"] == "operator"
    with service.transaction(path, persist=False) as conn:
        saved = service.read_state(conn, "lx")
    assert saved["records"]["pm1"]["status"] == "cancelled"
    assert saved["records"]["pm1"]["source"] == settled["records"]["pm1"]["source"]
    assert saved["claimed"] == {"flow1": "pm1"}
    assert saved["operations"]["cancel-deleted"] == receipt
    reread = observe(path, rows=[], gateway=Gateway([FLOW]))
    assert reread["status"] == "available"
    assert reread["reserved_by_currency"] == {}


def test_manual_preview_missing_store_does_not_create_database(tmp_path):
    path = tmp_path / "absent.db"
    with pytest.raises(ValueError, match="no matching"):
        correction(cfg=CFG, account="lx", account_id="123", environment="REAL", record_id="pm1",
                   action="cancel", flow_ids=[], reason="cancelled", actor="operator", path=path)
    assert not path.exists()


def test_invalid_pending_cannot_release_manual_reserve(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    gateway = Gateway([FLOW])
    gateway.get_account_balance = lambda **kw: [{"hk_cash": 90000, "currency": "CNH", "pending_asset": float("nan")}]
    with pytest.raises(ValueError, match="invalid pending"):
        correction(cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=gateway,
                   record_id="pm1", action="settle", flow_ids=["flow1"], reason="receipt", actor="operator",
                   path=path, client=pm([SOURCE]), now=NOW)
    assert observe(path)["reserved_by_currency"] == {"HKD": 10000}


def test_pm_account_move_blocks_new_account_even_outside_window(tmp_path):
    from datetime import timedelta
    path = tmp_path / "reserve.db"
    observe(path)
    later = NOW + timedelta(days=20)
    payload = pm([{**SOURCE, "account": "sy"}]).read_cash_flows()
    payload.update(account="sy")
    payload["freshness"]["observed_at_utc"] = later.isoformat()
    result = service.observe(cfg={}, account="sy", account_id="456", environment="REAL", gateway=Gateway(),
                             client=SimpleNamespace(read_cash_flows=lambda **kw: payload), path=path, now=later)
    assert result["status"] == "unavailable"
    with service.transaction(path, persist=False) as conn:
        record = service.read_state(conn, "sy")["records"]["pm1"]
    assert record["foreign_owner"] is True


def test_frozen_withdrawal_proof_detects_new_and_settled_changes(tmp_path):
    path = tmp_path / "output_shared/state/withdrawal_reserves.sqlite3"
    initial = observe(path, rows=[])
    context = {"capacity_authority": {"trd_env": "REAL", "futu_account_id": "123"},
               "withdrawal_reserve": initial}
    def verify(rows):
        service.verify_current_withdrawals(cfg={}, account="lx", context=context,
                                           runtime_root=tmp_path, client=pm(rows), now=NOW)
    verify([])
    observe(path, rows=[])  # benign generation/observation bump must not expire the proof
    verify([])
    with pytest.raises(ValueError, match="changed"):
        verify([SOURCE])
    settled = observe(path, gateway=Gateway([FLOW]))
    assert settled["reserved_by_currency"] == initial["reserved_by_currency"] == {}
    with pytest.raises(ValueError, match="changed"):
        verify([SOURCE])


def test_foreign_conflict_shadow_does_not_block_original_owner_recovery(tmp_path):
    from domain.domain.withdrawal_reserve import reconcile, correct
    path = tmp_path / "reserve.db"
    observe(path, gateway=Gateway([FLOW]))
    with service.transaction(path) as conn:
        original = service.read_state(conn, "lx")
        shadow = reconcile(None, [{**SOURCE, "account": "sy"}], [], today=NOW.date(), account="sy",
                           binding="futu:REAL:456", flow_complete=False, funds_usable=False,
                           foreign_record_ids={"pm1"})
        service.save_state(conn, "sy", shadow)
        missing = reconcile(original, [], [], today=NOW.date(), account="lx", binding=original["binding"],
                            flow_complete=False, funds_usable=False)
        service.save_state(conn, "lx", missing)
    observe(path)  # PM restored to original attribution; destination shadow is not an owner
    with service.transaction(path, persist=False) as conn:
        current = service.read_state(conn, "lx")
    restored = correct(current, record_id="pm1", action="restore", flow_ids=[], flows={},
                       today=NOW.date(), reason="resolve disputed attribution")
    assert restored["records"]["pm1"]["status"] == "manual"


def test_missing_durable_empty_state_blocks_frozen_confirmation(tmp_path):
    path = tmp_path / "output_shared/state/withdrawal_reserves.sqlite3"
    summary = observe(path, rows=[])
    path.unlink()  # isolated fixture loss
    with pytest.raises(ValueError, match="durable withdrawal state missing"):
        service.verify_current_withdrawals(cfg={}, account="lx", context={
            "capacity_authority": {"trd_env": "REAL", "futu_account_id": "123"}, "withdrawal_reserve": summary},
            runtime_root=tmp_path, client=pm([]), now=NOW)


@pytest.mark.parametrize("persist", [False, True])
def test_observation_network_outside_write_lock_and_concurrent_edit_not_overwritten(tmp_path, persist):
    path = tmp_path / "reserve.db"
    observe(path)
    def concurrent_pm(**kwargs):
        with service.transaction(path) as writer:
            state = service.read_state(writer, "lx")
            state["records"]["pm1"]["source"]["amount"] = "-20000.00"
            service.save_state(writer, "lx", state)
        return pm([SOURCE]).read_cash_flows()
    result = service.observe(cfg={}, account="lx", account_id="123", environment="REAL", gateway=Gateway(),
                             client=SimpleNamespace(read_cash_flows=concurrent_pm), path=path, now=NOW, persist=persist)
    assert result["status"] == "unavailable"
    with service.transaction(path, persist=False) as conn:
        assert service.read_state(conn, "lx")["records"]["pm1"]["source"]["amount"] == "-20000.00"


def test_manual_network_outside_lock_and_conflict_preserves_newer_state(tmp_path):
    path = tmp_path / "reserve.db"
    observe(path)
    kwargs = dict(cfg=CFG, account="lx", account_id="123", environment="REAL", record_id="pm1",
                  action="cancel", flow_ids=[], reason="cancelled", actor="operator", path=path, now=NOW)
    preview = correction(**kwargs, client=pm([SOURCE]))
    def concurrent_pm(**kw):
        with service.transaction(path) as writer:
            state = service.read_state(writer, "lx")
            state["records"]["pm1"]["source"]["amount"] = "-20000.00"
            service.save_state(writer, "lx", state)
        return pm([SOURCE]).read_cash_flows()
    with pytest.raises(ValueError, match="changed during"):
        correction(**kwargs, client=SimpleNamespace(read_cash_flows=concurrent_pm),
                   expected_hash=preview["preview_hash"], operation_id="concurrent")
    with service.transaction(path, persist=False) as conn:
        assert service.read_state(conn, "lx")["records"]["pm1"]["source"]["amount"] == "-20000.00"


@pytest.mark.parametrize("persist", [False, True])
def test_revalidation_read_error_never_falls_back_to_old_zero(tmp_path, monkeypatch, persist):
    import sqlite3
    path = tmp_path / "reserve.db"
    observe(path, gateway=Gateway([FLOW]))
    original_read = service.read_state
    reads = []
    def fail_second(conn, account):
        reads.append(account)
        if len(reads) > 1:
            raise sqlite3.OperationalError("read failed after concurrent restore")
        return original_read(conn, account)
    monkeypatch.setattr(service, "read_state", fail_second)
    result = observe(path, persist=persist)
    assert result["status"] == "unavailable"
    assert result["reason"] == "withdrawal_state_revalidation_unavailable"


class TestReadOnlyReconcileCharacterization:
    @pytest.mark.parametrize("status,flow_mode,source_mode,reason,expected_calls", [
        ("pending", "none", "same", "ok", 2),
        ("pending", "match", "same", "ok", 2),
        ("pending", "unavailable", "same", "ok", 1),
        ("matched", "match", "same", "ok", 2),
        ("settled", "none", "same", "ok", 2),
        ("pending", "match", "increased", "withdrawal_storage_unavailable", 2),
        ("settled", "match", "missing", "withdrawal_storage_unavailable", 0),
        ("conflict", "match", "same", "withdrawal_storage_unavailable", 2),
    ])
    def test_observe_preserves_durable_state_and_full_summary(
        self, tmp_path, monkeypatch, status, flow_mode, source_mode, reason, expected_calls,
    ):
        path = tmp_path / "readonly-characterization.db"
        has_claim = status in {"matched", "settled"}
        stored = expected_state({"pm1": expected_record(status=status, flows=["flow1"] if has_claim else [])},
                                claimed={"flow1": "pm1"} if has_claim else {}, generation=7)
        stored["operations"] = {"old-operation": {"receipt": ["unchanged"]}}
        # This is only an isolated reservation fixture, never the runtime store.
        with service.transaction(path) as conn:
            service.save_state(conn, "lx", stored)
        before = path.read_bytes()

        def no_save(*args, **kwargs):
            pytest.fail("read-only observation must not save reservations")

        monkeypatch.setattr(service, "save_state", no_save)
        rows = [] if source_mode == "missing" else [
            {**SOURCE, "amount": "-12000"} if source_mode == "increased" else dict(SOURCE)
        ]
        inputs = deepcopy(rows)
        gateway = Gateway([dict(FLOW)] if flow_mode == "match" else [])
        if flow_mode == "unavailable":
            def unavailable(**kwargs):
                gateway.calls.append(kwargs)
                raise OSError("offline fixture: flows unavailable")
            gateway.get_cash_flows = unavailable
        result = observe(path, rows=rows, gateway=gateway, persist=False)
        if reason != "ok":
            assert result == {"status": "unavailable", "reason": reason, "reserved_by_currency": {}}
        else:
            stable_scope = {key: stored[key] for key in ("binding", "records", "claimed")}
            digest = sha256(json.dumps(stable_scope, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":")).encode()).hexdigest()
            assert result == {
                "state_fingerprint": digest, "status": "available", "reason": "ok",
                "reserved_by_currency": {} if status == "settled" else {"HKD": 10000.0},
                "statuses_by_currency": {} if status == "settled" else {"HKD": [status]},
                "flow_complete": flow_mode != "unavailable",
            }
        assert rows == inputs
        assert gateway.rows == ([FLOW] if flow_mode == "match" else [])
        assert path.read_bytes() == before
        with service.transaction(path, persist=False) as conn:
            assert service.read_state(conn, "lx") == stored
        assert gateway.calls == [dict(acc_id="123", trd_env="REAL", clearing_date=day)
                                 for day in ("2026-11-25", "2026-11-26")[:expected_calls]]

    @pytest.mark.parametrize("with_source", [False, True])
    def test_observe_without_store_never_creates_one(self, tmp_path, monkeypatch, with_source):
        path = tmp_path / "absent-readonly.db"

        def no_save(*args, **kwargs):
            pytest.fail("read-only observation must not create reservations")

        monkeypatch.setattr(service, "save_state", no_save)
        result = observe(path, rows=[SOURCE] if with_source else [], gateway=Gateway([FLOW]), persist=False)
        if with_source:
            assert result == {"status": "unavailable", "reason": "withdrawal_storage_unavailable",
                              "reserved_by_currency": {}}
        else:
            scope = {"binding": "futu:REAL:123", "records": {}, "claimed": {}}
            digest = sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":")).encode()).hexdigest()
            assert result == {"state_fingerprint": digest, "status": "available", "reason": "ok",
                              "reserved_by_currency": {}, "statuses_by_currency": {}, "flow_complete": True}
        assert not path.exists()


def test_reserve_and_correction_use_only_retained_pm_cash_flow_get(tmp_path):
    from src.infrastructure.portfolio_management_client import PortfolioManagementClient
    from tests.test_portfolio_management_client import _Response
    calls = []
    def respond(request, **kwargs):
        calls.append((request.method, request.full_url, request.data))
        return _Response({"success": True, **pm([SOURCE]).read_cash_flows()})
    client = PortfolioManagementClient(urlopen_fn=respond)
    path = tmp_path / "retained-http.db"
    summary = service.observe(cfg={}, account="lx", account_id="123", environment="REAL",
        gateway=Gateway(), client=client, path=path, now=NOW)
    assert summary["reserved_by_currency"] == {"HKD": 10000}
    preview = correction(cfg=CFG, account="lx", account_id="123", environment="REAL",
        gateway=Gateway([FLOW]), record_id="pm1", action="settle", flow_ids=["flow1"],
        reason="synthetic receipt", actor="offline-test", path=path, client=client, now=NOW)
    assert not preview["applied"]
    assert len(calls) == 2
    assert all(method == "GET" and url.endswith("/api/v1/cash-flows?account=lx") and body is None
               for method, url, body in calls)


@pytest.mark.parametrize(
    "extra_row",
    [
        {"acc_id": "456", "trd_env": "REAL", "currency": "CNH", "hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "fund_assets": 0, "pending_asset": 0},
        {"acc_id": "123", "trd_env": "SIMULATE", "currency": "CNH", "hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "fund_assets": 0, "pending_asset": 0},
        {"acc_id": "123", "trd_env": "REAL", "currency": "CNH", "hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "fund_assets": 0, "pending_asset": 0},
    ],
    ids=["foreign_account", "wrong_env", "duplicate_row"],
)
def test_manual_settle_rejects_mixed_or_duplicate_raw_balance_before_filtering(
    tmp_path, monkeypatch, extra_row
):
    """Finding 01: manual settle via real BrokerPortfolioPort rejects mixed/duplicate raw rows in preview & confirm."""
    from src.application import withdrawal_correction as corr_mod
    from src.application.provider_admission import require_broker_portfolio_port

    path = tmp_path / "mixed-balance.db"
    observe(path)
    valid_row = {
        "acc_id": "123", "trd_env": "REAL", "currency": "CNH",
        "hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "fund_assets": 0, "pending_asset": 0,
    }
    balance_rows = [dict(valid_row), dict(extra_row)]

    class _TransportGateway:
        def get_cash_flows(self, **kwargs):
            return [FLOW] if kwargs["clearing_date"] == FLOW["clearing_date"] else []

        def get_account_balance(self, **kwargs):
            assert kwargs.get("refresh_cache") is True
            return list(balance_rows)

        def close(self):
            pass

    port = require_broker_portfolio_port(CFG, account="lx", broker_id="futu", gateway=_TransportGateway())
    correct_calls = []
    save_calls = []
    orig_correct = corr_mod.correct
    orig_save = corr_mod.save_state
    monkeypatch.setattr(corr_mod, "correct", lambda *a, **kw: correct_calls.append(1) or orig_correct(*a, **kw))
    monkeypatch.setattr(corr_mod, "save_state", lambda *a, **kw: save_calls.append(1) or orig_save(*a, **kw))

    # 1. First preview with mixed raw rows MUST fail before correct()/save_state()
    with pytest.raises(ValueError, match="current funds unavailable"):
        correction(
            cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=port,
            record_id="pm1", action="settle", flow_ids=["flow1"],
            reason="bank receipt", actor="operator", path=path, client=pm([SOURCE]), now=NOW,
        )
    assert correct_calls == [] and save_calls == []

    # 2. Valid single row previews cleanly, then appending extra row on confirm MUST fail before save_state()
    balance_rows[:] = [dict(valid_row)]
    preview = correction(
        cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=port,
        record_id="pm1", action="settle", flow_ids=["flow1"],
        reason="bank receipt", actor="operator", path=path, client=pm([SOURCE]), now=NOW,
    )
    assert preview["applied"] is False and save_calls == []

    balance_rows[:] = [dict(valid_row), dict(extra_row)]
    with pytest.raises(ValueError, match="current funds unavailable"):
        correction(
            cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=port,
            record_id="pm1", action="settle", flow_ids=["flow1"],
            reason="bank receipt", actor="operator",
            expected_hash=preview["preview_hash"], operation_id="op-mixed-confirm",
            path=path, client=pm([SOURCE]), now=NOW,
        )
    assert save_calls == []

    # 3. Valid single row confirms, replays idempotently, and cancel/restore never query balance
    balance_rows[:] = [dict(valid_row)]
    applied = correction(
        cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=port,
        record_id="pm1", action="settle", flow_ids=["flow1"],
        reason="bank receipt", actor="operator",
        expected_hash=preview["preview_hash"], operation_id="op-valid-confirm",
        path=path, client=pm([SOURCE]), now=NOW,
    )
    assert applied["applied"] is True and len(save_calls) == 1
    assert correction(
        cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=port,
        record_id="pm1", action="settle", flow_ids=["flow1"],
        reason="bank receipt", actor="operator",
        expected_hash=preview["preview_hash"], operation_id="op-valid-confirm",
        path=path, client=pm([SOURCE]), now=NOW,
    ) == applied

    # Restore never queries balance
    balance_calls = []
    class _NoBalanceGateway(_TransportGateway):
        def get_account_balance(self, **kwargs):
            balance_calls.append(kwargs)
            raise AssertionError("restore/cancel must not query balance")

    no_bal_port = require_broker_portfolio_port(CFG, account="lx", broker_id="futu", gateway=_NoBalanceGateway())
    restored = correction(
        cfg=CFG, account="lx", account_id="123", environment="REAL", gateway=no_bal_port,
        record_id="pm1", action="restore", flow_ids=[],
        reason="rollback", actor="operator", path=path, client=pm([SOURCE]), now=NOW,
    )
    assert restored["applied"] is False and balance_calls == []


def test_auto_withdrawal_production_chain_uses_portfolio_port_and_rejects_foreign_account_id_alias(
    tmp_path, monkeypatch
):
    """Finding 09: fetch_futu_portfolio_context routes auto-withdrawal through BrokerPortfolioPort."""
    from src.application import futu_portfolio_context as fpc

    db_path = tmp_path / "auto-port.db"
    observe(db_path)
    events: list[str] = []

    class _AutoGateway:
        def __init__(self, flow_rows):
            self._flow_rows = flow_rows
            self.closed = False

        def get_account_balance(self, **kwargs):
            events.append("balance")
            return [{
                "acc_id": "123", "trd_env": "REAL", "currency": "CNH",
                "hk_cash": 90000, "us_cash": 0, "cn_cash": 0, "fund_assets": 0, "pending_asset": 0,
            }]

        def get_cash_flows(self, **kwargs):
            events.append(f"flows:{kwargs['clearing_date']}")
            return [r for r in self._flow_rows if r["clearing_date"] == kwargs["clearing_date"]]

        def get_positions(self, **kwargs):
            events.append("positions")
            return []

        def close(self):
            self.closed = True

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(service, "database_path", lambda: db_path)
    monkeypatch.setattr(service, "resolve_portfolio_management_client", lambda *a, **kw: pm([SOURCE]))
    monkeypatch.setattr(service, "datetime", _FakeDatetime)
    observed_summaries: list[dict] = []
    orig_observe = service.observe
    monkeypatch.setattr(
        service,
        "observe",
        lambda *a, **kw: observed_summaries.append(res := orig_observe(*a, **kw)) or res,
    )

    # Case A: foreign account_id alias without acc_id MUST be rejected by port (flow_complete=False, no second balance refresh)
    foreign_alias_flow = {
        "cashflow_id": "flow1", "account_id": "999", "trd_env": "REAL",
        "clearing_date": "2026-11-26", "cashflow_type": "BANK_TRANSFER_OUT",
        "currency": "HKD", "cashflow_amount": -10000,
    }
    gw_foreign = _AutoGateway([foreign_alias_flow])
    monkeypatch.setattr(fpc, "build_ready_futu_broker_gateway", lambda **_kw: gw_foreign)
    ctx_foreign = fpc.fetch_futu_portfolio_context(
        cfg=CFG, account="lx", write_cache=False, exchange_rate_observation=None,
    )
    assert observed_summaries[-1]["flow_complete"] is False
    assert ctx_foreign["withdrawal_reserve"]["reserved_by_currency"] == {"HKD": 10000}
    assert events.count("balance") == 1  # empty/failed flows -> NO second refresh
    assert gw_foreign.closed is True

    # Case B: matching flow triggers second fresh balance read BEFORE reconcile
    events.clear()
    gw_match = _AutoGateway([FLOW])
    monkeypatch.setattr(fpc, "build_ready_futu_broker_gateway", lambda **_kw: gw_match)
    ctx_match = fpc.fetch_futu_portfolio_context(
        cfg=CFG, account="lx", write_cache=False, persist_withdrawals=True, exchange_rate_observation=None,
    )
    assert observed_summaries[-1]["flow_complete"] is True
    assert ctx_match["withdrawal_reserve"]["reserved_by_currency"] == {}
    assert events.count("balance") == 2  # initial balance + refresh_withdrawal_funds before reconcile
    assert gw_match.closed is True


def test_finding09_auto_withdrawal_fresh_balance_rejects_foreign_and_conflicting_aliases(
    tmp_path, monkeypatch
):
    """Finding 09 R2: auto fresh balance validates all explicit account/env aliases on selected row."""
    from src.application import futu_portfolio_context as fpc

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    class _BalanceAliasGateway:
        def __init__(self, balance_rows):
            self._balance_rows = balance_rows
            self.closed = False
            self.balance_calls = 0

        def get_account_balance(self, **kwargs):
            self.balance_calls += 1
            return list(self._balance_rows)

        def get_cash_flows(self, **kwargs):
            return [FLOW] if kwargs["clearing_date"] == FLOW["clearing_date"] else []

        def get_positions(self, **kwargs):
            return []

        def close(self):
            self.closed = True

    base_cash = {
        "currency": "CNH",
        "hk_cash": 90000,
        "us_cash": 0,
        "cn_cash": 0,
        "fund_assets": 0,
        "pending_asset": 0,
    }
    bad_rows = [
        # Exact R2 counterexample: foreign futu_account_id + foreign environment aliases only
        [{**base_cash, "futu_account_id": "999", "environment": "SIMULATE"}],
        # Foreign environment alias with matching acc_id
        [{**base_cash, "acc_id": "123", "environment": "SIMULATE"}],
        # Intra-row conflicting account aliases
        [{**base_cash, "acc_id": "123", "futu_account_id": "999", "trd_env": "REAL"}],
        # Intra-row conflicting environment aliases
        [{**base_cash, "acc_id": "123", "trd_env": "REAL", "environment": "SIMULATE"}],
    ]

    for rows in bad_rows:
        # 1. Direct auto-mode fetch_futu_fresh_cash_balance(require_unmixed_raw=False) MUST fail closed
        with pytest.raises(ValueError, match="mismatch|conflict|unavailable"):
            fpc.fetch_futu_fresh_cash_balance(
                _BalanceAliasGateway(rows),
                cfg=CFG,
                account="lx",
                physical_account_id="123",
                environment="REAL",
                require_unmixed_raw=False,
            )

        # 2. Full auto-withdrawal production path MUST keep pending reserve held (NOT settled)
        db_path = tmp_path / f"auto-bad-{bad_rows.index(rows)}.db"
        observe(db_path)
        monkeypatch.setattr(service, "database_path", lambda: db_path)
        monkeypatch.setattr(service, "resolve_portfolio_management_client", lambda *a, **kw: pm([SOURCE]))
        monkeypatch.setattr(service, "datetime", _FakeDatetime)
        gw = _BalanceAliasGateway(rows)
        monkeypatch.setattr(fpc, "build_ready_futu_broker_gateway", lambda **_kw: gw)
        ctx = fpc.fetch_futu_portfolio_context(
            cfg=CFG, account="lx", write_cache=False, persist_withdrawals=True, exchange_rate_observation=None,
        )
        assert ctx["withdrawal_reserve"]["reserved_by_currency"] == {"HKD": 10000}
        assert gw.closed is True

    # 3. Auto mode still filters multi-row balance payloads when matching row is clean, while manual mode rejects mixed raw
    mixed_rows = [
        {**base_cash, "futu_account_id": "999", "environment": "REAL", "hk_cash": 1},
        {**base_cash, "futu_account_id": "123", "environment": "REAL", "hk_cash": 90000},
    ]
    auto_ok = fpc.fetch_futu_fresh_cash_balance(
        _BalanceAliasGateway(mixed_rows),
        cfg=CFG,
        account="lx",
        physical_account_id="123",
        environment="REAL",
        require_unmixed_raw=False,
    )
    assert auto_ok["cash_balance_reliable"] is True
    assert auto_ok["portfolio_context"]["cash_by_currency"]["HKD"] == 90000.0
    with pytest.raises(ValueError, match="unmixed|single|unavailable"):
        fpc.fetch_futu_fresh_cash_balance(
            _BalanceAliasGateway(mixed_rows),
            cfg=CFG,
            account="lx",
            physical_account_id="123",
            environment="REAL",
            require_unmixed_raw=True,
        )
