from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import threading
import time

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.position_fields import parse_exp_to_ms
from src.application.ledger.maintenance import auto_close_expired_positions
from src.application.ledger.notification_outbox import (
    build_notification_intent,
    canonical_payload_hash,
)
from src.application.ledger.repository import (
    SQLiteOptionPositionsRepository,
    with_sqlite_repo_transaction,
)
from src.application.ledger.writer import persist_trade_event_object
from src.application.trades.lifecycle_outbox import (
    BATCH_RETRY_BACKOFF_MS,
    CLAIM_LEASE_MS,
    MAX_BATCH_WAIT_MS,
    QUIET_WINDOW_MS,
    TARGET_SEND_INTERVAL_MS,
    build_notification_batch_route,
    claim_next_notification,
    claim_next_notification_batch,
    complete_notification_batch_attempt,
    dispatch_notification_batch_once,
    enqueue_notification_intent,
    mark_notification_batch_send_started,
    plan_notification_batch,
    reconcile_notification_batch,
    recover_stale_notification_batches,
)
from src.application.trades.lifecycle_batch_dispatcher import (
    LifecycleReceiptBatchDispatcher,
    resolve_lifecycle_receipt_dispatch_scope,
)


def _repo(tmp_path: Path) -> SQLiteOptionPositionsRepository:
    return SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")


def _route(*, target: str = "ou_test_target") -> dict[str, str]:
    return build_notification_batch_route(provider="feishu_app", channel="bot", target=target)


def _enqueue(
    repo: SQLiteOptionPositionsRepository,
    *,
    suffix: str,
    account: str = "lx",
    transition_type: str = "needs_review",
) -> dict:
    intent = build_notification_intent(
        case_id=f"case-{suffix}",
        transition_type=transition_type,
        resolution_revision=1,
        transition_key=f"lifecycle:case-{suffix}:{transition_type}",
        state_fingerprint=f"state-{suffix}",
        payload={
            "account": account,
            "case_id": f"case-{suffix}",
            "transition_type": transition_type,
            "symbol": f"SYM{suffix}",
        },
    )
    enqueue_notification_intent(repo, intent)
    row = repo.get_trade_lifecycle_notification(intent["outbox_id"])
    assert row is not None
    return row


def _quiet_now(rows: list[dict]) -> int:
    return max(int(row["created_at_ms"]) for row in rows) + QUIET_WINDOW_MS


def _confirmed_send(message_id: str = "provider-message-1") -> dict:
    return {
        "status": "confirmed",
        "delivery_confirmed": True,
        "message_id": message_id,
    }


def _dispatch(
    repo: SQLiteOptionPositionsRepository,
    **overrides: object,
) -> dict:
    return dispatch_notification_batch_once(repo, route=_route(), **overrides)


def _plan_batch(
    repo: SQLiteOptionPositionsRepository,
    **overrides: object,
) -> dict:
    return plan_notification_batch(repo, route=_route(), **overrides)


def test_legacy_per_row_delivery_dispatcher_is_removed() -> None:
    from src.application.trades import lifecycle_outbox

    assert not hasattr(lifecycle_outbox, "dispatch_notifications_once")


def test_twenty_four_intents_use_one_batch_and_one_receipt(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [
        _enqueue(repo, suffix=f"{index:02d}", account="lx" if index < 15 else "sy")
        for index in range(24)
    ]
    calls: list[dict] = []

    def _send(payload: dict) -> dict:
        calls.append(payload)
        return _confirmed_send()

    result = _dispatch(repo, send_fn=_send, now_ms=_quiet_now(rows), allowed_accounts={"lx", "sy"})

    assert result["status"] == "confirmed"
    assert len(calls) == 1
    assert len(calls[0]["members"]) == 24
    batch = result["batch"]
    assert batch["member_count"] == 24
    assert batch["status"] == "confirmed"
    assert batch["provider_message_id"] == "provider-message-1"
    assert batch["batch_id"] == calls[0]["batch_id"]
    assert "ou_test_target" not in str(batch["payload"])
    settled = repo.list_trade_lifecycle_notification_batch_members(batch["batch_id"])
    assert len(settled) == 24
    assert {row["status"] for row in settled} == {"confirmed"}
    assert {
        row["delivery_batch_id"] for row in settled
    } == {batch["batch_id"]}


def test_process_dispatcher_batches_lx_and_sy_into_one_provider_call(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [
        _enqueue(repo, suffix=f"dispatcher-{index:02d}", account="lx" if index < 15 else "sy")
        for index in range(24)
    ]
    calls: list[dict] = []
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=_route(),
        allowed_accounts={"lx", "sy"},
        send_fn=lambda payload: calls.append(payload)
        or _confirmed_send("provider-dispatcher-1"),
        now_ms_fn=lambda: _quiet_now(rows),
    )

    result = dispatcher.run_once()

    assert result["status"] == "confirmed"
    assert len(calls) == 1
    assert len(calls[0]["members"]) == 24
    assert result["batch"]["member_count"] == 24
    assert {
        row["status"]
        for row in repo.list_trade_lifecycle_notification_batch_members(result["batch"]["batch_id"])
    } == {"confirmed"}
    snapshot = dispatcher.snapshot()
    assert snapshot["provider_attempt_count"] == 1
    assert "ou_test_target" not in str(snapshot)


def test_process_dispatcher_preserves_route_budget_for_next_intent(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    first_row = _enqueue(repo, suffix="dispatcher-first")
    first_at = _quiet_now([first_row])
    current = [first_at]
    calls: list[str] = []
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=_route(),
        allowed_accounts={"lx"},
        send_fn=lambda payload: calls.append(str(payload["batch_id"]))
        or _confirmed_send(f"message-{len(calls)}"),
        now_ms_fn=lambda: current[0],
    )

    assert dispatcher.run_once()["status"] == "confirmed"
    second_row = _enqueue(repo, suffix="dispatcher-second")
    current[0] = max(int(second_row["created_at_ms"]) + QUIET_WINDOW_MS, first_at + QUIET_WINDOW_MS)
    if current[0] >= first_at + TARGET_SEND_INTERVAL_MS:
        current[0] = first_at + TARGET_SEND_INTERVAL_MS - 1
    held = dispatcher.run_once()
    assert held["status"] == "idle"
    assert len(calls) == 1

    current[0] = max(first_at + TARGET_SEND_INTERVAL_MS, int(second_row["created_at_ms"]) + QUIET_WINDOW_MS)
    assert dispatcher.run_once()["status"] == "confirmed"
    assert len(calls) == 2


def test_dispatch_scope_uses_source_receipt_enable_precedence() -> None:
    scope = resolve_lifecycle_receipt_dispatch_scope(
        {
            "receipt": {"enabled": False},
            "sources": [
                {
                    "id": "lx",
                    "account": "lx",
                    "enabled": True,
                    "receipt": {"enabled": False},
                    "account_mapping": {"REAL_LX": "lx"},
                },
                {
                    "id": "sy",
                    "account": "sy",
                    "enabled": True,
                    "receipt": {"enabled": True},
                    "account_mapping": {"REAL_SY": "sy"},
                },
                {
                    "id": "disabled",
                    "account": "zz",
                    "enabled": False,
                    "receipt": {"enabled": True},
                    "account_mapping": {"REAL_ZZ": "zz"},
                },
            ],
        }
    )

    assert scope["allowed_accounts"] == ["sy"]
    assert scope["receipt_config"] == {"enabled": True}


@pytest.mark.parametrize(
    "source, fallback, accounts",
    [
        (None, {}, []),
        ({"account": " LX ", "account_mapping": {"one": " SY ", "two": "lx", "empty": None}}, {}, ["lx", "sy"]),
        ({"account": "lx", "enabled": False}, {}, []),
        ({"account": "lx", "enabled": "false"}, {}, ["lx"]),
        ({"account": "lx"}, {"enabled": False}, []),
        ({"account": "lx", "receipt": {}}, {"enabled": False}, ["lx"]),
        ({"account": "lx", "receipt": None}, {"enabled": False}, []),
        ({"account": "lx", "receipt": "invalid"}, {"enabled": True}, ["lx"]),
        ({"account": "lx", "receipt": {"enabled": False}}, {}, []),
        ({"account_mapping": ["lx"]}, {}, []),
    ],
)
def test_receipt_scope_and_cli_preserve_source_qualification(source, fallback, accounts) -> None:
    from src.interfaces.cli.option_positions import _lifecycle_receipt_enabled_accounts

    config = {"receipt": fallback, "sources": [source]}
    original = copy.deepcopy(config)
    assert resolve_lifecycle_receipt_dispatch_scope(config)["allowed_accounts"] == accounts
    assert _lifecycle_receipt_enabled_accounts(config) == set(accounts)
    assert config == original


def test_dispatch_scope_preserves_first_receipt_and_shallow_copy() -> None:
    nested = {"label": "kept"}
    first = {"enabled": True, "nested": nested}
    config = {
        "receipt": {"enabled": False},
        "sources": [
            {"account": "sy", "receipt": first},
            {"account": "lx", "receipt": {"enabled": True, "nested": {"label": "later"}}},
        ],
    }
    scope = resolve_lifecycle_receipt_dispatch_scope(config)
    assert scope["allowed_accounts"] == ["lx", "sy"]
    assert scope["receipt_config"] == first
    assert scope["receipt_config"] is not first
    assert scope["receipt_config"]["nested"] is nested
    scope["receipt_config"]["enabled"] = False
    assert first["enabled"] is True


def test_dispatcher_close_cancels_cancellable_poll_wait(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=_route(),
        allowed_accounts={"lx"},
        send_fn=lambda _payload: (_ for _ in ()).throw(
            AssertionError("idle dispatcher must not send")
        ),
        poll_interval_sec=1.0,
    )

    dispatcher.start()
    deadline = time.monotonic() + 2
    while (
        dispatcher.snapshot()["poll_count"] < 1
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    started_at = time.monotonic()
    dispatcher.close()

    assert time.monotonic() - started_at < 0.5
    assert dispatcher.snapshot()["status"] == "stopped"
    dispatcher.close()
    assert dispatcher.snapshot()["status"] == "stopped"


def test_repeated_dispatcher_error_is_visible_without_log_storm(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.trades import lifecycle_batch_dispatcher

    def _raise(*_args, **_kwargs):
        raise RuntimeError("sqlite unavailable")

    logs: list[str] = []
    monkeypatch.setattr(lifecycle_batch_dispatcher, "dispatch_notification_batch_once", _raise)
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=_repo(tmp_path),
        route=_route(),
        allowed_accounts={"lx"},
        send_fn=lambda _payload: {},
        log_fn=logs.append,
    )

    assert dispatcher.run_once()["status"] == "error"
    assert dispatcher.run_once()["status"] == "error"

    snapshot = dispatcher.snapshot()
    assert snapshot["poll_count"] == 2
    assert snapshot["last_error"] == "RuntimeError: sqlite unavailable"
    assert len(logs) == 1


def test_blocking_provider_does_not_hold_ledger_or_process_lock(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    row = _enqueue(repo, suffix="blocking", account="lx")
    current = _quiet_now([row])
    provider_started = threading.Event()
    provider_release = threading.Event()
    process_lock = threading.RLock()

    def _blocking_send(_payload: dict) -> dict:
        provider_started.set()
        assert provider_release.wait(2)
        return _confirmed_send("provider-blocking-1")

    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=_route(),
        allowed_accounts={"lx"},
        send_fn=_blocking_send,
        poll_interval_sec=0.01,
        now_ms_fn=lambda: current,
    )
    dispatcher.start()
    try:
        assert provider_started.wait(2)

        def _independent_ledger_write() -> dict:
            with process_lock:
                return _enqueue(repo, suffix="while-provider-blocked", account="lx")

        with ThreadPoolExecutor(max_workers=1) as executor:
            written = executor.submit(_independent_ledger_write).result(timeout=0.5)
        assert written["status"] == "pending"
    finally:
        provider_release.set()
        dispatcher.close()

    batches = repo.list_trade_lifecycle_notification_batches()
    assert len(batches) == 1
    assert batches[0]["status"] == "confirmed"


def test_dispatcher_ledger_write_serializes_auto_close_projection_refresh(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.application.trades import lifecycle_batch_dispatcher

    database = tmp_path / "ledger.sqlite3"
    dispatcher_repo = SQLiteOptionPositionsRepository(database)
    auto_close_repo = SQLiteOptionPositionsRepository(database)
    persist_trade_event_object(
        auto_close_repo,
        TradeEvent(
            event_id="seed-expired-put",
            event_type="open",
            event_time_ms=1000,
            contract_key=ContractKey.from_values(
                broker="富途",
                account="lx",
                underlying_symbol="NVDA",
                option_type="put",
                strike=100,
                expiration_ymd="2026-04-17",
                        ),
            contracts=1,
            price=1.0,
            currency="USD",
            source="test_seed_open_lot",
            multiplier=100,
            lot_id="lot-expired-put",
            raw_payload={
                # §9.2 step 3: the short put side travels as the trade side.
                "side": "sell",
                "source_type": "test_seed",
            },
        ),
    )
    positions = [
        dict(item["fields"], record_id=item["record_id"])
        for item in auto_close_repo.list_position_lots()
    ]
    positions[0]["_auto_close_underlying_spot"] = 101
    events_before = auto_close_repo.list_trade_events()
    as_of_ms = parse_exp_to_ms("2026-04-20")
    assert as_of_ms is not None

    dispatcher_write_started = threading.Event()
    release_dispatcher_write = threading.Event()
    auto_close_started = threading.Event()
    auto_close_writer_entered = threading.Event()

    def _hold_dispatcher_write(repo, **_kwargs):
        def _run(_sqlite_repo, _conn):
            dispatcher_write_started.set()
            assert release_dispatcher_write.wait(2)
            return {"status": "idle", "reason": "test_write_complete"}

        return with_sqlite_repo_transaction(repo, _run)

    monkeypatch.setattr(lifecycle_batch_dispatcher, "dispatch_notification_batch_once", _hold_dispatcher_write)
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=dispatcher_repo,
        route=_route(),
        allowed_accounts={"lx"},
        send_fn=lambda _payload: (_ for _ in ()).throw(
            AssertionError("provider must not run in this regression")
        ),
    )
    real_auto_close_writer_connection = auto_close_repo._writer_connection

    @contextmanager
    def _observed_auto_close_writer_connection(*, begin_immediate: bool = False):
        with real_auto_close_writer_connection(begin_immediate=begin_immediate) as conn:
            auto_close_writer_entered.set()
            yield conn

    monkeypatch.setattr(auto_close_repo, "_writer_connection", _observed_auto_close_writer_connection)

    def _run_auto_close():
        auto_close_started.set()
        return auto_close_expired_positions(auto_close_repo, positions, as_of_ms=as_of_ms, grace_days=1, max_close=5)

    with ThreadPoolExecutor(max_workers=2) as executor:
        dispatcher_future = executor.submit(dispatcher.run_once)
        assert dispatcher_write_started.wait(1)
        auto_close_future = executor.submit(_run_auto_close)
        try:
            assert auto_close_started.wait(1)
            assert not auto_close_writer_entered.wait(0.1)
            assert not auto_close_future.done()
        finally:
            release_dispatcher_write.set()

        assert dispatcher_future.result(timeout=2)["status"] == "idle"
        auto_close_result = auto_close_future.result(timeout=2).to_payload()

    assert auto_close_writer_entered.is_set()
    assert auto_close_result["applied"] == []
    assert auto_close_result["errors"] == []
    assert auto_close_result["decisions"][0]["skip_reason"] == "expiry_assignment_review_required"
    assert auto_close_result["decisions"][0]["patch"] is None
    assert auto_close_repo.list_position_lots()[0]["fields"]["status"] == "open"
    assert auto_close_repo.list_position_lots()[0]["fields"]["contracts_open"] == 1
    assert auto_close_repo.list_trade_events() == events_before


def test_quiet_window_and_oldest_max_wait_are_both_enforced(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    first = _enqueue(repo, suffix="old")
    second = _enqueue(repo, suffix="new")
    base = min(int(first["created_at_ms"]), int(second["created_at_ms"]))
    with repo._connect() as conn:
        conn.execute(
            """
            UPDATE trade_lifecycle_notification_outbox
            SET created_at_ms = ?, updated_at_ms = ?
            WHERE outbox_id = ?
            """,
            (base, base, first["outbox_id"]),
        )
        conn.execute(
            """
            UPDATE trade_lifecycle_notification_outbox
            SET created_at_ms = ?, updated_at_ms = ?
            WHERE outbox_id = ?
            """,
            (
                base + MAX_BATCH_WAIT_MS - 5_000,
                base + MAX_BATCH_WAIT_MS - 5_000,
                second["outbox_id"],
            ),
        )

    waiting = _plan_batch(repo, now_ms=base + MAX_BATCH_WAIT_MS - 1, apply_changes=False)
    forced = _plan_batch(repo, now_ms=base + MAX_BATCH_WAIT_MS, apply_changes=False)

    assert waiting["status"] == "waiting"
    assert forced["status"] == "ready"
    assert forced["reason"] == "max_wait_elapsed"
    assert forced["candidate_count"] == 2


def test_batch_binding_is_atomic_and_old_claim_predicate_fails_closed(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [_enqueue(repo, suffix=str(index)) for index in range(3)]
    planned = _plan_batch(repo, now_ms=_quiet_now(rows))

    assert planned["status"] == "created"
    members = repo.list_trade_lifecycle_notification_batch_members(planned["batch"]["batch_id"])
    assert len(members) == 3
    assert {row["status"] for row in members} == {"batched"}
    assert claim_next_notification(repo, now_ms=_quiet_now(rows)) is None


def test_concurrent_planners_create_exactly_one_batch(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [_enqueue(repo, suffix=str(index)) for index in range(5)]
    current = _quiet_now(rows)

    def _plan() -> dict:
        return _plan_batch(repo, now_ms=current)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _value: _plan(), range(2)))

    assert {result["status"] for result in results} == {
        "created",
        "active_batch",
    }
    batches = repo.list_trade_lifecycle_notification_batches()
    assert len(batches) == 1
    assert batches[0]["member_count"] == 5


def test_explicit_failure_retries_same_batch_and_stops_at_three(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    row = _enqueue(repo, suffix="retry")
    first_at = _quiet_now([row])
    seen_batch_ids: list[str] = []

    def _reject(payload: dict) -> dict:
        seen_batch_ids.append(str(payload["batch_id"]))
        return {
            "status": "explicit_failed",
            "explicit_pre_acceptance_failure": True,
            "error": "provider rejected before acceptance",
        }

    first = _dispatch(repo, send_fn=_reject, now_ms=first_at)
    first_batch = first["batch"]
    assert first_batch["attempt_count"] == 1
    assert first_batch["status"] == "explicit_failed"
    assert repo.get_trade_lifecycle_notification(row["outbox_id"])["status"] == "batched"

    second_at = int(first_batch["next_attempt_at_ms"])
    second = _dispatch(repo, send_fn=_reject, now_ms=second_at)
    assert second["batch"]["attempt_count"] == 2
    assert (
        int(second["batch"]["next_attempt_at_ms"])
        == second_at + BATCH_RETRY_BACKOFF_MS[1]
    )

    third_at = int(second["batch"]["next_attempt_at_ms"])
    third = _dispatch(repo, send_fn=_reject, now_ms=third_at)
    assert third["batch"]["attempt_count"] == 3
    assert third["batch"]["next_attempt_at_ms"] is None
    terminal_member = repo.get_trade_lifecycle_notification(row["outbox_id"])
    assert terminal_member["status"] == "explicit_failed"
    assert terminal_member["attempt_count"] == 3

    fourth = _dispatch(repo, send_fn=_reject, now_ms=third_at + TARGET_SEND_INTERVAL_MS)
    assert fourth["status"] == "idle"
    assert len(seen_batch_ids) == 3
    assert len(set(seen_batch_ids)) == 1


def test_route_budget_holds_new_intent_for_sixty_seconds(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    first_row = _enqueue(repo, suffix="first")
    first_at = _quiet_now([first_row])
    calls: list[str] = []

    def _confirm(payload: dict) -> dict:
        calls.append(str(payload["batch_id"]))
        return _confirmed_send(f"message-{len(calls)}")

    first = _dispatch(repo, send_fn=_confirm, now_ms=first_at)
    assert first["status"] == "confirmed"
    second_row = _enqueue(repo, suffix="second")
    quiet_ready = max(first_at + QUIET_WINDOW_MS, int(second_row["created_at_ms"]) + QUIET_WINDOW_MS)
    held_at = min(quiet_ready, first_at + TARGET_SEND_INTERVAL_MS - 1)
    held = _dispatch(repo, send_fn=_confirm, now_ms=held_at)
    assert held["status"] == "idle"
    released_at = max(first_at + TARGET_SEND_INTERVAL_MS, int(second_row["created_at_ms"]) + QUIET_WINDOW_MS)
    released = _dispatch(repo, send_fn=_confirm, now_ms=released_at)
    assert released["status"] == "confirmed"
    assert len(calls) == 2


def test_stale_claim_recovers_but_stale_send_freezes_whole_batch(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [_enqueue(repo, suffix=str(index)) for index in range(2)]
    planned_at = _quiet_now(rows)
    planned = _plan_batch(repo, now_ms=planned_at)
    batch_id = planned["batch"]["batch_id"]
    first_claim = claim_next_notification_batch(repo, now_ms=planned_at, claim_id="claim-1")
    assert first_claim is not None
    recovered_at = planned_at + CLAIM_LEASE_MS + 1
    recovered = recover_stale_notification_batches(repo, now_ms=recovered_at)
    assert recovered["reclaimed_claimed_count"] == 1
    assert repo.get_trade_lifecycle_notification_batch(batch_id)["status"] == "pending"
    assert {
        row["status"]
        for row in repo.list_trade_lifecycle_notification_batch_members(batch_id)
    } == {"batched"}

    second_claim = claim_next_notification_batch(repo, now_ms=recovered_at, claim_id="claim-2")
    assert second_claim is not None
    mark_notification_batch_send_started(repo, batch_id=batch_id, claim_id="claim-2", now_ms=recovered_at)
    frozen = recover_stale_notification_batches(repo, now_ms=recovered_at + CLAIM_LEASE_MS + 1)
    assert frozen["frozen_unknown_count"] == 1
    assert repo.get_trade_lifecycle_notification_batch(batch_id)["status"] == "unknown"
    assert {
        row["status"]
        for row in repo.list_trade_lifecycle_notification_batch_members(batch_id)
    } == {"unknown"}


def test_stale_claims_do_not_consume_provider_attempt_budget(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    row = _enqueue(repo, suffix="claim-recovery")
    current = _quiet_now([row])
    batch_id = _plan_batch(repo, now_ms=current)["batch"]["batch_id"]

    for index in range(3):
        claimed = claim_next_notification_batch(repo, now_ms=current, claim_id=f"claim-{index}")
        assert claimed is not None
        assert claimed["attempt_count"] == 0
        current += CLAIM_LEASE_MS + 1
        recovered = recover_stale_notification_batches(repo, now_ms=current)
        assert recovered["reclaimed_claimed_count"] == 1
        assert repo.get_trade_lifecycle_notification_batch(batch_id)["attempt_count"] == 0

    final_claim = claim_next_notification_batch(repo, now_ms=current, claim_id="claim-final")
    assert final_claim is not None
    started = mark_notification_batch_send_started(repo, batch_id=batch_id, claim_id="claim-final", now_ms=current)
    assert started["attempt_count"] == 1


def test_unknown_batch_resend_creates_one_compensating_intent_per_member(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    rows = [_enqueue(repo, suffix=str(index)) for index in range(2)]
    result = _dispatch(repo, send_fn=lambda _payload: {"status": "unknown"}, now_ms=_quiet_now(rows))
    batch_id = result["batch"]["batch_id"]

    resend = reconcile_notification_batch(
        repo,
        batch_id=batch_id,
        action="resend",
        broker_ref="provider-check-1",
        note="provider acceptance could not be proven",
        apply_changes=True,
        now_ms=_quiet_now(rows) + 1,
    )

    assert resend["compensating_intent_count"] == 2
    assert repo.get_trade_lifecycle_notification_batch(batch_id)["status"] == "unknown"
    compensating = resend["compensating_intents"]
    assert {row["status"] for row in compensating} == {"pending"}
    assert {
        row["delivery_batch_id"] for row in compensating
    } == {None}
    assert {
        row["payload"]["compensates_batch_id"]
        for row in compensating
    } == {batch_id}


def test_suppressed_and_confirmed_legacy_rows_are_not_reactivated(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    suppressed = build_notification_intent(
        case_id="case-suppressed",
        transition_type="needs_review",
        resolution_revision=1,
        transition_key="lifecycle:case-suppressed:needs_review",
        state_fingerprint="state-suppressed",
        payload={"account": "lx", "case_id": "case-suppressed"},
        status="suppressed",
    )
    assert repo.insert_trade_lifecycle_notification_once(suppressed)
    confirmed = _enqueue(repo, suffix="confirmed")
    assert repo.compare_and_set_trade_lifecycle_notification(
        outbox_id=confirmed["outbox_id"],
        expected_status="pending",
        new_status="confirmed",
        fields={"confirmed_at_ms": int(confirmed["created_at_ms"])},
    )

    preview = _plan_batch(
        repo,
        now_ms=max(
            int(confirmed["created_at_ms"]),
            int(
                repo.get_trade_lifecycle_notification(
                    suppressed["outbox_id"]
                )["created_at_ms"]
            ),
        )
        + MAX_BATCH_WAIT_MS,
        apply_changes=False,
    )

    assert preview["status"] == "idle"
    for outbox_id in (suppressed["outbox_id"], confirmed["outbox_id"]):
        assert repo.get_trade_lifecycle_notification(outbox_id)["delivery_batch_id"] is None


def test_terminal_completion_rolls_back_when_member_cardinality_changes(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    row = _enqueue(repo, suffix="cardinality")
    current = _quiet_now([row])
    batch = _plan_batch(repo, now_ms=current)["batch"]
    claimed = claim_next_notification_batch(repo, now_ms=current, claim_id="claim-cardinality")
    assert claimed is not None
    mark_notification_batch_send_started(repo, batch_id=batch["batch_id"], claim_id="claim-cardinality", now_ms=current)
    with repo._connect() as conn:
        conn.execute(
            """
            UPDATE trade_lifecycle_notification_outbox
            SET status = 'unknown'
            WHERE outbox_id = ?
            """,
            (row["outbox_id"],),
        )

    with pytest.raises(ValueError) as _caught:
        complete_notification_batch_attempt(
            repo,
            batch_id=batch["batch_id"],
            claim_id="claim-cardinality",
            outcome="confirmed",
            now_ms=current + 1,
        )
    exc = _caught.value
    assert "member mismatch" in str(exc)
    assert repo.get_trade_lifecycle_notification_batch(batch["batch_id"])["status"] == "send_started"


@pytest.mark.parametrize("tamper", ("member_id", "payload_hash", "payload"))
def test_repository_rejects_frozen_member_mismatch(
    tmp_path: Path,
    tamper: str,
) -> None:
    repo = _repo(tmp_path)
    rows = [
        _enqueue(repo, suffix="tamper-a"),
        _enqueue(repo, suffix="tamper-b"),
    ]
    preview = _plan_batch(repo, now_ms=_quiet_now(rows), apply_changes=False)
    batch = copy.deepcopy(preview["batch"])
    member_ids = [row["outbox_id"] for row in rows]
    if tamper == "member_id":
        batch["payload"]["members"][0]["outbox_id"] = "outbox_wrong"
    elif tamper == "payload_hash":
        batch["payload"]["members"][0]["payload_hash"] = "wrong"
    else:
        batch["payload"]["members"][0]["payload"]["symbol"] = "WRONG"
    batch["payload_hash"] = canonical_payload_hash(batch["payload"])

    with pytest.raises(ValueError):
        repo.insert_trade_lifecycle_notification_batch_once(batch, member_outbox_ids=member_ids)

    assert repo.list_trade_lifecycle_notification_batches() == []
    for row in rows:
        stored = repo.get_trade_lifecycle_notification(row["outbox_id"])
        assert stored["status"] == "pending"
        assert stored["delivery_batch_id"] is None


def test_dispatcher_wakeup_triggers_immediate_poll(tmp_path: Path) -> None:
    import threading
    import time
    from src.application.trades.lifecycle_batch_dispatcher import LifecycleReceiptBatchDispatcher

    repo = _repo(tmp_path)
    first_poll = threading.Event()
    second_poll = threading.Event()
    polls = 0
    dispatcher = LifecycleReceiptBatchDispatcher(
        repo=repo,
        route={"channel": "feishu", "target": "chat-1"},
        allowed_accounts=["lx"],
        send_fn=lambda payload: {"status": "confirmed", "payload": payload},
        poll_interval_sec=30.0,
    )
    original_run_once = dispatcher._run_once_locked

    def _counting_run_once():
        nonlocal polls
        result = original_run_once()
        polls += 1
        if polls >= 1:
            first_poll.set()
        if polls >= 2:
            second_poll.set()
        return result

    dispatcher._run_once_locked = _counting_run_once
    dispatcher.start()
    try:
        assert first_poll.wait(timeout=2.0)
        started = time.monotonic()
        dispatcher.wakeup()
        assert second_poll.wait(timeout=2.0)
        assert time.monotonic() - started < 5.0
    finally:
        dispatcher.close(timeout_sec=2.0)


def test_dispatcher_idle_fast_path_skips_db_transactions_and_detects_new_outbox_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from src.application.trades import lifecycle_batch_dispatcher as lbd

    repo = _repo(tmp_path)
    calls = 0
    original_connect = repo._connect

    def counting_connect():
        nonlocal calls
        calls += 1
        return original_connect()

    monkeypatch.setattr(repo, "_connect", counting_connect)
    # Age db files past the 1s mtime settle window so the idle fast-path engages deterministically.
    past = time.time() - 5.0
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{repo.db_path}{suffix}")
        if target.exists():
            os.utime(target, (past, past))

    sent: list[dict] = []
    dispatcher = lbd.LifecycleReceiptBatchDispatcher(
        repo=repo,
        route=_route(),
        allowed_accounts=["lx"],
        send_fn=lambda payload: sent.append(payload) or _confirmed_send("msg-after-idle"),
        poll_interval_sec=1.0,
    )
    assert dispatcher.run_once()["status"] == "idle"
    first_calls = calls
    assert first_calls > 0

    for _ in range(10):
        res = dispatcher.run_once()
        assert res["status"] == "idle"
        assert res["reason"] == "no_eligible_unbound_intents"
        assert res["recovery"] == {
            "reclaimed_claimed_count": 0,
            "frozen_unknown_count": 0,
        }
    assert calls == first_calls  # Zero additional SQLite connections while untouched & empty.

    # A new intent inserted directly into SQLite (including cross-process) invalidates the stamp immediately.
    row = _enqueue(repo, suffix="after-idle")
    dispatcher._now_ms_fn = lambda: _quiet_now([row])
    res = dispatcher.run_once()
    assert res["status"] == "confirmed"
    assert len(sent) == 1
    assert calls > first_calls

    # Freshly modified DB (mtime within settle window) must NOT record an idle stamp prematurely.
    fresh_repo = _repo(tmp_path / "fresh")
    fresh_dispatcher = lbd.LifecycleReceiptBatchDispatcher(
        repo=fresh_repo,
        route=_route(),
        allowed_accounts=["lx"],
        send_fn=lambda payload: _confirmed_send("unused"),
        poll_interval_sec=1.0,
    )
    assert fresh_dispatcher.run_once()["status"] == "idle"
    assert fresh_dispatcher._idle_stamp is None
