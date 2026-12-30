"""Comprehensive regressions for Plan B: trade_inbox_evidence dedup, 2-stage SQL,
wheel_capacity O(1) verification, internal snapshot-mismatch diagnostics, and guarded compaction.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from contextlib import closing, redirect_stdout
from typing import Any

import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.trade_execution import structured_deal_keys_from_ledger_event
from src.application import assignment_cash_reserve_bridge as bridge
from src.application.assignment_cash_reserve import (
    create_action_preview,
    execute_action_preview,
)
from src.application.ledger.assignment_snapshot import (
    _read_trade_source_inbox_state_fingerprint_readonly,
    read_coherent_ledger_assignment_snapshot,
)
from src.application.ledger.decision_snapshot import decision_state_snapshot
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.store_resolution import LEDGER_DB_RELATIVE_PATH
from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact
from src.application.trades.auto_intake import _bind_push_payload_to_source
from src.application.trades.backfill import _bind_backfill_payload_to_source
from src.application.trades.deal_identity import broker_deal_key_from_payload
from src.application.trades.inbox import (
    TRADE_INTAKE_ADAPTER_VERSIONS,
    canonical_trade_evidence_payload_hash,
    enqueue_trade_payload,
    mark_trade_payload_handled,
    read_trade_payload,
    read_trade_source_evidence,
    trade_payload_evidence_ref,
)
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.trades.inbox_compaction import compact_trade_inbox_evidence
from src.application.trades.intake import _trusted_push_source_context
from src.application.trades.source_constraints import (
    TRADE_EVIDENCE_SET_REF_PREFIX,
    read_account_trade_source_constraints,
)
from src.application.trades.state_reconcile import _audit_push_context
from domain.domain.withdrawal_reserve import reserve_summary as withdrawal_reserve_summary
from src.application.withdrawal_reserve import (
    save_state as save_withdrawal_state,
    transaction as withdrawal_transaction,
)


def _sqlite_change_counter(db_path: Path) -> int:
    with db_path.open("rb") as fh:
        hdr = fh.read(28)
    assert len(hdr) == 28 and hdr.startswith(b"SQLite format 3\x00")
    return int.from_bytes(hdr[24:28], "big")


def _wal_snapshot(db_path: Path) -> tuple[bool, int, bytes]:
    wal = Path(f"{db_path}-wal")
    if not wal.is_file():
        return (False, 0, b"")
    data = wal.read_bytes()
    return (True, len(data), data)


def _raw_deal(
    *,
    deal_id: str = "deal-1001",
    order_id: str = "ord-1001",
    futu_account_id: str = "1001",
    code: str = "US.AAPL261218P100000",
    price: str = "2.50",
    qty: str = "1",
    status: str | None = "OK",
    create_time: str = "2026-12-01 10:00:00.000",
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "deal_id": deal_id,
        "order_id": order_id,
        "futu_account_id": futu_account_id,
        "trd_acc_id": futu_account_id,
        "acc_id": futu_account_id,
        "trd_env": "REAL",
        "code": code,
        "trd_side": "SELL",
        "qty": qty,
        "price": price,
        "create_time": create_time,
    }
    if status is not None:
        out["status"] = status
    out.update(extra)
    return out


def _seed_legacy_raw_backfill_rows(
    inbox_path: Path,
    *,
    inbox_id: str,
    deal_key: str,
    base_payload: dict[str, Any],
    timestamps: list[tuple[int, str, str, str]],
) -> list[str]:
    """Insert pre-upgrade raw-hashed backfill rows (with query_start_utc/query_end_utc)."""
    from domain.domain.source_evidence import build_source_evidence

    inserted_hashes: list[str] = []
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        for received_ms, recv_utc, q_start, q_end in timestamps:
            legacy_payload = deepcopy(base_payload)
            legacy_payload["_trade_intake_source"] = {
                **dict(base_payload.get("_trade_intake_source") or {}),
                "received_at_utc": recv_utc,
                "query_start_utc": q_start,
                "query_end_utc": q_end,
            }
            raw_json = json.dumps(legacy_payload, ensure_ascii=False, sort_keys=True)
            raw_hash = hashlib.sha256(raw_json.encode()).hexdigest()
            ev = build_source_evidence(
                source="backfill",
                source_id=str(legacy_payload["_trade_intake_source"]["source_id"]),
                account=str(legacy_payload["_trade_intake_source"]["account"]),
                data_type="execution",
                source_record_identity=deal_key,
                payload_version="provider/unversioned",
                content_digest=raw_hash,
                received_at_ms=received_ms,
                original_time=legacy_payload.get("create_time"),
                source_timezone="America/New_York",
                adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
            )
            ev["evidence_set_ref"] = trade_payload_evidence_ref(inbox_id)
            conn.execute(
                """INSERT INTO trade_inbox_evidence
                (inbox_id, source, payload_hash, payload_json, received_at_ms, evidence_id, evidence_json)
                VALUES (?, 'backfill', ?, ?, ?, ?, ?)""",
                (
                    inbox_id,
                    raw_hash,
                    raw_json,
                    received_ms,
                    ev["evidence_id"],
                    json.dumps(ev, ensure_ascii=False, sort_keys=True),
                ),
            )
            inserted_hashes.append(raw_hash)
    return inserted_hashes


# ---------------------------------------------------------------------------
# 1. Repeat backfill zero-write idempotency (fresh DB & legacy pre-upgrade DB)
# ---------------------------------------------------------------------------


def test_bind_backfill_payload_omits_query_window_fields() -> None:
    bound = _bind_backfill_payload_to_source(
        _raw_deal(),
        futu_account_ids=["1001"],
        account_mapping={"1001": "lx"},
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:50:00+00:00",
        diagnostics={
            "window_start_utc": "2026-12-30T01:50:00+00:00",
            "window_end_utc": "2026-12-30T07:50:00+00:00",
        },
    )
    src = bound["_trade_intake_source"]
    assert src["transport"] == "poll"
    assert src["account"] == "lx"
    assert src["received_at_utc"] == "2026-12-30T07:50:00+00:00"
    assert "query_start_utc" not in src
    assert "query_end_utc" not in src


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
@pytest.mark.parametrize("legacy_store", [False, True])
def test_repeat_backfill_is_zero_write_idempotent_fresh_and_legacy(
    tmp_path: Path,
    journal_mode: str,
    legacy_store: bool,
) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, tmp_path / "inbox.sqlite3")
    mapping = {"1001": "lx"}

    first_bound = _bind_backfill_payload_to_source(
        _raw_deal(),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:45:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(first_bound, account_mapping=mapping)
    assert deal_key

    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=first_bound,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )

    if legacy_store:
        # Simulate pre-upgrade store: replace canonical row with 3 legacy raw-hash rows
        # carrying query_start_utc and query_end_utc, and update trade_inbox.payload_json
        # to the legacy payload format too.
        legacy_first = deepcopy(first_bound)
        legacy_first["_trade_intake_source"].update(
            {
                "received_at_utc": "2026-12-30T07:30:00+00:00",
                "query_start_utc": "2026-12-30T01:30:00+00:00",
                "query_end_utc": "2026-12-30T07:30:00+00:00",
            }
        )
        with closing(sqlite3.connect(inbox_path)) as conn, conn:
            conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
            conn.execute("DELETE FROM trade_inbox_evidence WHERE inbox_id = ?", (inbox_id,))
            conn.execute(
                "UPDATE trade_inbox SET payload_json = ? WHERE inbox_id = ?",
                (json.dumps(legacy_first, ensure_ascii=False, sort_keys=True), inbox_id),
            )
        _seed_legacy_raw_backfill_rows(
            inbox_path,
            inbox_id=inbox_id,
            deal_key=deal_key,
            base_payload=first_bound,
            timestamps=[
                (1_798_615_800_000, "2026-12-30T07:30:00+00:00", "2026-12-30T01:30:00+00:00", "2026-12-30T07:30:00+00:00"),
                (1_798_616_100_000, "2026-12-30T07:35:00+00:00", "2026-12-30T01:35:00+00:00", "2026-12-30T07:35:00+00:00"),
                (1_798_616_400_000, "2026-12-30T07:40:00+00:00", "2026-12-30T01:40:00+00:00", "2026-12-30T07:40:00+00:00"),
            ],
        )

    with closing(sqlite3.connect(inbox_path)) as conn:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        if journal_mode == "wal":
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

    # Keep a reader open in WAL mode to mimic live service with active -shm/-wal.
    wal_holder = (
        sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)
        if journal_mode == "wal"
        else None
    )
    try:
        if wal_holder is not None:
            wal_holder.execute("SELECT 1 FROM trade_inbox LIMIT 1").fetchone()

        with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
            count_before = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        expected_count = 3 if legacy_store else 1
        assert count_before == expected_count

        counter_before = _sqlite_change_counter(inbox_path)
        wal_before = _wal_snapshot(inbox_path)
        inbox_fp_before = _read_trade_source_inbox_state_fingerprint_readonly(ledger_path)
        snap_before = decision_state_snapshot(repo, account="lx", portfolio_scope_id="account:lx")
        assert snap_before["snapshot_status"] == "trusted"
        decision_fp_before = snap_before["decision_state_fingerprint"]

        # 3 consecutive 5-minute backfill polls with advancing received_at_utc
        for ts in (
            "2026-12-30T07:50:00+00:00",
            "2026-12-30T07:55:00+00:00",
            "2026-12-30T08:00:00+00:00",
        ):
            repeat_payload = _bind_backfill_payload_to_source(
                _raw_deal(),
                futu_account_ids=["1001"],
                account_mapping=mapping,
                host="127.0.0.1",
                port=11111,
                observed_at_utc=ts,
            )
            returned_id = enqueue_trade_payload(
                inbox_path,
                payload=repeat_payload,
                source="backfill",
                broker_deal_key=deal_key,
                repo=repo,
                adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
            )
            assert returned_id == inbox_id

        with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
            count_after = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        stored = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
        assert stored is not None
        assert stored["status"] == "handled"
        assert count_after == count_before
        assert _sqlite_change_counter(inbox_path) == counter_before
        assert _wal_snapshot(inbox_path) == wal_before
        assert _read_trade_source_inbox_state_fingerprint_readonly(ledger_path) == inbox_fp_before
        snap_after = decision_state_snapshot(repo, account="lx", portfolio_scope_id="account:lx")
        assert snap_after["decision_state_fingerprint"] == decision_fp_before
    finally:
        if wal_holder is not None:
            wal_holder.close()


# ---------------------------------------------------------------------------
# 2. 1-byte economic/status/source drift MUST fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutation", "expected_status", "expected_reason"),
    [
        ({"price": "2.51"}, "conflict", "broker_economic_payload_conflict"),
        ({"qty": "2"}, "conflict", "broker_economic_payload_conflict"),
        ({"status": "CANCELLED"}, "conflict", "broker_deal_status_conflict"),
        ({"status": None}, "conflict", "broker_deal_status_conflict"),
        ({"order_id": "ord-1002"}, "conflict", "broker_economic_payload_conflict"),
        ({"fee": "1.01"}, "handled", None),
        ({"_port": 11112}, "handled", None),
    ],
)
def test_one_byte_change_produces_new_canonical_hash_and_preserves_fail_closed(
    tmp_path: Path,
    mutation: dict[str, Any],
    expected_status: str,
    expected_reason: str | None,
) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, tmp_path / "inbox.sqlite3")
    mapping = {"1001": "lx"}

    base = _bind_backfill_payload_to_source(
        _raw_deal(fee="1.00"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:50:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(base, account_mapping=mapping)
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=base,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    base_hash = canonical_trade_evidence_payload_hash(base)

    mut_copy = dict(mutation)
    port = int(mut_copy.pop("_port", 11111))
    deal_kwargs = {"fee": "1.00", **mut_copy}
    mutated_raw = _raw_deal(**deal_kwargs)
    if "status" in mut_copy and mut_copy["status"] is None:
        mutated_raw.pop("status", None)
    mutated = _bind_backfill_payload_to_source(
        mutated_raw,
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=port,
        observed_at_utc="2026-12-30T07:55:00+00:00",
    )

    assert canonical_trade_evidence_payload_hash(mutated) != base_hash
    counter_before = _sqlite_change_counter(inbox_path)
    enqueue_trade_payload(
        inbox_path,
        payload=mutated,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert _sqlite_change_counter(inbox_path) > counter_before
    with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence WHERE inbox_id = ?", (inbox_id,)).fetchone()[0] == 2

    stored = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
    assert stored is not None
    assert stored["status"] == expected_status
    if expected_reason is not None:
        assert stored["result_reason"] == expected_reason
        constraints = read_account_trade_source_constraints(
            inbox_path, account="lx", trade_events=[],
        )
        assert constraints["status"] == "conflict"
        assert expected_reason in constraints["reason_codes"]


# ---------------------------------------------------------------------------
# 3. Push audit contract regression
# ---------------------------------------------------------------------------


def test_push_audit_contract_preserves_received_at_utc_and_received_at_ms(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, tmp_path / "inbox.sqlite3")
    source = {
        "id": "lx",
        "account": "lx",
        "host": "127.0.0.1",
        "port": 11111,
        "account_mapping": {"1001": "lx"},
        "futu_account_ids": ["1001"],
    }
    first_ts = "2026-12-30T07:50:12+00:00"
    push_1 = _bind_push_payload_to_source(_raw_deal(), source=source, received_at_utc=first_ts)
    deal_key = broker_deal_key_from_payload(push_1, account_mapping=source["account_mapping"])

    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=push_1,
        source="push",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["push"],
    )
    ev_before = read_trade_source_evidence(
        inbox_path, evidence_ref=trade_payload_evidence_ref(inbox_id), read_only=True
    )
    assert len(ev_before) == 1
    assert ev_before[0]["received_at_ms"] > 0
    stored_raw = ev_before[0]["raw_payload"]
    assert stored_raw["_trade_intake_source"]["received_at_utc"] == first_ts
    # Downstream audit consumers accept the stored push payload verbatim.
    trusted_ctx = _trusted_push_source_context(source="push", payload=stored_raw)
    assert trusted_ctx["received_at_utc"] == first_ts
    audit_ctx = _audit_push_context(stored_raw, {"source": "push"})
    assert audit_ctx is not None and audit_ctx["received_at_utc"] == first_ts

    # Identical push replay with a newer timestamp zero-write short-circuits and keeps original timestamps.
    counter_before = _sqlite_change_counter(inbox_path)
    push_2 = _bind_push_payload_to_source(
        _raw_deal(), source=source, received_at_utc="2026-12-30T07:51:00+00:00"
    )
    assert enqueue_trade_payload(
        inbox_path,
        payload=push_2,
        source="push",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["push"],
    ) == inbox_id
    assert _sqlite_change_counter(inbox_path) == counter_before
    ev_after = read_trade_source_evidence(
        inbox_path, evidence_ref=trade_payload_evidence_ref(inbox_id), read_only=True
    )
    assert ev_after == ev_before


# ---------------------------------------------------------------------------
# 4. End-to-end across 5-min repeat backfill + real drift fail-closed & logs
# ---------------------------------------------------------------------------


def _seed_end_to_end_futu_env(tmp_path: Path):
    from tests.test_futu_cash_capacity_and_assignment_reserve import (
        _converter,
        _seed_sqlite_ledger_with_assignment,
        cash_portfolio,
    )

    db_path, data_cfg, repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_e2e_1", strike=100.0, contracts=1,
    )
    inbox_path = resolve_execution_inbox_path(
        repo, db_path.with_name(db_path.name + ".trade_intake_inbox.sqlite3")
    )
    mapping = {"1001": "lx"}
    seed_bf = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-e2e-1", futu_account_id="1001"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:45:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(seed_bf, account_mapping=mapping)
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=seed_bf,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}
        },
    }
    base_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 30_000.0},
            "cash_gross_by_currency": {"USD": 30_000.0},
        },
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)
    attached = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx),
        account="lx",
        cfg=cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        data_config=data_cfg,
        persist=True,
    )
    fp = attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"]
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": fp,
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
        "as_of_utc": "2026-12-30T07:50:00+00:00",
    }
    attached["option_ctx"] = option_ctx
    return {
        "db_path": db_path,
        "data_cfg": data_cfg,
        "repo": repo,
        "inbox_path": inbox_path,
        "deal_key": deal_key,
        "inbox_id": inbox_id,
        "mapping": mapping,
        "cfg": cfg,
        "attached": attached,
        "option_ctx": option_ctx,
        "converter": _converter(),
    }


def test_cross_5min_repeat_backfill_stays_o1_fast_path_across_all_four_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.application.cash_headroom_query as headroom_mod
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import (
        sell_put_cash_context_unavailable_reason,
        sell_put_opening_capacity,
    )

    env = _seed_end_to_end_futu_env(tmp_path)

    # Simulate a 5-minute backfill tick landing AFTER snapshot freeze with new received_at_utc.
    mid_flight_payload = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-e2e-1", futu_account_id="1001"),
        futu_account_ids=["1001"],
        account_mapping=env["mapping"],
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:54:25+00:00",
    )
    enqueue_trade_payload(
        env["inbox_path"],
        payload=mid_flight_payload,
        source="backfill",
        broker_deal_key=env["deal_key"],
        repo=env["repo"],
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )

    from src.application.ledger import reserve_verification

    full_replay_calls = 0
    orig_full = bridge.read_coherent_ledger_assignment_snapshot
    orig_rv_full = reserve_verification.read_coherent_ledger_assignment_snapshot

    def _counting_full(*args: Any, **kwargs: Any):
        nonlocal full_replay_calls
        full_replay_calls += 1
        return orig_full(*args, **kwargs)

    monkeypatch.setattr(bridge, "read_coherent_ledger_assignment_snapshot", _counting_full)
    monkeypatch.setattr(
        reserve_verification, "read_coherent_ledger_assignment_snapshot", _counting_full
    )

    # 1) daily_decision_brief_service
    funds, reliable = _build_funds(
        portfolio_context=env["attached"],
        option_positions_context=env["option_ctx"],
        data_gaps=[],
        runtime_root=tmp_path,
        account="lx",
    )
    assert reliable is True
    assert funds["reason"] == "ok"
    assert funds["option_opening_available_by_currency"] == {"USD": 20_000.0}

    # 2) sell_put_cash
    assert (
        sell_put_cash_context_unavailable_reason(
            env["option_ctx"], env["attached"], runtime_root=tmp_path
        )
        == ""
    )
    cap = sell_put_opening_capacity(
        symbol="US.AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=env["attached"],
        exchange_rate_converter=env["converter"],
        runtime_root=tmp_path,
    )
    assert cap["put_cash_capacity_available"] is True
    assert float(cap["put_cash_free"]) == 20_000.0

    # 3) wheel_capacity (now unified O(1) via verify_current_futu_reserves_readonly!)
    fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=env["attached"],
        option_context=env["option_ctx"],
        wheel_read_model={"wheel_branches": []},
        fx_snapshot={"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
        runtime_root=tmp_path,
    )
    assert fact["status"] == "available"
    assert fact["reason"] is None

    # All 3 frozen-context consumers MUST stay on O(1) fast path (0 full replays)!
    assert full_replay_calls == 0
    monkeypatch.setattr(bridge, "read_coherent_ledger_assignment_snapshot", orig_full)
    monkeypatch.setattr(
        reserve_verification, "read_coherent_ledger_assignment_snapshot", orig_rv_full
    )

    # 4) cash_headroom_query with mid-flight repeat backfill right before tail recheck!
    base_for_query = deepcopy(env["attached"])
    base_for_query.pop("assignment_cash_reserve", None)
    base_for_query.pop("option_ctx", None)
    monkeypatch.setattr(
        headroom_mod, "load_account_portfolio_context", lambda **_: deepcopy(base_for_query)
    )
    orig_read = headroom_mod._read_assignment_reserve_snapshot_readonly

    def _read_then_repeat_backfill(**kwargs: Any):
        res = orig_read(**kwargs)
        enqueue_trade_payload(
            env["inbox_path"],
            payload=_bind_backfill_payload_to_source(
                _raw_deal(deal_id="deal-e2e-1", futu_account_id="1001"),
                futu_account_ids=["1001"],
                account_mapping=env["mapping"],
                host="127.0.0.1",
                port=11111,
                observed_at_utc="2026-12-30T07:59:25+00:00",
            ),
            source="backfill",
            broker_deal_key=env["deal_key"],
            repo=env["repo"],
            adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
        )
        return res

    monkeypatch.setattr(
        headroom_mod, "_read_assignment_reserve_snapshot_readonly", _read_then_repeat_backfill
    )
    out = headroom_mod.query_sell_put_cash(
        account="lx",
        data_config=env["data_cfg"],
        output_format="json",
        base_dir=tmp_path,
        runtime_config=env["cfg"],
        write_cache=False,
        no_exchange_rates=True,
    )
    assert out["cash_occupancy_scope_status"] == "available"
    assert out["assessment"]["status"] == "cash_headroom_only"
    assert "cash_position_snapshot_mismatch" not in (out["assessment"].get("reason_codes") or [])
    assert float(out["cash_free_usd"]) == 20_000.0


@pytest.mark.parametrize(
    ("drift_kind", "expected_log_source"),
    [
        ("inbox_conflict", "inbox"),
        ("assignment_reserve", "assignment_reserve"),
        ("withdrawal_reserve", "withdrawal_reserve"),
    ],
)
def test_real_drift_still_fails_closed_and_emits_internal_subcause_diagnostics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    drift_kind: str,
    expected_log_source: str,
) -> None:
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import sell_put_cash_context_unavailable_reason

    env = _seed_end_to_end_futu_env(tmp_path)
    if drift_kind == "withdrawal_reserve":
        wd_path = tmp_path / "output_shared" / "state" / "withdrawal_reserves.sqlite3"
        initial_wd_state = {"binding": "futu:REAL:1001", "records": {}, "claimed": {}}
        with withdrawal_transaction(wd_path, persist=True) as wconn:
            save_withdrawal_state(wconn, "lx", initial_wd_state)
        env["attached"]["withdrawal_reserve"] = withdrawal_reserve_summary(initial_wd_state)
        # Mutate withdrawal reserve AFTER snapshot freeze!
        mutated_wd_state = {
            "binding": "futu:REAL:1001",
            "records": {
                "wd-1": {
                    "record_id": "wd-1",
                    "status": "pending",
                    "currency": "USD",
                    "amount": "500.00",
                    "source": {"id": "wd-1", "currency": "USD", "amount": "-500.00"},
                }
            },
            "claimed": {},
        }
        with withdrawal_transaction(wd_path, persist=True) as wconn:
            save_withdrawal_state(wconn, "lx", mutated_wd_state)
    elif drift_kind == "assignment_reserve":
        prev = create_action_preview(
            account="lx",
            binding="futu:REAL:1001",
            action="confirm",
            event_ids=["e_e2e_1"],
            channel="feishu",
            sender_id="ou_admin",
            conversation_id="c1",
            runtime_root=tmp_path,
            now_ms=1_798_600_000_000,
        )
        execute_action_preview(
            preview_id=prev["preview_id"],
            actor="ou_admin",
            channel="feishu",
            sender_id="ou_admin",
            conversation_id="c1",
            operation_id="op-asgn-confirm",
            runtime_root=tmp_path,
            now_ms=1_798_600_001_000,
        )
    else:
        # Genuine 1-cent economic conflict arriving via backfill
        drifted_payload = _bind_backfill_payload_to_source(
            _raw_deal(deal_id="deal-e2e-1", futu_account_id="1001", price="2.51"),
            futu_account_ids=["1001"],
            account_mapping=env["mapping"],
            host="127.0.0.1",
            port=11111,
            observed_at_utc="2026-12-30T07:55:00+00:00",
        )
        enqueue_trade_payload(
            env["inbox_path"],
            payload=drifted_payload,
            source="backfill",
            broker_deal_key=env["deal_key"],
            repo=env["repo"],
            adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
        )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        funds, _ = _build_funds(
            portfolio_context=env["attached"],
            option_positions_context=env["option_ctx"],
            data_gaps=[],
            runtime_root=tmp_path,
            account="lx",
        )
        sp_reason = sell_put_cash_context_unavailable_reason(
            env["option_ctx"], env["attached"], runtime_root=tmp_path
        )
        wc_fact = build_shared_cash_capacity_fact(
            account="lx",
            portfolio_context=env["attached"],
            option_context=env["option_ctx"],
            wheel_read_model={"wheel_branches": []},
            fx_snapshot={"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
            runtime_root=tmp_path,
        )

    assert funds["reason"] == "cash_position_snapshot_mismatch"
    assert sp_reason == "cash_position_snapshot_mismatch"
    assert wc_fact["status"] == "unavailable"
    assert wc_fact["reason"] == "cash_position_snapshot_mismatch"

    messages = [rec.getMessage() for rec in caplog.records if "cash_position_snapshot_mismatch" in rec.getMessage()]
    assert len(messages) >= 3
    for consumer in ("daily_decision_brief_service", "sell_put_cash", "wheel_capacity"):
        assert any(
            f"consumer={consumer}" in msg and f"drift_source={expected_log_source}" in msg
            for msg in messages
        ), messages
    # Ensure no filesystem paths leak into internal diagnostic logs.
    for msg in messages:
        assert str(tmp_path) not in msg


# ---------------------------------------------------------------------------
# 5. source_constraints 2-stage SQL equivalence & 5,000+ row / chunk boundary test
# ---------------------------------------------------------------------------


def _oracle_left_join_source_constraints(
    path: Path,
    *,
    account: str,
    trade_events: list[dict[str, Any]],
) -> dict[str, Any]:
    account_value = str(account).strip().lower()
    related_keys: set[str] = set()
    required_inbox_ids: set[str] = set()
    for event in trade_events:
        if str(event.get("account") or "").strip().lower() != account_value:
            continue
        raw = event.get("raw_payload") or {}
        if isinstance(raw, dict):
            for ref in raw.get("evidence_refs") or []:
                if isinstance(ref, str) and ref.startswith(TRADE_EVIDENCE_SET_REF_PREFIX):
                    required_inbox_ids.add(ref.removeprefix(TRADE_EVIDENCE_SET_REF_PREFIX))
            related_keys.update(structured_deal_keys_from_ledger_event(dict(event)))
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT i.inbox_id, i.broker_deal_key, i.payload_json,
                      i.status, i.result_reason, i.payload_version,
                      e.source, e.payload_hash, e.evidence_id, e.evidence_json
               FROM trade_inbox i
               LEFT JOIN trade_inbox_evidence e ON e.inbox_id = i.inbox_id
               ORDER BY i.inbox_id, e.source, e.payload_hash"""
        ).fetchall()
    evidence = []
    reasons: set[str] = set()
    inbox_ids: set[str] = set()
    source_rows: dict[str, dict[str, str]] = {}
    row_conflicts: dict[str, str] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        label = str(
            payload.get("internal_account")
            or (payload.get("_trade_intake_source") or {}).get("account")
            or payload.get("account")
            or ""
        ).strip().lower()
        key = str(row["broker_deal_key"] or "")
        if label != account_value and key not in related_keys:
            continue
        if label and label != account_value:
            reasons.add("trade_source_account_conflict")
        iid = str(row["inbox_id"])
        inbox_ids.add(iid)
        source_rows[iid] = {"inbox_id": iid, "broker_deal_key": key}
        evidence.append({
            "inbox_id": iid,
            "broker_deal_key": key,
            "inbox_status": str(row["status"]),
            "result_reason": str(row["result_reason"] or ""),
            "payload_version": int(row["payload_version"]),
            "source": str(row["source"] or ""),
            "payload_hash": str(row["payload_hash"] or ""),
            "evidence_id": str(row["evidence_id"] or ""),
            "evidence_json": str(row["evidence_json"] or ""),
        })
        if not row["payload_hash"] or not row["evidence_id"]:
            reasons.add("trade_source_evidence_missing")
        if row["status"] == "conflict":
            row_conflicts[iid] = str(row["result_reason"] or "trade_source_conflict")
    evidence_fingerprint = canonical_sha256(evidence)
    reasons.update(row_conflicts.values())
    if required_inbox_ids - inbox_ids:
        reasons.add("trade_source_inbox_incomplete")
    return {
        "status": "trusted" if not reasons else "conflict",
        "reason_codes": sorted(reasons),
        "evidence_fingerprint": evidence_fingerprint,
        "inbox_ids": sorted(inbox_ids),
        "source_rows": sorted(source_rows.values(), key=lambda item: item["inbox_id"]),
    }


def test_source_constraints_two_stage_sql_matches_oracle_at_scale_and_parses_once_per_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.application.trades.source_constraints as sc_mod

    inbox_path = tmp_path / "bloated_inbox.sqlite3"
    # Seed 450 lx deals (> 400 chunk boundary!) × 10 bloated evidence rows = 4,500 rows
    # + 100 sy deals × 10 evidence rows = 1,000 rows -> 5,500+ total evidence rows
    # + 1 conflict row + 1 missing-evidence row (LEFT JOIN NULL case).
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.execute(
            """CREATE TABLE trade_inbox (
                inbox_id TEXT PRIMARY KEY, source TEXT NOT NULL, deal_id TEXT,
                broker_deal_key TEXT, identity_status TEXT NOT NULL DEFAULT 'bound',
                payload_json TEXT NOT NULL, economic_payload_hash TEXT, status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0, received_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL, last_error TEXT, result_status TEXT,
                result_reason TEXT, payload_version INTEGER NOT NULL DEFAULT 1
            )"""
        )
        conn.execute(
            """CREATE TABLE trade_inbox_evidence (
                inbox_id TEXT NOT NULL, source TEXT NOT NULL, payload_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL, received_at_ms INTEGER NOT NULL,
                evidence_id TEXT, evidence_json TEXT,
                PRIMARY KEY (inbox_id, source, payload_hash)
            )"""
        )
        inbox_batch = []
        ev_batch = []
        for idx in range(450):
            iid = f"lx-{idx:04d}"
            key = f"futu:lx:1001:d-{idx}"
            payload = {"deal_id": f"d-{idx}", "internal_account": "lx"}
            pjson = json.dumps(payload, sort_keys=True)
            status = "conflict" if idx == 10 else "handled"
            reason = "broker_economic_payload_conflict" if idx == 10 else None
            inbox_batch.append(
                (iid, "backfill", f"d-{idx}", key, "bound", pjson, f"eh-{idx}", status, 0, idx + 1, idx + 1, None, None, reason, 1)
            )
            if idx == 20:
                # Leave zero evidence rows to verify LEFT JOIN NULL parity.
                continue
            for dup in range(10):
                ph = f"{idx:032x}{dup:032x}"
                eid = f"source-evidence:v1:{ph}"
                ev_batch.append(
                    (iid, "backfill", ph, pjson, 1_000 + dup, eid, json.dumps({"evidence_id": eid}))
                )
        for idx in range(100):
            iid = f"sy-{idx:04d}"
            key = f"futu:sy:2002:s-{idx}"
            payload = {"deal_id": f"s-{idx}", "internal_account": "sy"}
            pjson = json.dumps(payload, sort_keys=True)
            inbox_batch.append(
                (iid, "backfill", f"s-{idx}", key, "bound", pjson, f"seh-{idx}", "handled", 0, idx + 1, idx + 1, None, None, None, 1)
            )
            for dup in range(10):
                ph = f"{idx + 1000:032x}{dup:032x}"
                eid = f"source-evidence:v1:{ph}"
                ev_batch.append(
                    (iid, "backfill", ph, pjson, 2_000 + dup, eid, json.dumps({"evidence_id": eid}))
                )
        conn.executemany(
            "INSERT INTO trade_inbox VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            inbox_batch,
        )
        conn.executemany(
            "INSERT INTO trade_inbox_evidence VALUES (?,?,?,?,?,?,?)",
            ev_batch,
        )
        total_ev = conn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        assert total_ev == 4490 + 1000  # 5,490 bloated rows

    oracle_lx = _oracle_left_join_source_constraints(inbox_path, account="lx", trade_events=[])
    oracle_sy = _oracle_left_join_source_constraints(inbox_path, account="sy", trade_events=[])

    loads_calls = 0
    real_loads = json.loads

    def _counting_loads(s: Any, *args: Any, **kwargs: Any):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(sc_mod.json, "loads", _counting_loads)
    actual_lx = sc_mod.read_account_trade_source_constraints(inbox_path, account="lx", trade_events=[])
    # Must parse trade_inbox.payload_json ONCE per inbox row (550), NOT 5,490 times!
    assert loads_calls == 550
    assert actual_lx == oracle_lx
    assert actual_lx["status"] == "conflict"
    assert "broker_economic_payload_conflict" in actual_lx["reason_codes"]
    assert "trade_source_evidence_missing" in actual_lx["reason_codes"]
    assert len(actual_lx["inbox_ids"]) == 450

    loads_calls = 0
    actual_sy = sc_mod.read_account_trade_source_constraints(inbox_path, account="sy", trade_events=[])
    assert loads_calls == 550
    assert actual_sy == oracle_sy
    assert actual_sy["status"] == "trusted"
    assert len(actual_sy["inbox_ids"]) == 100


# ---------------------------------------------------------------------------
# 6. Guarded legacy compaction CLI & engine full-path tests
# ---------------------------------------------------------------------------


def _seed_bloated_compaction_fixture(
    tmp_path: Path, *, duplicates_per_deal: int = 80
) -> dict[str, Any]:
    ledger_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(
        repo, ledger_path.with_name(ledger_path.name + ".trade_intake_inbox.sqlite3")
    )
    mapping = {"1001": "lx"}

    # Deal 1: push + file + lookup + manual_evidence_repair + N duplicate legacy backfill rows
    deal1_base = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T00:00:00+00:00",
    )
    deal1_key = broker_deal_key_from_payload(deal1_base, account_mapping=mapping)
    push_source = {
        "id": "lx",
        "account": "lx",
        "host": "127.0.0.1",
        "port": 11111,
        "account_mapping": mapping,
        "futu_account_ids": ["1001"],
    }
    push_payload = _bind_push_payload_to_source(
        _raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
        source=push_source,
        received_at_utc="2026-12-30T00:00:00+00:00",
    )
    iid1 = enqueue_trade_payload(
        inbox_path,
        payload=push_payload,
        source="push",
        broker_deal_key=deal1_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["push"],
    )
    enqueue_trade_payload(
        inbox_path,
        payload=_raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
        source="file",
        broker_deal_key=deal1_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["file"],
    )
    enqueue_trade_payload(
        inbox_path,
        payload=_raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
        source="lookup",
        broker_deal_key=deal1_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["lookup"],
    )
    enqueue_trade_payload(
        inbox_path,
        payload=_raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
        source="manual_evidence_repair",
        broker_deal_key=deal1_key,
        repo=repo,
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=iid1,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    # Seed N redundant legacy backfill rows for Deal 1 (first row at received_at_ms=10_000)
    legacy_hashes_d1 = _seed_legacy_raw_backfill_rows(
        inbox_path,
        inbox_id=iid1,
        deal_key=deal1_key,
        base_payload=deal1_base,
        timestamps=[
            (
                10_000 + i * 300_000,
                f"2026-12-30T00:{i // 60:02d}:{i % 60:02d}+00:00",
                f"2026-12-29T18:{i // 60:02d}:{i % 60:02d}+00:00",
                f"2026-12-30T00:{i // 60:02d}:{i % 60:02d}+00:00",
            )
            for i in range(duplicates_per_deal)
        ],
    )

    # Deal 2: heterogeneous backfill rows (2 distinct canonical hashes: price 3.00 × 3 + price 3.01 × 2)
    deal2_a = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="d-compact-2", price="3.00", padding="y" * 2048),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T01:00:00+00:00",
    )
    deal2_b = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="d-compact-2", price="3.01", padding="y" * 2048),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T01:05:00+00:00",
    )
    deal2_key = broker_deal_key_from_payload(deal2_a, account_mapping=mapping)
    iid2 = enqueue_trade_payload(
        inbox_path,
        payload=deal2_a,
        source="backfill",
        broker_deal_key=deal2_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        conn.execute("DELETE FROM trade_inbox_evidence WHERE inbox_id = ?", (iid2,))
    hashes_d2_a = _seed_legacy_raw_backfill_rows(
        inbox_path,
        inbox_id=iid2,
        deal_key=deal2_key,
        base_payload=deal2_a,
        timestamps=[
            (20_000 + i * 300_000, f"2026-12-30T01:0{i}:00+00:00", "2026-12-29T19:00:00+00:00", f"2026-12-30T01:0{i}:00+00:00")
            for i in range(3)
        ],
    )
    hashes_d2_b = _seed_legacy_raw_backfill_rows(
        inbox_path,
        inbox_id=iid2,
        deal_key=deal2_key,
        base_payload=deal2_b,
        timestamps=[
            (30_000 + i * 300_000, f"2026-12-30T02:0{i}:00+00:00", "2026-12-29T20:00:00+00:00", f"2026-12-30T02:0{i}:00+00:00")
            for i in range(2)
        ],
    )
    return {
        "ledger_path": ledger_path,
        "inbox_path": inbox_path,
        "repo": repo,
        "iid1": iid1,
        "iid2": iid2,
        "deal1_key": deal1_key,
        "deal1_base": deal1_base,
        "legacy_hashes_d1": legacy_hashes_d1,
        "hashes_d2_a": hashes_d2_a,
        "hashes_d2_b": hashes_d2_b,
        "duplicates_per_deal": duplicates_per_deal,
    }


def _invoke_cli_compact(argv: list[str]) -> tuple[int, dict[str, Any]]:
    from src.interfaces.cli.main import main as cli_main

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["run", "trade-inbox-compact", *argv])
    return rc, json.loads(buf.getvalue())


def test_compaction_cli_dry_run_guardrails_and_full_apply_flow(tmp_path: Path) -> None:
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=80)
    inbox_path: Path = fx["inbox_path"]
    raw_before = inbox_path.read_bytes()
    counter_before = _sqlite_change_counter(inbox_path)

    # 1) Default (dry-run) & explicit --dry-run: zero writes, accurate stats
    for extra in ([], ["--dry-run"]):
        rc, out = _invoke_cli_compact(["--runtime-root", str(tmp_path), *extra])
        assert rc == 0
        assert out["ok"] is True
        assert out["dry_run"] is True
        assert out["write_applied"] is False
        assert out["total_evidence_rows_before"] == 4 + 80 + 5
        assert out["source_distribution_before"] == {
            "backfill": 85,
            "file": 1,
            "lookup": 1,
            "manual_evidence_repair": 1,
            "push": 1,
        }
        assert out["backfill_group_count"] == 3  # d1 + d2_a + d2_b
        assert out["backfill_kept_rows"] == 3
        assert out["backfill_redundant_rows"] == 79 + 2 + 1
        assert out["non_backfill_preserved_rows"] == 4
        assert out["heterogeneous_backfill_inbox_count"] == 1
        assert out["reference_conflict_count"] == 0
        assert out["can_apply"] is True
        assert inbox_path.read_bytes() == raw_before
        assert _sqlite_change_counter(inbox_path) == counter_before

    # 2) --apply without --confirm rejected fail-closed (zero writes)
    rc_no_confirm, out_no_confirm = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--apply"])
    assert rc_no_confirm == 2
    assert out_no_confirm["ok"] is False
    assert out_no_confirm["write_applied"] is False
    assert inbox_path.read_bytes() == raw_before

    # 3) --confirm without --apply and --dry-run --apply rejected fail-closed
    rc_only_confirm, _ = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--confirm"])
    assert rc_only_confirm == 2
    rc_both, _ = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run", "--apply", "--confirm"])
    assert rc_both == 2
    assert inbox_path.read_bytes() == raw_before

    # 4) Backup failure aborts with ZERO live DB modification
    existing_backup = tmp_path / "already_exists.sqlite3"
    existing_backup.write_text("do-not-overwrite", encoding="utf-8")
    rc_bad_bak, out_bad_bak = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm", "--backup-path", str(existing_backup)]
    )
    assert rc_bad_bak == 2
    assert out_bad_bak["ok"] is False
    assert inbox_path.read_bytes() == raw_before
    assert existing_backup.read_text(encoding="utf-8") == "do-not-overwrite"

    # 5) Clean --apply --confirm: lock + 0600 backup + exact delete + VACUUM shrink + quick_check
    backup_target = tmp_path / "inbox_backup.sqlite3"
    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm", "--backup-path", str(backup_target)]
    )
    assert rc_apply == 0
    assert out_apply["ok"] is True
    assert out_apply["dry_run"] is False
    assert out_apply["write_applied"] is True
    assert out_apply["deleted_rows"] == 82
    assert out_apply["total_evidence_rows_after"] == 7
    assert out_apply["source_distribution_after"] == {
        "backfill": 3,
        "file": 1,
        "lookup": 1,
        "manual_evidence_repair": 1,
        "push": 1,
    }
    assert out_apply["post_compact_quick_check"] == "ok"
    assert out_apply["storage_after"]["total_bytes"] < out_apply["storage_before"]["total_bytes"]
    assert out_apply["bytes_reclaimed"] > 0

    # Verify verified 0600 backup file integrity
    assert backup_target.is_file()
    assert stat.S_IMODE(backup_target.stat().st_mode) == 0o600
    assert out_apply["backup"]["quick_check"] == "ok"
    with closing(sqlite3.connect(backup_target)) as bconn:
        assert bconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0] == 89

    # Verify earliest first row kept for every group (d1, d2_a, d2_b) and all non-backfill kept!
    with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
        kept_backfill = ro.execute(
            "SELECT inbox_id, payload_hash, received_at_ms FROM trade_inbox_evidence "
            "WHERE source = 'backfill' ORDER BY inbox_id, received_at_ms"
        ).fetchall()
    kept_map = {(r[0], r[1]): r[2] for r in kept_backfill}
    assert kept_map == {
        (fx["iid1"], fx["legacy_hashes_d1"][0]): 10_000,
        (fx["iid2"], fx["hashes_d2_a"][0]): 20_000,
        (fx["iid2"], fx["hashes_d2_b"][0]): 30_000,
    }

    # Verify post-compaction trusted reads + repeat backfill zero-write short-circuit!
    constraints = read_account_trade_source_constraints(inbox_path, account="lx", trade_events=[])
    assert constraints["status"] == "trusted"
    coherent = read_coherent_ledger_assignment_snapshot(
        fx["ledger_path"], account="lx", use_writer_lock=False
    )
    assert coherent["trusted"] is True
    counter_after_compact = _sqlite_change_counter(inbox_path)
    enqueue_trade_payload(
        inbox_path,
        payload=_bind_backfill_payload_to_source(
            _raw_deal(deal_id="d-compact-1", price="2.50", padding="x" * 2048),
            futu_account_ids=["1001"],
            account_mapping={"1001": "lx"},
            host="127.0.0.1",
            port=11111,
            observed_at_utc="2026-12-30T09:00:00+00:00",
        ),
        source="backfill",
        broker_deal_key=fx["deal1_key"],
        repo=fx["repo"],
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert _sqlite_change_counter(inbox_path) == counter_after_compact

    # 6) Re-running --apply --confirm after compaction is a zero-write idempotent no-op
    rc_noop, out_noop = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--apply", "--confirm"])
    assert rc_noop == 0
    assert out_noop["ok"] is True
    assert out_noop["write_applied"] is False
    assert out_noop["reason"] == "no_redundant_backfill_evidence"
    assert _sqlite_change_counter(inbox_path) == counter_after_compact


@pytest.mark.parametrize("conflict_mode", ["manual_repair_direct", "manual_repair_sibling_account", "direct_evidence_id"])
def test_compaction_fail_closed_on_manual_repair_or_evidence_reference_conflict(
    tmp_path: Path, conflict_mode: str
) -> None:
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        redundant_ev_id = ro.execute(
            "SELECT evidence_id FROM trade_inbox_evidence WHERE inbox_id = ? AND source = 'backfill' "
            "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
            (fx["iid1"],),
        ).fetchone()[0]

    from domain.domain.ledger.events import ContractKey, TradeEvent

    if conflict_mode == "manual_repair_direct":
        event_id = "repair-1"
        account = "lx"
        raw_payload: dict[str, Any] = {
            "mode": "manual_repair",
            "repair_target_event_id": "orig-1",
            "resolved_trade_source_evidence": {
                "evidence_fingerprint": "a" * 64,
                "inbox_ids": [fx["iid1"]],
            },
        }
    elif conflict_mode == "manual_repair_sibling_account":
        # Different inbox_id on the SAME account lx: deleting redundant rows on iid1/iid2
        # would still mutate lx's evidence_fingerprint and invalidate this manual_repair!
        event_id = "repair-sibling"
        account = "lx"
        raw_payload = {
            "mode": "manual_repair",
            "repair_target_event_id": "orig-sibling",
            "resolved_trade_source_evidence": {
                "evidence_fingerprint": "b" * 64,
                "inbox_ids": ["unrelated-lx-inbox-id"],
            },
        }
    else:
        event_id = "audit-ref-1"
        account = "other"
        raw_payload = {
            "evidence_refs": [redundant_ev_id],
        }
    ck = ContractKey.from_values(
        broker="futu",
        account=account,
        underlying_symbol="US.AAPL",
        option_type="put",
        strike=100.0,
        expiration_ymd="2026-12-18",
    )
    fx["repo"].upsert_trade_event(
        TradeEvent(
            event_id=event_id,
            event_type="open",
            event_time_ms=1000,
            contract_key=ck,
            contracts=1,
            price=2.5,
            currency="USD",
            source="test",
            multiplier=100,
            lot_id=f"lot-{event_id}",
            raw_payload=raw_payload,
        )
    )

    raw_before = inbox_path.read_bytes()
    dry = compact_trade_inbox_evidence(ledger_sqlite_path=ledger_path, apply=False)
    assert dry["ok"] is True
    assert dry["can_apply"] is False
    assert dry["reference_conflict_count"] > 0
    assert dry["blocked_reason"] == "reference_conflicts_detected"
    assert inbox_path.read_bytes() == raw_before

    # --apply --confirm MUST fail closed with ZERO deletions and ZERO backup created!
    backup_target = tmp_path / "should_not_exist.sqlite3"
    rc, out = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm", "--backup-path", str(backup_target)]
    )
    assert rc == 2
    assert out["ok"] is False
    assert out["write_applied"] is False
    assert out["blocked_reason"] == "reference_conflicts_detected"
    assert out["reference_conflict_count"] > 0
    assert not backup_target.exists()
    assert inbox_path.read_bytes() == raw_before


def test_ledger_drift_fails_closed_and_logs_subcause_across_consumers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import src.application.cash_headroom_query as headroom_mod
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import sell_put_cash_context_unavailable_reason
    from domain.domain.ledger.events import ContractKey, TradeEvent
    from src.application.ledger.api import refresh_position_lot_projection

    env = _seed_end_to_end_futu_env(tmp_path)

    # Record a genuine new trade in the ledger AFTER snapshot freeze!
    ck = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="US.MSFT",
        option_type="put",
        strike=200.0,
        expiration_ymd="2027-06-18",
    )
    env["repo"].upsert_trade_event(
        TradeEvent(
            event_id="e_new_fill_after_freeze",
            event_type="open",
            event_time_ms=1_798_617_000_000,
            contract_key=ck,
            contracts=1,
            price=3.0,
            currency="USD",
            source="test",
            multiplier=100,
            lot_id="lot_new_fill_after_freeze",
            raw_payload={"fields": {"side": "short", "multiplier": 100}},
        )
    )
    refresh_position_lot_projection(env["repo"])

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        funds, _ = _build_funds(
            portfolio_context=env["attached"],
            option_positions_context=env["option_ctx"],
            data_gaps=[],
            runtime_root=tmp_path,
            account="lx",
        )
        sp_reason = sell_put_cash_context_unavailable_reason(
            env["option_ctx"], env["attached"], runtime_root=tmp_path
        )
        wc_fact = build_shared_cash_capacity_fact(
            account="lx",
            portfolio_context=env["attached"],
            option_context=env["option_ctx"],
            wheel_read_model={"wheel_branches": []},
            fx_snapshot={"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
            runtime_root=tmp_path,
        )

        # Also exercise cash_headroom_query mid-flight real ledger drift!
        base_for_query = deepcopy(env["attached"])
        base_for_query.pop("assignment_cash_reserve", None)
        base_for_query.pop("option_ctx", None)
        monkeypatch.setattr(
            headroom_mod, "load_account_portfolio_context", lambda **_: deepcopy(base_for_query)
        )
        orig_read = headroom_mod._read_assignment_reserve_snapshot_readonly

        def _read_then_add_trade(**kwargs: Any):
            res = orig_read(**kwargs)
            env["repo"].upsert_trade_event(
                TradeEvent(
                    event_id="e_midflight_headroom_fill",
                    event_type="open",
                    event_time_ms=1_798_617_100_000,
                    contract_key=ck,
                    contracts=1,
                    price=3.1,
                    currency="USD",
                    source="test",
                    multiplier=100,
                    lot_id="lot_midflight_headroom_fill",
                    raw_payload={"fields": {"side": "short", "multiplier": 100}},
                )
            )
            refresh_position_lot_projection(env["repo"])
            return res

        monkeypatch.setattr(
            headroom_mod, "_read_assignment_reserve_snapshot_readonly", _read_then_add_trade
        )
        headroom_out = headroom_mod.query_sell_put_cash(
            account="lx",
            data_config=env["data_cfg"],
            output_format="json",
            base_dir=tmp_path,
            runtime_config=env["cfg"],
            write_cache=False,
            no_exchange_rates=True,
        )

    assert funds["reason"] == "cash_position_snapshot_mismatch"
    assert sp_reason == "cash_position_snapshot_mismatch"
    assert wc_fact["status"] == "unavailable"
    assert wc_fact["reason"] == "cash_position_snapshot_mismatch"
    assert headroom_out["assessment"]["status"] == "unable"
    assert "cash_position_snapshot_mismatch" in headroom_out["assessment"]["reason_codes"]

    messages = [rec.getMessage() for rec in caplog.records if "cash_position_snapshot_mismatch" in rec.getMessage()]
    for consumer in (
        "daily_decision_brief_service",
        "sell_put_cash",
        "wheel_capacity",
        "cash_headroom_query",
    ):
        assert any(
            f"consumer={consumer}" in msg and "drift_source=ledger" in msg
            for msg in messages
        ), (consumer, messages)


def test_compaction_acquires_ledger_writer_lock_on_apply_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=3)
    lock_events: list[str] = []
    real_lock = comp_mod._acquire_ledger_writer_lock

    from contextlib import contextmanager

    @contextmanager
    def _spy_lock(ledger_path: Path):
        lock_events.append("enter")
        with real_lock(ledger_path) as value:
            yield value
        lock_events.append("exit")

    monkeypatch.setattr(comp_mod, "_acquire_ledger_writer_lock", _spy_lock)

    dry = comp_mod.compact_trade_inbox_evidence(
        ledger_sqlite_path=fx["ledger_path"], apply=False
    )
    assert dry["ok"] is True
    assert lock_events == []

    applied = comp_mod.compact_trade_inbox_evidence(
        ledger_sqlite_path=fx["ledger_path"], apply=True, confirm=True
    )
    assert applied["ok"] is True
    assert applied["write_applied"] is True
    assert lock_events == ["enter", "exit"]
    assert Path(f"{fx['ledger_path'].resolve()}.writer.lock").is_file()


def test_legacy_uncompacted_db_still_catches_one_byte_economic_drift(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, tmp_path / "inbox.sqlite3")
    mapping = {"1001": "lx"}

    base = _bind_backfill_payload_to_source(
        _raw_deal(price="2.50"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:40:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(base, account_mapping=mapping)
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=base,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    # Replace evidence with legacy raw-hashed rows containing query_start_utc/query_end_utc.
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        conn.execute("DELETE FROM trade_inbox_evidence WHERE inbox_id = ?", (inbox_id,))
    _seed_legacy_raw_backfill_rows(
        inbox_path,
        inbox_id=inbox_id,
        deal_key=deal_key,
        base_payload=base,
        timestamps=[
            (1_798_616_100_000, "2026-12-30T07:35:00+00:00", "2026-12-30T01:35:00+00:00", "2026-12-30T07:35:00+00:00"),
            (1_798_616_400_000, "2026-12-30T07:40:00+00:00", "2026-12-30T01:40:00+00:00", "2026-12-30T07:40:00+00:00"),
        ],
    )

    drifted = _bind_backfill_payload_to_source(
        _raw_deal(price="2.51"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:45:00+00:00",
    )
    enqueue_trade_payload(
        inbox_path,
        payload=drifted,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    stored = read_trade_payload(inbox_path, inbox_id=inbox_id, read_only=True)
    assert stored is not None
    assert stored["status"] == "conflict"
    assert stored["result_reason"] == "broker_economic_payload_conflict"
    # Legacy rows preserved + 1 new drifted row (original_json NOT duplicated!)
    with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence WHERE inbox_id = ?", (inbox_id,)).fetchone()[0] == 3


def test_compaction_cli_hidden_from_schema_and_supports_config_flag(tmp_path: Path) -> None:
    from src.interfaces.cli import registry as cli_registry

    with pytest.raises(cli_registry.AgentToolError) as exc:
        cli_registry.resolve_schema(["run", "trade-inbox-compact"])
    assert exc.value.code == "UNKNOWN_COMMAND"

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=4)
    data_cfg = tmp_path / "data_config.json"
    data_cfg.write_text(
        json.dumps({"option_positions": {"sqlite_path": str(fx["ledger_path"])}}),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps({"portfolio": {"data_config": str(data_cfg)}}),
        encoding="utf-8",
    )
    rc, out = _invoke_cli_compact(["--config", str(cfg_path), "--dry-run"])
    assert rc == 0
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["backfill_redundant_rows"] == 3 + 2 + 1


def test_compaction_apply_works_cleanly_in_wal_mode(tmp_path: Path) -> None:
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=40)
    inbox_path: Path = fx["inbox_path"]
    with closing(sqlite3.connect(inbox_path)) as conn:
        conn.execute("PRAGMA journal_mode=wal")
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

    backup_target = tmp_path / "wal_backup.sqlite3"
    rc, out = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm", "--backup-path", str(backup_target)]
    )
    assert rc == 0
    assert out["ok"] is True
    assert out["write_applied"] is True
    assert out["post_compact_quick_check"] == "ok"
    assert out["wal_checkpoint_busy"] is False
    assert out["storage_after"]["total_bytes"] < out["storage_before"]["total_bytes"]
    assert out["backup"]["quick_check"] == "ok"
    assert read_account_trade_source_constraints(inbox_path, account="lx", trade_events=[])["status"] == "trusted"


# ---------------------------------------------------------------------------
# 7. R1 Independent Review (GPT 6.3 Astra) — All 11 Adversarial Regressions
# ---------------------------------------------------------------------------


def _dir_tree_snapshot(directory: Path) -> tuple[int, dict[str, tuple[int, int, str]]]:
    """Capture exact directory mtime + every entry's (size, mtime_ns, sha256)."""
    dir_mtime = directory.stat().st_mtime_ns
    entries: dict[str, tuple[int, int, str]] = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            st = entry.stat()
            entries[entry.name] = (
                int(st.st_size),
                int(st.st_mtime_ns),
                hashlib.sha256(entry.read_bytes()).hexdigest(),
            )
        else:
            entries[entry.name] = (-1, int(entry.lstat().st_mtime_ns), "non-file")
    return dir_mtime, entries


def _make_genuine_cold_wal(db_path: Path) -> None:
    """Put SQLite DB in genuine cold WAL mode (WAL header 2/2, zero -wal/-shm files on disk)."""
    with closing(sqlite3.connect(db_path)) as conn:
        mode = str(conn.execute("PRAGMA journal_mode=wal").fetchone()[0]).lower()
        assert mode == "wal"
        cp = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert cp is not None and int(cp[0]) == 0 and int(cp[1]) == 0 and int(cp[2]) == 0
    # Ensure no empty sidecars linger after clean close (some SQLite builds leave 0-byte files).
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            assert sidecar.stat().st_size == 0 or suffix == "-shm"
            sidecar.unlink()
    hdr = db_path.read_bytes()[:20]
    assert hdr[:16] == b"SQLite format 3\x00" and hdr[18] == 2 and hdr[19] == 2
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()


def _install_sql_trace(
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_db: Path,
) -> list[str]:
    """Intercept sqlite3.connect calls for target_db and record every SQL statement."""
    sql_log: list[str] = []
    real_connect = sqlite3.connect
    target_resolved = target_db.resolve()

    def _traced_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(database, *args, **kwargs)
        db_str = os.fspath(database) if isinstance(database, (str, os.PathLike)) else str(database)
        if db_str.startswith("file:"):
            raw_path = db_str[len("file:"):].split("?", 1)[0]
        else:
            raw_path = db_str
        try:
            matches = Path(raw_path).resolve() == target_resolved
        except OSError:
            matches = False
        if matches:
            conn.set_trace_callback(sql_log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _traced_connect)
    return sql_log


def _assert_zero_write_sql(sql_log: list[str]) -> None:
    forbidden_prefixes = ("BEGIN IMMEDIATE", "BEGIN EXCLUSIVE", "INSERT ", "UPDATE ", "DELETE ", "REPLACE ")
    writes = [
        stmt.strip()
        for stmt in sql_log
        if stmt.strip().upper().startswith(forbidden_prefixes)
    ]
    assert writes == [], f"unexpected write SQL executed on idempotent path: {writes}"


def test_r1_p0_1_cross_db_and_atomic_replace_defeat_fast_path_across_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1: Same-generation different DB AND same-path atomic replacement must fail closed."""
    import src.application.cash_headroom_query as headroom_mod
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.ledger.assignment_snapshot import read_ledger_generation_watermark_readonly
    from src.application.sell_put_cash import (
        sell_put_cash_context_unavailable_reason,
        sell_put_opening_capacity,
    )
    from tests.test_futu_cash_capacity_and_assignment_reserve import (
        _converter,
        _seed_sqlite_ledger_with_assignment,
        cash_portfolio,
    )

    dir_a = tmp_path / "ledger_a"
    dir_b = tmp_path / "ledger_b"
    dir_a.mkdir()
    dir_b.mkdir()
    # Two real SQLite ledgers with IDENTICAL generation watermarks (2/0/1/trusted, no inbox)
    # but different assignment reserves (strike 100 -> 10,000 vs strike 200 -> 20,000).
    db_a, data_cfg_a, _repo_a = _seed_sqlite_ledger_with_assignment(
        dir_a, account="lx", event_id="e_p01_a", strike=100.0, contracts=1,
    )
    db_b, data_cfg_b, _repo_b = _seed_sqlite_ledger_with_assignment(
        dir_b, account="lx", event_id="e_p01_b", strike=200.0, contracts=1,
    )
    wm_a = read_ledger_generation_watermark_readonly(db_a, account="lx")
    wm_b = read_ledger_generation_watermark_readonly(db_b, account="lx")
    assert wm_a["source_generation"] == wm_b["source_generation"]
    assert wm_a["decision_input_generation"] == wm_b["decision_input_generation"]
    assert wm_a["lots_generation"] == wm_b["lots_generation"]
    assert wm_a["projection_head_status"] == wm_b["projection_head_status"] == "trusted"
    assert wm_a["inbox_state_fingerprint"] == wm_b["inbox_state_fingerprint"] == "missing"
    assert wm_a["ledger_db_identity"] != wm_b["ledger_db_identity"]

    cfg_a = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg_a), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}
        },
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 30_000.0}, "cash_gross_by_currency": {"USD": 30_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)
    attached_a = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx),
        account="lx",
        cfg=cfg_a,
        base=dir_a,
        runtime_root=dir_a,
        data_config=data_cfg_a,
        persist=False,
    )
    fp_a = attached_a["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"]
    option_ctx_a = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": fp_a,
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
        "as_of_utc": "2026-12-30T07:50:00+00:00",
    }
    attached_a["option_ctx"] = option_ctx_a

    # Same DB untouched MUST still take O(1) fast-path (0 full replays).
    from src.application.ledger import reserve_verification

    full_replays = 0
    orig_full = bridge.read_coherent_ledger_assignment_snapshot

    def _count_full(*args: Any, **kwargs: Any):
        nonlocal full_replays
        full_replays += 1
        return orig_full(*args, **kwargs)

    monkeypatch.setattr(bridge, "read_coherent_ledger_assignment_snapshot", _count_full)
    monkeypatch.setattr(
        reserve_verification, "read_coherent_ledger_assignment_snapshot", _count_full
    )
    ok_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=attached_a,
        option_context=option_ctx_a,
        wheel_read_model={},
        fx_snapshot={"base_currency": "CNY", "rates": {"USD": 7.2}, "source_status": "live"},
        runtime_root=dir_a,
        ledger_sqlite_path=db_a,
    )
    assert ok_fact["status"] == "available"
    assert ok_fact["reason"] is None
    assert full_replays == 0

    # Counterexample 1A: cross-DB substitution (ledger_sqlite_path=db_b) must fail closed!
    cross_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=attached_a,
        option_context=option_ctx_a,
        wheel_read_model={},
        fx_snapshot={"base_currency": "CNY", "rates": {"USD": 7.2}, "source_status": "live"},
        runtime_root=dir_a,
        ledger_sqlite_path=db_b,
    )
    assert cross_fact["status"] == "unavailable"
    assert cross_fact["reason"] == "cash_position_snapshot_mismatch"
    assert full_replays >= 1

    # Direct bridge call with decision_state_fingerprint=None must ALSO fail closed on cross-DB!
    with pytest.raises(bridge.ReserveVerificationDriftError):
        bridge.verify_current_futu_reserves_readonly(
            account="lx",
            context=attached_a,
            runtime_root=dir_a,
            decision_state_fingerprint=None,
            ledger_sqlite_path=db_b,
        )

    # Counterexample 1B: same-path atomic replacement os.replace(db_b_copy, db_a)!
    # All four consumers with the EXACT same runtime_root=dir_a must fail closed!
    db_b_copy = dir_a / "replacement.sqlite3"
    shutil.copyfile(db_b, db_b_copy)
    os.replace(db_b_copy, db_a)

    replaced_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=attached_a,
        option_context=option_ctx_a,
        wheel_read_model={},
        fx_snapshot={"base_currency": "CNY", "rates": {"USD": 7.2}, "source_status": "live"},
        runtime_root=dir_a,
        ledger_sqlite_path=db_a,
    )
    assert replaced_fact["status"] == "unavailable"
    assert replaced_fact["reason"] == "cash_position_snapshot_mismatch"

    funds_rep, _reliable_rep = _build_funds(
        portfolio_context=attached_a,
        option_positions_context=option_ctx_a,
        data_gaps=[],
        runtime_root=dir_a,
        account="lx",
    )
    assert funds_rep["reason"] == "cash_position_snapshot_mismatch"
    assert not funds_rep["option_opening_available_by_currency"]

    assert (
        sell_put_cash_context_unavailable_reason(
            option_ctx_a, attached_a, runtime_root=dir_a
        )
        == "cash_position_snapshot_mismatch"
    )
    cap_rep = sell_put_opening_capacity(
        symbol="US.AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=attached_a,
        exchange_rate_converter=_converter(),
        runtime_root=dir_a,
    )
    assert cap_rep["put_cash_capacity_available"] is False
    assert cap_rep["put_cash_capacity_reason"] == "cash_position_snapshot_mismatch"

    # 4th consumer: cash_headroom_query (query_sell_put_cash) with mid-flight atomic DB replacement!
    # Re-seed db_a cleanly before query_sell_put_cash reads it, then atomically replace with db_b
    # right between initial read and tail verify_current_futu_reserves_readonly!
    dir_c = tmp_path / "ledger_c"
    dir_c.mkdir()
    db_c, data_cfg_c, _repo_c = _seed_sqlite_ledger_with_assignment(
        dir_c, account="lx", event_id="e_p01_c", strike=100.0, contracts=1,
    )
    cfg_c = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg_c), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}
        },
    }
    monkeypatch.setattr(
        headroom_mod, "load_account_portfolio_context", lambda **_: deepcopy(base_ctx)
    )
    orig_read = headroom_mod._read_assignment_reserve_snapshot_readonly

    def _read_then_atomic_replace(**kwargs: Any):
        res = orig_read(**kwargs)
        repl = dir_c / "replacement_c.sqlite3"
        shutil.copyfile(db_b, repl)
        os.replace(repl, db_c)
        return res

    monkeypatch.setattr(
        headroom_mod, "_read_assignment_reserve_snapshot_readonly", _read_then_atomic_replace
    )
    headroom_rep = headroom_mod.query_sell_put_cash(
        account="lx",
        data_config=data_cfg_c,
        output_format="json",
        base_dir=dir_c,
        runtime_config=cfg_c,
        write_cache=False,
        no_exchange_rates=True,
    )
    assert headroom_rep["cash_occupancy_scope_status"] == "unavailable"
    assert "cash_position_snapshot_mismatch" in (
        headroom_rep["assessment"].get("reason_codes") or []
    )


def test_r1_p0_2_compaction_backup_path_rejects_sidecars_symlinks_and_verifies_backup(
    tmp_path: Path,
) -> None:
    """P0-2: Reject sidecar collisions, dangling symlinks, symlinked parents; verify backup post-compact."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]
    raw_before = inbox_path.read_bytes()

    real_parent = tmp_path / "real_backup_dir"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym_backup_dir"
    sym_parent.symlink_to(real_parent, target_is_directory=True)
    dangling_link = tmp_path / "dangling_backup.sqlite3"
    dangling_link.symlink_to(tmp_path / "nonexistent_target.sqlite3")

    forbidden_targets = [
        Path(f"{inbox_path}-journal"),
        Path(f"{inbox_path}-wal"),
        Path(f"{inbox_path}-shm"),
        inbox_path,
        Path(f"{ledger_path}-journal"),
        Path(f"{ledger_path}-wal"),
        Path(f"{ledger_path}-shm"),
        ledger_path,
        dangling_link,
        sym_parent / "bak.sqlite3",
        sym_parent / ".." / "escaped_bak.sqlite3",
    ]
    for bad_target in forbidden_targets:
        rc, out = _invoke_cli_compact(
            [
                "--runtime-root",
                str(tmp_path),
                "--apply",
                "--confirm",
                "--backup-path",
                str(bad_target),
            ]
        )
        assert rc == 2, f"expected refusal for {bad_target}, got {out}"
        assert out["ok"] is False
        assert out["write_applied"] is False
        assert inbox_path.read_bytes() == raw_before

    # Valid non-colliding, symlink-free backup succeeds AND passes post-compact verification.
    good_bak = real_parent / "verified_backup.sqlite3"
    rc_ok, out_ok = _invoke_cli_compact(
        [
            "--runtime-root",
            str(tmp_path),
            "--apply",
            "--confirm",
            "--backup-path",
            str(good_bak),
        ]
    )
    assert rc_ok == 0
    assert out_ok["ok"] is True
    assert out_ok["write_applied"] is True
    assert good_bak.is_file() and not good_bak.is_symlink()
    assert good_bak.stat().st_size > 0
    assert hashlib.sha256(good_bak.read_bytes()).hexdigest() == out_ok["backup"]["sha256"]
    assert out_ok["backup"]["verified_after_compact"] is True
    assert out_ok["backup"]["evidence_row_count"] == out_ok["total_evidence_rows_before"]
    with closing(sqlite3.connect(good_bak)) as bconn:
        assert (
            bconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
            == out_ok["total_evidence_rows_before"]
        )


@pytest.mark.parametrize(
    "escape_case",
    [
        "inbox_json_array_escaped_evidence_id",
        "inbox_json_obj_escaped_payload_hash",
        "inbox_aux_table_escaped_inbox_id",
        "ledger_json_escaped_evidence_id",
    ],
)
def test_r1_p1_1_compaction_detects_json_escaped_references_across_tables(
    tmp_path: Path, escape_case: str
) -> None:
    """P1-1: Semantic JSON decoding catches \\u003a / \\uXXXX escaped references in inbox & ledger."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        row = ro.execute(
            "SELECT inbox_id, payload_hash, evidence_id FROM trade_inbox_evidence "
            "WHERE inbox_id = ? AND source = 'backfill' "
            "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
            (fx["iid1"],),
        ).fetchone()
    target_iid, target_hash, target_ev_id = str(row[0]), str(row[1]), str(row[2])

    escaped_ev_id = target_ev_id.replace(":", "\\u003a")
    escaped_hash = "\\u{:04x}".format(ord(target_hash[0])) + target_hash[1:]
    escaped_iid = "\\u{:04x}".format(ord(target_iid[0])) + target_iid[1:]

    if escape_case == "inbox_json_array_escaped_evidence_id":
        with closing(sqlite3.connect(inbox_path)) as conn, conn:
            conn.execute("CREATE TABLE custom_inbox_refs (payload_json TEXT)")
            conn.execute(
                "INSERT INTO custom_inbox_refs (payload_json) VALUES (?)",
                (f'["{escaped_ev_id}"]',),
            )
    elif escape_case == "inbox_json_obj_escaped_payload_hash":
        with closing(sqlite3.connect(inbox_path)) as conn, conn:
            conn.execute("CREATE TABLE custom_inbox_refs (payload_json TEXT)")
            conn.execute(
                "INSERT INTO custom_inbox_refs (payload_json) VALUES (?)",
                (f'{{"ref_hash": "{escaped_hash}"}}',),
            )
    elif escape_case == "inbox_aux_table_escaped_inbox_id":
        with closing(sqlite3.connect(inbox_path)) as conn, conn:
            conn.execute("CREATE TABLE custom_inbox_refs (payload_json TEXT)")
            conn.execute(
                "INSERT INTO custom_inbox_refs (payload_json) VALUES (?)",
                (f'["{escaped_iid}"]',),
            )
    else:
        with closing(sqlite3.connect(ledger_path)) as conn, conn:
            conn.execute("CREATE TABLE custom_ledger_audit (note_json TEXT)")
            conn.execute(
                "INSERT INTO custom_ledger_audit (note_json) VALUES (?)",
                (f'["{escaped_ev_id}"]',),
            )

    raw_before = inbox_path.read_bytes()
    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["reference_conflict_count"] >= 1
    assert out_dry["can_apply"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before


@pytest.mark.parametrize(
    "corruption_case",
    [
        "tampered_payload_json_keeps_old_hash",
        "corrupt_kept_earliest_evidence_json",
        "corrupt_non_backfill_evidence_json",
    ],
)
def test_r1_p1_2_compaction_fails_closed_on_tampered_hash_or_corrupt_envelope(
    tmp_path: Path, corruption_case: str
) -> None:
    """P1-2: Tampered payload_json/payload_hash mismatch or corrupt evidence_json fails closed."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=4)
    inbox_path: Path = fx["inbox_path"]

    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        if corruption_case == "tampered_payload_json_keeps_old_hash":
            # Tamper heterogeneous d2_b row (price 3.01 -> 3.00) while retaining original payload_hash!
            row = conn.execute(
                "SELECT rowid, payload_json FROM trade_inbox_evidence "
                "WHERE inbox_id = ? AND payload_hash = ?",
                (fx["iid2"], fx["hashes_d2_b"][0]),
            ).fetchone()
            tampered_payload = json.loads(str(row[1]))
            tampered_payload["price"] = "3.00"
            conn.execute(
                "UPDATE trade_inbox_evidence SET payload_json = ? WHERE rowid = ?",
                (json.dumps(tampered_payload, ensure_ascii=False, sort_keys=True), row[0]),
            )
        elif corruption_case == "corrupt_kept_earliest_evidence_json":
            # Corrupt earliest kept row's evidence_json to truncated "{".
            conn.execute(
                "UPDATE trade_inbox_evidence SET evidence_json = '{' "
                "WHERE inbox_id = ? AND payload_hash = ?",
                (fx["iid1"], fx["legacy_hashes_d1"][0]),
            )
        else:
            # Corrupt non-backfill push row's evidence_json to truncated "{".
            conn.execute(
                "UPDATE trade_inbox_evidence SET evidence_json = '{' "
                "WHERE source = 'push'"
            )

    raw_before = inbox_path.read_bytes()
    with closing(sqlite3.connect(inbox_path)) as ro:
        count_before = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]

    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 2
    assert out_dry["ok"] is False
    assert out_dry["write_applied"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert inbox_path.read_bytes() == raw_before
    with closing(sqlite3.connect(inbox_path)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0] == count_before


def test_r1_p1_3_compaction_honestly_reports_post_commit_vacuum_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3: When DELETE commits and VACUUM fails (ATTACH denied), report write_applied=True + backup_path."""
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=6)
    inbox_path: Path = fx["inbox_path"]
    backup_target = tmp_path / "post_commit_fail_bak.sqlite3"

    orig_connect = comp_mod._connect
    connect_calls = 0

    def _deny_vacuum_attach(path: Path) -> sqlite3.Connection:
        nonlocal connect_calls
        connect_calls += 1
        conn = orig_connect(path)
        # Call 1: backup src_conn; Call 2: DELETE conn; Call 3: VACUUM conn -> block SQLITE_ATTACH.
        if connect_calls == 3:
            def _authorizer(action: int, *_args: Any) -> int:
                if action == sqlite3.SQLITE_ATTACH:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(_authorizer)
        return conn

    monkeypatch.setattr(comp_mod, "_connect", _deny_vacuum_attach)

    rc, out = _invoke_cli_compact(
        [
            "--runtime-root",
            str(tmp_path),
            "--apply",
            "--confirm",
            "--backup-path",
            str(backup_target),
        ]
    )
    assert rc == 2
    assert out["ok"] is False
    assert out["write_applied"] is True
    assert out["delete_committed"] is True
    assert out["deleted_rows"] == 5 + 2 + 1
    assert out["error_stage"] == "vacuum"
    assert out["backup_path"] == str(backup_target.resolve())
    assert out["backup"]["path"] == str(backup_target.resolve())
    assert backup_target.is_file()
    assert any(str(backup_target.resolve()) in step for step in out["recovery_steps"])

    with closing(sqlite3.connect(inbox_path)) as ro:
        actual_rows = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
    assert actual_rows == out["total_evidence_rows_before"] - out["deleted_rows"]
    with closing(sqlite3.connect(backup_target)) as bconn:
        assert (
            bconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
            == out["total_evidence_rows_before"]
        )


def test_r1_p1_4_unbound_deal_id_empty_legacy_row_reuses_id_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4: Empty deal_id (identity_needs_review) legacy raw row reuses original inbox_id with 0 writes."""
    ledger_path = tmp_path / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, tmp_path / "inbox.sqlite3")

    legacy_payload = {
        **_raw_deal(deal_id="", price="2.50"),
        "_trade_intake_source": {
            "source_id": "futu:127.0.0.1:11111",
            "transport": "poll",
            "account": "lx",
            "received_at_utc": "2026-12-30T07:40:00+00:00",
            "query_start_utc": "2026-12-30T01:40:00+00:00",
            "query_end_utc": "2026-12-30T07:40:00+00:00",
        },
    }
    raw_json = json.dumps(legacy_payload, ensure_ascii=False, sort_keys=True)
    raw_hash = hashlib.sha256(raw_json.encode()).hexdigest()
    legacy_inbox_id = hashlib.sha256(
        f"identity-needs-review|backfill|{raw_hash}".encode()
    ).hexdigest()

    # Initialize schema cleanly via one unrelated row, then insert baseline legacy unbound row.
    seed_id = enqueue_trade_payload(
        inbox_path,
        payload=legacy_payload,
        source="backfill",
        broker_deal_key=None,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    # Rewrite row to exact pre-upgrade baseline shape (legacy raw inbox_id + raw payload_hash).
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        conn.execute("DELETE FROM trade_inbox_evidence WHERE inbox_id = ?", (seed_id,))
        conn.execute(
            "UPDATE trade_inbox SET inbox_id = ?, payload_json = ? WHERE inbox_id = ?",
            (legacy_inbox_id, raw_json, seed_id),
        )
    _seed_legacy_raw_backfill_rows(
        inbox_path,
        inbox_id=legacy_inbox_id,
        deal_key=f"payload-sha256:{raw_hash}",
        base_payload=legacy_payload,
        timestamps=[
            (
                1_798_616_400_000,
                "2026-12-30T07:40:00+00:00",
                "2026-12-30T01:40:00+00:00",
                "2026-12-30T07:40:00+00:00",
            )
        ],
    )

    counter_before = _sqlite_change_counter(inbox_path)
    sql_log = _install_sql_trace(monkeypatch, target_db=inbox_path)

    # 1) Verbatim replay -> reuses legacy_inbox_id, 0 writes.
    replayed_verbatim = enqueue_trade_payload(
        inbox_path,
        payload=deepcopy(legacy_payload),
        source="backfill",
        broker_deal_key=None,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert replayed_verbatim == legacy_inbox_id

    # 2) Clock-only change (new received_at_utc, query_start/end stripped) -> reuses legacy_inbox_id, 0 writes.
    clock_only_payload = {
        **_raw_deal(deal_id="", price="2.50"),
        "_trade_intake_source": {
            "source_id": "futu:127.0.0.1:11111",
            "transport": "poll",
            "account": "lx",
            "received_at_utc": "2026-12-30T07:45:00+00:00",
        },
    }
    replayed_clock = enqueue_trade_payload(
        inbox_path,
        payload=clock_only_payload,
        source="backfill",
        broker_deal_key=None,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert replayed_clock == legacy_inbox_id
    assert _sqlite_change_counter(inbox_path) == counter_before
    _assert_zero_write_sql(sql_log)

    with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox").fetchone()[0] == 1
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0] == 1

    # 3) Control: 1-byte economic change (price 2.51) creates a distinct unbound row.
    different_unbound = {
        **_raw_deal(deal_id="", price="2.51"),
        "_trade_intake_source": {
            "source_id": "futu:127.0.0.1:11111",
            "transport": "poll",
            "account": "lx",
            "received_at_utc": "2026-12-30T07:50:00+00:00",
        },
    }
    new_id = enqueue_trade_payload(
        inbox_path,
        payload=different_unbound,
        source="backfill",
        broker_deal_key=None,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert new_id != legacy_inbox_id
    with closing(sqlite3.connect(f"{inbox_path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox").fetchone()[0] == 2


@pytest.mark.parametrize("wal_state", ["cold_wal", "hot_wal", "rollback"])
def test_r1_p1_5_enqueue_zero_write_across_cold_wal_hot_wal_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wal_state: str
) -> None:
    """P1-5: Zero sidecars, zero write SQL, zero fingerprint drift across cold WAL, hot WAL, and rollback."""
    inbox_dir = tmp_path / "store"
    inbox_dir.mkdir()
    ledger_path = inbox_dir / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, inbox_dir / "inbox.sqlite3")
    mapping = {"1001": "lx"}

    first = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-wal-1"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:45:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(first, account_mapping=mapping)
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=first,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )

    hot_writer_conn: sqlite3.Connection | None = None
    target_deal_id = "deal-wal-1"
    target_deal_key = deal_key
    target_inbox_id = inbox_id

    try:
        if wal_state == "cold_wal":
            _make_genuine_cold_wal(inbox_path)
        elif wal_state == "hot_wal":
            with closing(sqlite3.connect(inbox_path)) as conn:
                assert str(conn.execute("PRAGMA journal_mode=wal").fetchone()[0]).lower() == "wal"
            # Commit a brand-new deal into WAL ONLY (autocheckpoint=0, keep conn open so -wal/-shm stay live).
            hot_deal = _bind_backfill_payload_to_source(
                _raw_deal(deal_id="deal-wal-uncheckpointed"),
                futu_account_ids=["1001"],
                account_mapping=mapping,
                host="127.0.0.1",
                port=11111,
                observed_at_utc="2026-12-30T07:46:00+00:00",
            )
            hot_key = broker_deal_key_from_payload(hot_deal, account_mapping=mapping)
            assert hot_key
            hot_json = json.dumps(hot_deal, ensure_ascii=False, sort_keys=True)
            hot_hash = canonical_trade_evidence_payload_hash(hot_deal)
            hot_iid = hashlib.sha256(hot_key.encode()).hexdigest()
            hot_writer_conn = sqlite3.connect(inbox_path)
            hot_writer_conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
            hot_writer_conn.execute("PRAGMA wal_autocheckpoint=0")
            with hot_writer_conn:
                from domain.domain.source_evidence import build_source_evidence
                from src.application.trades.inbox import _execution_content_hash, _inbox_execution_content

                ec_hash = _execution_content_hash(_inbox_execution_content(hot_key, hot_deal))
                hot_ev = build_source_evidence(
                    source="backfill",
                    source_id=str(hot_deal["_trade_intake_source"]["source_id"]),
                    account="lx",
                    data_type="execution",
                    source_record_identity=hot_key,
                    payload_version="provider/unversioned",
                    content_digest=hot_hash,
                    received_at_ms=1000,
                    original_time=hot_deal.get("create_time"),
                    source_timezone="America/New_York",
                    adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
                )
                hot_ev["evidence_set_ref"] = trade_payload_evidence_ref(hot_iid)
                hot_writer_conn.execute(
                    """INSERT INTO trade_inbox (
                        inbox_id, source, deal_id, broker_deal_key, identity_status,
                        payload_json, economic_payload_hash, status, attempt_count,
                        received_at_ms, updated_at_ms, delivery_purpose, receipt_recovery_allowed
                    ) VALUES (?, 'backfill', 'deal-wal-uncheckpointed', ?, 'bound', ?, ?, 'handled', 1, 1000, 1000, 'live', 0)""",
                    (hot_iid, hot_key, hot_json, ec_hash),
                )
                hot_writer_conn.execute(
                    """INSERT INTO trade_inbox_evidence
                    (inbox_id, source, payload_hash, payload_json, received_at_ms, evidence_id, evidence_json)
                    VALUES (?, 'backfill', ?, ?, 1000, ?, ?)""",
                    (
                        hot_iid,
                        hot_hash,
                        hot_json,
                        hot_ev["evidence_id"],
                        json.dumps(hot_ev, ensure_ascii=False, sort_keys=True),
                    ),
                )
            assert Path(f"{inbox_path}-wal").stat().st_size > 0
            target_deal_id = "deal-wal-uncheckpointed"
            target_deal_key = hot_key
            target_inbox_id = hot_iid
        else:
            with closing(sqlite3.connect(inbox_path)) as conn:
                conn.execute("PRAGMA journal_mode=delete")

        dir_mtime_before, files_before = _dir_tree_snapshot(inbox_dir)
        fp_before = _read_trade_source_inbox_state_fingerprint_readonly(ledger_path)
        wal_before = _wal_snapshot(inbox_path)
        counter_before = _sqlite_change_counter(inbox_path)
        sql_log = _install_sql_trace(monkeypatch, target_db=inbox_path)

        # Replay without pre-warming or checkpointing!
        replay = _bind_backfill_payload_to_source(
            _raw_deal(deal_id=target_deal_id),
            futu_account_ids=["1001"],
            account_mapping=mapping,
            host="127.0.0.1",
            port=11111,
            observed_at_utc="2026-12-30T07:55:00+00:00",
        )
        got_id = enqueue_trade_payload(
            inbox_path,
            payload=replay,
            source="backfill",
            broker_deal_key=target_deal_key,
            repo=repo,
            adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
        )
        assert got_id == target_inbox_id
        _assert_zero_write_sql(sql_log)
        assert _read_trade_source_inbox_state_fingerprint_readonly(ledger_path) == fp_before
        assert _wal_snapshot(inbox_path) == wal_before
        assert _sqlite_change_counter(inbox_path) == counter_before
        dir_mtime_after, files_after = _dir_tree_snapshot(inbox_dir)
        assert set(files_after.keys()) == set(files_before.keys())
        # Main DB and -wal must be 100% byte-for-byte & mtime untouched across all 3 modes.
        # (In hot_wal, SQLite's mmap -shm read-mark slot updates in-place on mode=ro read without
        # mutating main DB, -wal, mtime, or directory entries.)
        for name in (inbox_path.name, f"{inbox_path.name}-wal"):
            if name in files_before:
                assert files_after[name] == files_before[name]
        if wal_state == "cold_wal":
            assert not Path(f"{inbox_path}-wal").exists()
            assert not Path(f"{inbox_path}-shm").exists()
    finally:
        if hot_writer_conn is not None:
            hot_writer_conn.close()


def test_r1_p1_6_full_run_history_backfill_process_payload_zero_write_on_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6: Full run_history_backfill + real auto_intake._process_payload executes 0 write SQL on handled deals."""
    from datetime import datetime, timezone
    from src.application.trades import auto_intake
    from src.application.trades.backfill import run_history_backfill

    store_dir = tmp_path / "store"
    store_dir.mkdir()
    ledger_path = store_dir / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, store_dir / "inbox.sqlite3")
    state_path = tmp_path / "trade_intake_state.json"
    audit_path = tmp_path / "trade_intake_audit.jsonl"
    mapping = {"1001": "lx"}

    deal_handled = _raw_deal(
        deal_id="deal-e2e-handled-1",
        order_id="ord-e2e-handled-1",
        futu_account_id="1001",
        price="2.50",
    )
    bound_seed = _bind_backfill_payload_to_source(
        deepcopy(deal_handled),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:40:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(bound_seed, account_mapping=mapping)
    assert deal_key
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=bound_seed,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    # Put inbox into genuine cold WAL to verify P1-5 + P1-6 simultaneously end-to-end!
    _make_genuine_cold_wal(inbox_path)

    counter_before = _sqlite_change_counter(inbox_path)
    sql_log = _install_sql_trace(monkeypatch, target_db=inbox_path)
    process_calls = 0
    real_process_payload = auto_intake._process_payload

    def _counting_process_payload(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal process_calls
        process_calls += 1
        return real_process_payload(*args, **kwargs)

    def _fetch_handled(**_kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return (
            [deepcopy(deal_handled)],
            {
                "account_results": [
                    {
                        "futu_account_id": "1001",
                        "ret": 0,
                        "coverage_status": "complete",
                        "coverage_complete": True,
                        "pagination_complete": True,
                        "truncated": False,
                    }
                ],
                "window_start_utc": "2026-12-30T01:50:00+00:00",
                "window_end_utc": "2026-12-30T07:50:00+00:00",
            },
        )

    cfg_file = tmp_path / "config.us.json"
    cfg_file.write_text(json.dumps({"_resolved": {"market": "us"}}), encoding="utf-8")
    res = run_history_backfill(
        repo=repo,
        state_path=state_path,
        audit_path=audit_path,
        account_mapping=mapping,
        futu_account_ids=["1001"],
        apply_changes=True,
        host="127.0.0.1",
        port=11111,
        config={"_resolved": {"market": "us"}},
        config_path=cfg_file,
        runtime_root=tmp_path,
        backfill_config={"lookback_hours": 6},
        on_result_fn=None,
        process_payload_fn=_counting_process_payload,
        history_deals_fn=_fetch_handled,
        now_fn=lambda: datetime(2026, 12, 30, 7, 50, 0, tzinfo=timezone.utc),
        inbox_path=inbox_path,
    )
    # Verify real auto_intake._process_payload WAS actually invoked (proving L442 -> L624 path!).
    assert process_calls == 1
    assert res["ok"] is True
    assert res["skipped_duplicate_count"] == 1
    assert res["applied_count"] == 0
    assert res["failed_count"] == 0
    _assert_zero_write_sql(sql_log)
    assert _sqlite_change_counter(inbox_path) == counter_before
    assert not Path(f"{inbox_path}-wal").exists()
    assert not Path(f"{inbox_path}-shm").exists()

    # Control: a pending canonical deal IS claimed normally by claim_trade_payload!
    deal_pending = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-e2e-pending-2", order_id="ord-e2e-pending-2", futu_account_id="1001"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:55:00+00:00",
    )
    pending_key = broker_deal_key_from_payload(deal_pending, account_mapping=mapping)
    assert pending_key
    pending_iid = enqueue_trade_payload(
        inbox_path,
        payload=deal_pending,
        source="backfill",
        broker_deal_key=pending_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    from src.application.trades.inbox import claim_trade_payload

    claim = claim_trade_payload(inbox_path, inbox_id=pending_iid, repo=repo, owner="test-worker")
    assert claim is not None
    assert claim["inbox_id"] == pending_iid
    assert claim["attempt_count"] == 1


def test_r1_p1_7_compaction_dry_run_cold_wal_and_hot_wal_zero_dir_mutation(
    tmp_path: Path,
) -> None:
    """P1-7: --dry-run creates zero sidecars and leaves live dir untouched on cold WAL & hot WAL."""
    # Subcase A: genuine cold WAL on BOTH inbox & ledger (fails on SQLite 3.54 with plain mode=ro).
    cold_root = tmp_path / "cold"
    cold_root.mkdir()
    fx_cold = _seed_bloated_compaction_fixture(cold_root, duplicates_per_deal=6)
    _make_genuine_cold_wal(fx_cold["inbox_path"])
    _make_genuine_cold_wal(fx_cold["ledger_path"])
    live_dir_cold = fx_cold["inbox_path"].parent
    mtime_before_cold, files_before_cold = _dir_tree_snapshot(live_dir_cold)

    rc_cold, out_cold = _invoke_cli_compact(["--runtime-root", str(cold_root), "--dry-run"])
    assert rc_cold == 0
    assert out_cold["ok"] is True
    assert out_cold["dry_run"] is True
    assert out_cold["write_applied"] is False
    assert out_cold["backfill_redundant_rows"] == 5 + 2 + 1
    assert _dir_tree_snapshot(live_dir_cold) == (mtime_before_cold, files_before_cold)
    assert not Path(f"{fx_cold['inbox_path']}-wal").exists()
    assert not Path(f"{fx_cold['inbox_path']}-shm").exists()

    # Subcase C: --apply --confirm on cold WAL also succeeds cleanly!
    cold_bak = tmp_path / "cold_apply_bak.sqlite3"
    rc_cold_apply, out_cold_apply = _invoke_cli_compact(
        [
            "--runtime-root",
            str(cold_root),
            "--apply",
            "--confirm",
            "--backup-path",
            str(cold_bak),
        ]
    )
    assert rc_cold_apply == 0
    assert out_cold_apply["ok"] is True
    assert out_cold_apply["write_applied"] is True
    assert out_cold_apply["deleted_rows"] == 8

    # Subcase B: hot WAL with uncheckpointed committed duplicate rows -> dry-run sees them with 0 live dir mutation!
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    fx_hot = _seed_bloated_compaction_fixture(hot_root, duplicates_per_deal=4)
    hot_inbox: Path = fx_hot["inbox_path"]
    with closing(sqlite3.connect(hot_inbox)) as conn:
        assert str(conn.execute("PRAGMA journal_mode=wal").fetchone()[0]).lower() == "wal"

    hot_conn = sqlite3.connect(hot_inbox)
    try:
        hot_conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        hot_conn.execute("PRAGMA wal_autocheckpoint=0")
        from domain.domain.source_evidence import build_source_evidence

        with hot_conn:
            for idx in range(3):
                p = deepcopy(fx_hot["deal1_base"])
                p["_trade_intake_source"] = {
                    **dict(p["_trade_intake_source"]),
                    "received_at_utc": f"2026-12-30T11:0{idx}:00+00:00",
                    "query_start_utc": f"2026-12-30T05:0{idx}:00+00:00",
                    "query_end_utc": f"2026-12-30T11:0{idx}:00+00:00",
                }
                raw_j = json.dumps(p, ensure_ascii=False, sort_keys=True)
                raw_h = hashlib.sha256(raw_j.encode()).hexdigest()
                ev = build_source_evidence(
                    source="backfill",
                    source_id=str(p["_trade_intake_source"]["source_id"]),
                    account="lx",
                    data_type="execution",
                    source_record_identity=fx_hot["deal1_key"],
                    payload_version="provider/unversioned",
                    content_digest=raw_h,
                    received_at_ms=90_000 + idx * 1000,
                    original_time=p.get("create_time"),
                    source_timezone="America/New_York",
                    adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
                )
                ev["evidence_set_ref"] = trade_payload_evidence_ref(fx_hot["iid1"])
                hot_conn.execute(
                    """INSERT INTO trade_inbox_evidence
                    (inbox_id, source, payload_hash, payload_json, received_at_ms, evidence_id, evidence_json)
                    VALUES (?, 'backfill', ?, ?, ?, ?, ?)""",
                    (
                        fx_hot["iid1"],
                        raw_h,
                        raw_j,
                        90_000 + idx * 1000,
                        ev["evidence_id"],
                        json.dumps(ev, ensure_ascii=False, sort_keys=True),
                    ),
                )
        assert Path(f"{hot_inbox}-wal").stat().st_size > 0
        live_dir_hot = hot_inbox.parent
        mtime_before_hot, files_before_hot = _dir_tree_snapshot(live_dir_hot)

        rc_hot, out_hot = _invoke_cli_compact(["--runtime-root", str(hot_root), "--dry-run"])
        assert rc_hot == 0
        assert out_hot["ok"] is True
        assert out_hot["dry_run"] is True
        # Original 3+2+1=6 redundant rows PLUS the 3 uncheckpointed WAL rows = 9!
        assert out_hot["backfill_redundant_rows"] == 9
        assert _dir_tree_snapshot(live_dir_hot) == (mtime_before_hot, files_before_hot)
    finally:
        hot_conn.close()


def test_r1_p2_1_compaction_apply_refuses_readonly_0400_target_without_chmod(
    tmp_path: Path,
) -> None:
    """P2-1: 0400 read-only target inbox is refused fail-closed without chmod escalation."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    raw_before = inbox_path.read_bytes()
    os.chmod(inbox_path, 0o400)
    try:
        assert stat.S_IMODE(inbox_path.stat().st_mode) == 0o400
        rc, out = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--apply", "--confirm"])
        assert rc == 2
        assert out["ok"] is False
        assert out["write_applied"] is False
        assert stat.S_IMODE(inbox_path.stat().st_mode) == 0o400
        assert inbox_path.read_bytes() == raw_before
    finally:
        os.chmod(inbox_path, 0o600)


def test_r1_p2_2_diagnostic_logs_block_non_hex_fingerprint_and_canary_echo(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P2-2: Non-hex fingerprints and arbitrary exception text never echo canaries to logs."""
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import sell_put_cash_context_unavailable_reason

    env = _seed_end_to_end_futu_env(tmp_path)
    canary_opt_ctx = {
        **env["option_ctx"],
        "decision_state_fingerprint": "token=CANARY_XYZ",
    }

    with caplog.at_level(logging.WARNING):
        fact = build_shared_cash_capacity_fact(
            account="lx",
            portfolio_context=env["attached"],
            option_context=canary_opt_ctx,
            wheel_read_model={},
            fx_snapshot={"base_currency": "CNY", "rates": {"USD": 7.2}, "source_status": "live"},
            runtime_root=tmp_path,
            ledger_sqlite_path=env["db_path"],
        )
        assert fact["status"] == "unavailable"
        assert fact["reason"] == "cash_position_snapshot_mismatch"

        funds, _reliable = _build_funds(
            portfolio_context=env["attached"],
            option_positions_context=canary_opt_ctx,
            data_gaps=[],
            runtime_root=tmp_path,
            account="lx",
        )
        assert funds["reason"] == "cash_position_snapshot_mismatch"
        assert not funds["option_opening_available_by_currency"]

        assert (
            sell_put_cash_context_unavailable_reason(
                canary_opt_ctx, env["attached"], runtime_root=tmp_path
            )
            == "cash_position_snapshot_mismatch"
        )

        # Also exercise arbitrary exception text + non-safe account canary through log helper.
        bridge.log_cash_position_snapshot_mismatch(
            logging.getLogger("test.canary"),
            consumer="test_consumer",
            account="acct=CANARY_ACCT",
            exc=ValueError("secret=CANARY_ERR_999"),
            expected_fp="token=CANARY_XYZ",
            observed_fp="bearer CANARY_OBS",
            bound_inbox_fp="not-hex-CANARY_INBOX",
            live_inbox_fp="0123456789abcdef",
        )

    assert "expected_fp=<non_hex_fingerprint>" in caplog.text
    assert "observed_fp=<non_hex_fingerprint>" in caplog.text
    assert "bound_inbox_fp=<non_hex_fingerprint>" in caplog.text
    assert "live_inbox_fp=0123456789ab" in caplog.text
    expected_acct_fp = hashlib.sha256(b"acct=canary_acct").hexdigest()[:12]
    assert f"account_fp={expected_acct_fp}" in caplog.text
    assert "sub_reason=verification_failed" in caplog.text
    for forbidden in (
        "CANARY_XYZ",
        "CANARY_ERR_999",
        "CANARY_ACCT",
        "canary_acct",
        "CANARY_OBS",
        "CANARY_INBOX",
        "token=",
        "secret=",
    ):
        assert forbidden not in caplog.text


# ---------------------------------------------------------------------------
# 8. R2 Independent Review (GPT 6.3 Astra) — All 9 Precision Lock-Down Regressions
# ---------------------------------------------------------------------------


def _install_all_connections_sql_trace(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Trace EVERY SQL statement executed on EVERY sqlite3 connection (Inbox + Ledger + all)."""
    sql_log: list[str] = []
    real_connect = sqlite3.connect

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(sql_log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _traced_connect)
    return sql_log


def test_r2_p0_1_ledger_identity_propagates_lock_and_interrupt_and_is_o1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P0-1: Propagate non-missing-table OperationalError (lock/interrupt) and prove O(1) without COUNT(*)."""
    import time
    from src.application.ledger import assignment_snapshot as snap_mod
    from tests.test_futu_cash_capacity_and_assignment_reserve import (
        _seed_sqlite_ledger_with_assignment,
    )

    db_path, _data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path / "lock_case", account="lx", event_id="e_r2_lock", strike=100.0, contracts=1,
    )

    # (a) Exclusive lock OperationalError MUST propagate (never swallowed into "unreadable").
    # Switch DB to rollback journal mode so BEGIN EXCLUSIVE blocks concurrent readers deterministically.
    real_connect = sqlite3.connect
    with closing(real_connect(db_path)) as mode_conn:
        mode_conn.execute("PRAGMA journal_mode=delete")
    monkeypatch.setattr(
        snap_mod.sqlite3,
        "connect",
        lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0.05}),
    )
    locker = real_connect(db_path)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError):
            snap_mod.read_ledger_generation_watermark_readonly(db_path, account="lx")
    finally:
        locker.rollback()
        locker.close()

    # (b) SQLite interrupt during identity / watermark query MUST propagate (never swallowed).
    def _interrupting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        # Allow BEGIN + first 3 metadata queries, then interrupt right inside identity read!
        calls = 0

        def _prog() -> int:
            nonlocal calls
            calls += 1
            return 1 if calls > 2 else 0

        conn.set_progress_handler(_prog, 1)
        return conn

    monkeypatch.setattr(snap_mod.sqlite3, "connect", _interrupting_connect)
    with pytest.raises(sqlite3.OperationalError):
        snap_mod.read_ledger_generation_watermark_readonly(db_path, account="lx")
    monkeypatch.setattr(snap_mod.sqlite3, "connect", real_connect)

    # (c) Missing trade_events table ("no such table") is still cleanly tolerated without crashing.
    bare_db = tmp_path / "bare.sqlite3"
    with closing(real_connect(bare_db)) as bconn:
        bconn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        bconn.commit()
    wm_bare = snap_mod.read_ledger_generation_watermark_readonly(bare_db, account="lx")
    assert wm_bare["has_source_state"] is False
    assert wm_bare["ledger_db_identity"] != "unreadable"

    # (d) True O(1) check: NO SELECT COUNT(*), 1k vs 100k rows stay same order of magnitude.
    small_db = tmp_path / "small_1k.sqlite3"
    large_db = tmp_path / "large_100k.sqlite3"
    for target_db, nrows in ((small_db, 1_000), (large_db, 100_000)):
        with closing(real_connect(target_db)) as c:
            c.execute(
                "CREATE TABLE trade_events (event_id TEXT PRIMARY KEY, account TEXT, event_json TEXT NOT NULL, trade_time_ms INTEGER NOT NULL)"
            )
            c.executemany(
                "INSERT INTO trade_events (event_id, account, event_json, trade_time_ms) VALUES (?, 'lx', ?, ?)",
                [(f"ev-{i:06d}", '{"account":"lx","qty":1}', 1_700_000_000_000 + i) for i in range(nrows)],
            )
            c.commit()

    def _measure_identity(path: Path) -> tuple[float, list[str], str]:
        trace: list[str] = []
        with closing(real_connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as ro:
            ro.row_factory = sqlite3.Row
            ro.execute("PRAGMA query_only=ON")
            ro.execute("BEGIN")
            # Warm once, then trace + time 15 calls and take median.
            ident = snap_mod._read_ledger_db_identity_readonly(path, ro)
            ro.set_trace_callback(trace.append)
            snap_mod._read_ledger_db_identity_readonly(path, ro)
            ro.set_trace_callback(None)
            samples: list[float] = []
            for _ in range(15):
                t0 = time.perf_counter()
                snap_mod._read_ledger_db_identity_readonly(path, ro)
                samples.append(time.perf_counter() - t0)
        samples.sort()
        return samples[len(samples) // 2], trace, ident

    small_med, small_trace, small_id = _measure_identity(small_db)
    large_med, large_trace, large_id = _measure_identity(large_db)
    assert small_id != large_id
    assert all("COUNT(" not in stmt.upper() for stmt in small_trace + large_trace)
    assert any("PRAGMA page_count" in stmt for stmt in small_trace)
    # 100x more rows must remain O(1) (well under 5x; linear COUNT(*) was ~15x+).
    assert large_med < max(small_med * 5.0, 0.002), (
        f"identity lookup scaled linearly: 1k={small_med*1e6:.1f}us vs 100k={large_med*1e6:.1f}us"
    )


def test_r2_p0_2_compaction_rejects_case_alias_journal_and_protects_backup_sidecar_sentinels(
    tmp_path: Path,
) -> None:
    """R2 P0-2: Reject case/Unicode aliases (<Inbox>-JOURNAL) and protect pre-existing <bak>-journal sentinels."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]
    raw_before = inbox_path.read_bytes()

    # (a) Case-insensitive volume aliases of live DBs and sidecars (e.g. <Inbox>-JOURNAL).
    alias_targets = [
        Path(f"{inbox_path}-JOURNAL"),
        Path(f"{inbox_path}-WaL"),
        Path(f"{inbox_path}-SHM"),
        inbox_path.with_name(inbox_path.name.upper()),
        Path(f"{ledger_path}-JOURNAL"),
        Path(f"{ledger_path}-WAL"),
        ledger_path.with_name(ledger_path.name.upper()),
    ]
    for alias in alias_targets:
        rc, out = _invoke_cli_compact(
            [
                "--runtime-root",
                str(tmp_path),
                "--apply",
                "--confirm",
                "--backup-path",
                str(alias),
            ]
        )
        assert rc == 2, f"expected refusal for case alias {alias}, got {out}"
        assert out["ok"] is False
        assert out["write_applied"] is False
        assert inbox_path.read_bytes() == raw_before

    # (b) Pre-existing backup sidecar sentinels (<bak>-journal, <bak>-wal, <bak>-shm, uppercase)
    #     must refuse fail-closed and leave every sentinel untouched on disk!
    sentinel_dir = tmp_path / "sentinels"
    sentinel_dir.mkdir()
    for suffix in ("-journal", "-wal", "-shm", "-JOURNAL"):
        bak_target = sentinel_dir / f"bak_{suffix.strip('-').lower()}.sqlite3"
        sentinel = Path(f"{bak_target}{suffix}")
        sentinel.write_text("sentinel-keep-me", encoding="utf-8")
        rc_s, out_s = _invoke_cli_compact(
            [
                "--runtime-root",
                str(tmp_path),
                "--apply",
                "--confirm",
                "--backup-path",
                str(bak_target),
            ]
        )
        assert rc_s == 2, f"expected refusal for pre-existing sentinel {sentinel}, got {out_s}"
        assert out_s["ok"] is False
        assert out_s["write_applied"] is False
        assert sentinel.is_file()
        assert sentinel.read_text(encoding="utf-8") == "sentinel-keep-me"
        assert not bak_target.exists()
        assert inbox_path.read_bytes() == raw_before


@pytest.mark.parametrize(
    ("target_db", "ref_kind", "nesting_depth"),
    [
        ("ledger", "inbox_id", 2),
        ("inbox", "evidence_id", 20),
        ("inbox", "payload_hash", 20),
        ("inbox", "inbox_id", 20),
        ("ledger", "evidence_id", 20),
        ("ledger", "payload_hash", 20),
        ("ledger", "inbox_id", 20),
    ],
)
def test_r2_p1_1_compaction_detects_ledger_inbox_id_and_deep_nested_escaped_refs(
    tmp_path: Path, target_db: str, ref_kind: str, nesting_depth: int
) -> None:
    """R2 P1-1: Detect Ledger inbox_id refs and 20-level deep nested JSON-escaped refs in both DBs."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        row = ro.execute(
            "SELECT inbox_id, payload_hash, evidence_id FROM trade_inbox_evidence "
            "WHERE inbox_id = ? AND source = 'backfill' "
            "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
            (fx["iid1"],),
        ).fetchone()
    target_iid, target_hash, target_ev_id = str(row[0]), str(row[1]), str(row[2])

    raw_val = {"inbox_id": target_iid, "payload_hash": target_hash, "evidence_id": target_ev_id}[ref_kind]
    escaped = "\\u{:04x}".format(ord(raw_val[0])) + raw_val[1:].replace(":", "\\u003a")
    nested_json = ("[" * nesting_depth) + f'"{escaped}"' + ("]" * nesting_depth)

    db_to_inject = ledger_path if target_db == "ledger" else inbox_path
    with closing(sqlite3.connect(db_to_inject)) as conn, conn:
        conn.execute("CREATE TABLE refs (t TEXT)")
        conn.execute("INSERT INTO refs (t) VALUES (?)", (nested_json,))

    raw_before = inbox_path.read_bytes()
    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["reference_conflict_count"] >= 1
    assert out_dry["can_apply"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before


def test_r2_p1_1_compaction_safety_limit_exceeded_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-1: Exceeding JSON scan safety bound MUST fail closed as an unjudgeable conflict (never silent return)."""
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    deep_harmless = ("[" * 12) + '"harmless"' + ("]" * 12)
    with closing(sqlite3.connect(ledger_path)) as conn, conn:
        conn.execute("CREATE TABLE deep_blob (t TEXT)")
        conn.execute("INSERT INTO deep_blob (t) VALUES (?)", (deep_harmless,))

    monkeypatch.setattr(comp_mod, "_MAX_JSON_CONTAINER_DEPTH", 8)
    raw_before = inbox_path.read_bytes()

    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["can_apply"] is False
    assert out_dry["reference_conflict_count"] >= 1
    assert any(
        c.get("kind") == "ledger_reference_scan_limit_exceeded"
        for c in out_dry["reference_conflicts"]
    )

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before


@pytest.mark.parametrize(
    "push_tamper",
    [
        "push_tampered_price_keeps_old_hash",
        "push_empty_evidence_json",
        "push_broken_content_digest",
        "push_missing_evidence_json",
    ],
)
def test_r2_p1_2_compaction_validates_non_backfill_row_hash_and_envelope_integrity(
    tmp_path: Path, push_tamper: str
) -> None:
    """R2 P1-2: Tampered push price/hash, empty {}, broken content_digest, or NULL envelope fail closed."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]

    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        row = conn.execute(
            "SELECT rowid, payload_json, evidence_json FROM trade_inbox_evidence WHERE source = 'push'"
        ).fetchone()
        assert row is not None
        rowid, p_json, ev_json = int(row[0]), str(row[1]), str(row[2])
        if push_tamper == "push_tampered_price_keeps_old_hash":
            tampered = json.loads(p_json)
            tampered["price"] = "2.99"
            conn.execute(
                "UPDATE trade_inbox_evidence SET payload_json = ? WHERE rowid = ?",
                (json.dumps(tampered, ensure_ascii=False, sort_keys=True), rowid),
            )
        elif push_tamper == "push_empty_evidence_json":
            conn.execute(
                "UPDATE trade_inbox_evidence SET evidence_json = '{}' WHERE rowid = ?",
                (rowid,),
            )
        elif push_tamper == "push_broken_content_digest":
            ev = json.loads(ev_json)
            ev["content_digest"] = "broken"
            conn.execute(
                "UPDATE trade_inbox_evidence SET evidence_json = ? WHERE rowid = ?",
                (json.dumps(ev, ensure_ascii=False, sort_keys=True), rowid),
            )
        else:
            conn.execute(
                "UPDATE trade_inbox_evidence SET evidence_json = NULL WHERE rowid = ?",
                (rowid,),
            )

    raw_before = inbox_path.read_bytes()
    with closing(sqlite3.connect(inbox_path)) as ro:
        count_before = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]

    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 2
    assert out_dry["ok"] is False
    assert out_dry["write_applied"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert inbox_path.read_bytes() == raw_before
    with closing(sqlite3.connect(inbox_path)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0] == count_before


def test_r2_p1_3_compaction_post_commit_storage_bytes_oserror_still_reports_write_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-3: Post-commit OSError in _sqlite_storage_bytes must NOT escape as write_applied=False."""
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=6)
    inbox_path: Path = fx["inbox_path"]
    backup_target = tmp_path / "post_commit_stat_err_bak.sqlite3"

    orig_storage = comp_mod._sqlite_storage_bytes
    calls = 0

    def _fail_second_storage_call(db_path: Path) -> dict[str, int]:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise OSError("simulated post-commit stat failure")
        return orig_storage(db_path)

    monkeypatch.setattr(comp_mod, "_sqlite_storage_bytes", _fail_second_storage_call)

    rc, out = _invoke_cli_compact(
        [
            "--runtime-root",
            str(tmp_path),
            "--apply",
            "--confirm",
            "--backup-path",
            str(backup_target),
        ]
    )
    assert rc == 2
    assert out["ok"] is False
    assert out["write_applied"] is True
    assert out["delete_committed"] is True
    assert out["deleted_rows"] == 5 + 2 + 1
    assert out["error_stage"] == "post_storage_stats"
    assert out["bytes_after"] is None
    assert out["backup_path"] == str(backup_target.resolve())
    assert out["backup"]["path"] == str(backup_target.resolve())
    assert backup_target.is_file()
    assert any(str(backup_target.resolve()) in step for step in out["recovery_steps"])

    with closing(sqlite3.connect(inbox_path)) as ro:
        assert (
            ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
            == out["total_evidence_rows_before"] - out["deleted_rows"]
        )


def test_r2_p1_5_dual_cold_wal_inbox_and_ledger_replay_creates_zero_sidecars_and_blocks_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-5: Dual cold WAL (Inbox + Ledger) replay creates 0 sidecars on BOTH DBs and still catches association conflicts."""
    store_dir = tmp_path / "dual_cold"
    store_dir.mkdir()
    ledger_path = store_dir / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, store_dir / "inbox.sqlite3")
    mapping = {"1001": "lx"}

    first = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-dual-cold-1", order_id="ord-dual-1"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:45:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(first, account_mapping=mapping)
    assert deal_key
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=first,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )

    # Put BOTH Inbox AND Ledger into genuine cold WAL (no -wal/-shm on either!).
    _make_genuine_cold_wal(inbox_path)
    _make_genuine_cold_wal(ledger_path)

    all_sql = _install_all_connections_sql_trace(monkeypatch)
    fp_before = _read_trade_source_inbox_state_fingerprint_readonly(ledger_path)

    replay = _bind_backfill_payload_to_source(
        _raw_deal(deal_id="deal-dual-cold-1", order_id="ord-dual-1"),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:50:00+00:00",
    )
    got_id = enqueue_trade_payload(
        inbox_path,
        payload=replay,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    assert got_id == inbox_id
    _assert_zero_write_sql(all_sql)
    assert _read_trade_source_inbox_state_fingerprint_readonly(ledger_path) == fp_before
    # Neither Inbox nor Ledger may gain ANY sidecar!
    for db in (inbox_path, ledger_path):
        assert not Path(f"{db}-wal").exists(), f"unexpected -wal created on {db.name}"
        assert not Path(f"{db}-shm").exists(), f"unexpected -shm created on {db.name}"

    # Control: real applied association conflict in Ledger is STILL detected on cold WAL!
    from domain.domain.ledger.events import ContractKey, TradeEvent
    from domain.domain.trade_execution import execution_identity_from_input

    exec_input = {
        "broker_account_ref": {
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "external_id_namespace": "futu.deal",
        "external_execution_id": "deal-dual-cold-exec-2",
        "external_order_id": "ord-dual-2",
        "external_order_namespace": "futu.order",
    }
    exec_key = execution_identity_from_input(exec_input)
    assert exec_key.startswith("execution:v1:")
    exec_payload = _bind_backfill_payload_to_source(
        {
            **_raw_deal(deal_id="deal-dual-cold-exec-2", order_id="ord-dual-2"),
            "execution_input": dict(exec_input),
        },
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:52:00+00:00",
    )
    exec_iid = enqueue_trade_payload(
        inbox_path,
        payload=exec_payload,
        source="backfill",
        broker_deal_key=exec_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=exec_iid,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )
    repo.upsert_trade_event(
        TradeEvent(
            event_id="evt-conflict-assoc",
            event_type="open",
            event_time_ms=1_798_616_100_000,
            contract_key=ContractKey.from_values(
                broker="富途",
                account="lx",
                underlying_symbol="US.AAPL",
                option_type="put",
                strike="100",
                expiration_ymd="2026-12-18",
            ),
            contracts=1,
            price="2.50",
            multiplier=100,
            currency="USD",
            source="futu",
            lot_id="lot-conflict-assoc-1",
            raw_payload={
                "side": "sell",
                "deal_id": "deal-dual-cold-exec-2",
                "order_id": "ord-CONFLICTING-999",
                "external_order_namespace": "futu.order",
                "futu_account_id": "1001",
                "trd_env": "REAL",
                "execution_id": exec_key,
                "execution_input": {**exec_input, "external_order_id": "ord-CONFLICTING-999"},
            },
        ),
    )
    _make_genuine_cold_wal(inbox_path)
    _make_genuine_cold_wal(ledger_path)

    conflicting_replay = _bind_backfill_payload_to_source(
        {
            **_raw_deal(deal_id="deal-dual-cold-exec-2", order_id="ord-dual-2"),
            "execution_input": dict(exec_input),
        },
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:55:00+00:00",
    )
    enqueue_trade_payload(
        inbox_path,
        payload=conflicting_replay,
        source="backfill",
        broker_deal_key=exec_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    stored = read_trade_payload(inbox_path, inbox_id=exec_iid, read_only=True)
    assert stored is not None
    assert stored["status"] == "conflict"
    assert stored["result_reason"] == "broker_applied_association_conflict"


def test_r2_p1_6_full_run_history_backfill_all_connections_zero_begin_immediate_and_zero_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-6: Global all-connection SQL trace across Inbox + Ledger shows 0 BEGIN IMMEDIATE, 0 DML, 0 sidecars."""
    from datetime import datetime, timezone
    from src.application.ledger.commands import discover_expired_lifecycle_cases
    from src.application.trades import auto_intake
    from src.application.trades.backfill import run_history_backfill

    store_dir = tmp_path / "full_all_conn"
    store_dir.mkdir()
    ledger_path = store_dir / "ledger.sqlite3"
    repo = SQLiteOptionPositionsRepository(ledger_path)
    inbox_path = resolve_execution_inbox_path(repo, store_dir / "inbox.sqlite3")
    state_path = tmp_path / "trade_intake_state.json"
    audit_path = tmp_path / "trade_intake_audit.jsonl"
    mapping = {"1001": "lx"}

    deal_handled = _raw_deal(
        deal_id="deal-r2-allconn-1",
        order_id="ord-r2-allconn-1",
        futu_account_id="1001",
        price="2.50",
    )
    bound_seed = _bind_backfill_payload_to_source(
        deepcopy(deal_handled),
        futu_account_ids=["1001"],
        account_mapping=mapping,
        host="127.0.0.1",
        port=11111,
        observed_at_utc="2026-12-30T07:40:00+00:00",
    )
    deal_key = broker_deal_key_from_payload(bound_seed, account_mapping=mapping)
    assert deal_key
    inbox_id = enqueue_trade_payload(
        inbox_path,
        payload=bound_seed,
        source="backfill",
        broker_deal_key=deal_key,
        repo=repo,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["backfill"],
    )
    mark_trade_payload_handled(
        inbox_path,
        inbox_id=inbox_id,
        result={"status": "applied", "reason": "applied_open", "account": "lx"},
    )

    # Put BOTH Inbox AND Ledger into genuine cold WAL!
    _make_genuine_cold_wal(inbox_path)
    _make_genuine_cold_wal(ledger_path)

    # Trace EVERY sqlite3 connection globally (Inbox + Ledger + lifecycle discovery!).
    all_sql = _install_all_connections_sql_trace(monkeypatch)
    process_calls = 0
    real_process_payload = auto_intake._process_payload

    def _counting_process(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal process_calls
        process_calls += 1
        return real_process_payload(*args, **kwargs)

    def _fetch_handled(**_kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return (
            [deepcopy(deal_handled)],
            {
                "account_results": [
                    {
                        "futu_account_id": "1001",
                        "ret": 0,
                        "coverage_status": "complete",
                        "coverage_complete": True,
                        "pagination_complete": True,
                        "truncated": False,
                    }
                ],
                "window_start_utc": "2026-12-30T01:50:00+00:00",
                "window_end_utc": "2026-12-30T07:50:00+00:00",
            },
        )

    cfg_file = tmp_path / "config.us.json"
    cfg_file.write_text(json.dumps({"_resolved": {"market": "us"}}), encoding="utf-8")
    res = run_history_backfill(
        repo=repo,
        state_path=state_path,
        audit_path=audit_path,
        account_mapping=mapping,
        futu_account_ids=["1001"],
        apply_changes=True,
        host="127.0.0.1",
        port=11111,
        config={"_resolved": {"market": "us"}},
        config_path=cfg_file,
        runtime_root=tmp_path,
        backfill_config={"lookback_hours": 6},
        on_result_fn=None,
        process_payload_fn=_counting_process,
        history_deals_fn=_fetch_handled,
        now_fn=lambda: datetime(2026, 12, 30, 7, 50, 0, tzinfo=timezone.utc),
        inbox_path=inbox_path,
    )
    assert res["ok"] is True
    assert res["skipped_duplicate_count"] == 1
    assert process_calls == 1
    # Zero BEGIN IMMEDIATE and zero DML across ALL SQLite connections (Inbox + Ledger)!
    assert len(all_sql) > 0
    _assert_zero_write_sql(all_sql)
    for db in (inbox_path, ledger_path):
        assert not Path(f"{db}-wal").exists(), f"unexpected -wal created on {db.name}"
        assert not Path(f"{db}-shm").exists(), f"unexpected -shm created on {db.name}"

    # Control: when an expired open option lot DOES exist, lifecycle discovery still creates the case!
    from domain.domain.ledger.events import ContractKey, TradeEvent
    from src.application.ledger.writer import persist_trade_event_object

    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="evt-expired-open-1",
            event_type="open",
            event_time_ms=1_760_000_000_000,
            contract_key=ContractKey.from_values(
                broker="富途",
                account="lx",
                underlying_symbol="US.AAPL",
                option_type="put",
                strike="100",
                expiration_ymd="2026-01-16",
            ),
            contracts=1,
            price="2.50",
            multiplier=100,
            currency="USD",
            source="futu",
            lot_id="lot-expired-open-1",
            raw_payload={"side": "sell", "futu_account_id": "1001"},
        ),
    )
    disc = discover_expired_lifecycle_cases(
        repo,
        account="lx",
        observed_at_ms=int(datetime(2026, 12, 30, 7, 50, 0, tzinfo=timezone.utc).timestamp() * 1000),
        apply_changes=True,
    )
    assert len(disc["created_case_ids"]) == 1


@pytest.mark.parametrize("migration_mode", ["one_shot_migrate", "continuous_ping_pong"])
def test_r2_p1_7_compaction_dry_run_defeats_dual_db_reference_migration_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migration_mode: str
) -> None:
    """R2 P1-7: Cross-DB reference migration between Inbox copy and Ledger copy MUST NOT return 0 conflicts/can_apply=True."""
    from contextlib import contextmanager
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        target_ev_id = str(
            ro.execute(
                "SELECT evidence_id FROM trade_inbox_evidence "
                "WHERE inbox_id = ? AND source = 'backfill' "
                "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
                (fx["iid1"],),
            ).fetchone()[0]
        )

    # Initial state: reference exists in Ledger, absent in Inbox.
    with closing(sqlite3.connect(ledger_path)) as conn, conn:
        conn.execute("CREATE TABLE cross_refs (ref TEXT)")
        conn.execute("INSERT INTO cross_refs (ref) VALUES (?)", (target_ev_id,))
    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.execute("CREATE TABLE cross_refs (ref TEXT)")

    orig_open = comp_mod.open_zero_mutation_sqlite_readonly
    inbox_opens = 0
    ref_in_ledger = True

    @contextmanager
    def _toctou_hook_open(path: str | Path, **kwargs: Any):
        nonlocal inbox_opens, ref_in_ledger
        resolved = Path(path).resolve()
        with orig_open(path, **kwargs) as conn:
            if resolved == inbox_path.resolve():
                inbox_opens += 1
                should_mutate = (
                    (migration_mode == "one_shot_migrate" and inbox_opens == 1)
                    or migration_mode == "continuous_ping_pong"
                )
                if should_mutate:
                    if ref_in_ledger:
                        # Between Inbox snapshot and Ledger snapshot: move ref Ledger -> Inbox!
                        with closing(sqlite3.connect(inbox_path)) as ic, ic:
                            ic.execute("INSERT INTO cross_refs (ref) VALUES (?)", (target_ev_id,))
                        with closing(sqlite3.connect(ledger_path)) as lc, lc:
                            lc.execute("DELETE FROM cross_refs")
                        ref_in_ledger = False
                    else:
                        # Move ref back Inbox -> Ledger so every attempt sees drift!
                        with closing(sqlite3.connect(ledger_path)) as lc, lc:
                            lc.execute("INSERT INTO cross_refs (ref) VALUES (?)", (target_ev_id,))
                        with closing(sqlite3.connect(inbox_path)) as ic, ic:
                            ic.execute("DELETE FROM cross_refs")
                        ref_in_ledger = True
            yield conn

    monkeypatch.setattr(comp_mod, "open_zero_mutation_sqlite_readonly", _toctou_hook_open)

    rc, out = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    if migration_mode == "one_shot_migrate":
        # Joint seqlock detects attempt-1 drift, retries, and sees the migrated ref in Inbox!
        assert rc == 0
        assert out["can_apply"] is False
        assert out["reference_conflict_count"] >= 1
    else:
        # Continuous drift across all retries MUST fail closed (rc=2, ok=False, can_apply=False).
        assert rc == 2
        assert out["ok"] is False
        assert out["can_apply"] is False
        assert out["write_applied"] is False


def test_r2_p2_2_valid_charset_account_canary_never_echoed_in_diagnostic_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """R2 P2-2: Valid-charset account names (e.g. CANARY_XYZ) emit one-way account_fp only, never raw text."""
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import sell_put_cash_context_unavailable_reason

    env = _seed_end_to_end_futu_env(tmp_path)
    canary_opt_ctx = {
        **env["option_ctx"],
        "decision_state_fingerprint": "token=CANARY_FP",
    }
    canary_attached = deepcopy(env["attached"])
    canary_attached["filters"] = {"account": "CANARY_XYZ"}
    canary_attached["portfolio_source_account"] = "CANARY_XYZ"

    with caplog.at_level(logging.WARNING):
        bridge.log_cash_position_snapshot_mismatch(
            logging.getLogger("test.r2.canary"),
            consumer="test_consumer",
            account="CANARY_XYZ",
            exc=ValueError("drift"),
            expected_fp="a" * 64,
        )
        bridge.log_cash_position_snapshot_mismatch(
            logging.getLogger("test.r2.canary"),
            consumer="test_consumer",
            account="acct_secret_42",
            exc=ValueError("drift"),
        )
        bridge.log_cash_position_snapshot_mismatch(
            logging.getLogger("test.r2.canary"),
            consumer="test_consumer",
            account=None,
            exc=ValueError("drift"),
        )
        _build_funds(
            portfolio_context=canary_attached,
            option_positions_context=canary_opt_ctx,
            data_gaps=[],
            runtime_root=tmp_path,
            account="CANARY_XYZ",
        )
        sell_put_cash_context_unavailable_reason(
            canary_opt_ctx, canary_attached, runtime_root=tmp_path
        )

    expected_canary_fp = hashlib.sha256(b"canary_xyz").hexdigest()[:12]
    expected_secret_fp = hashlib.sha256(b"acct_secret_42").hexdigest()[:12]
    assert f"account_fp={expected_canary_fp}" in caplog.text
    assert f"account_fp={expected_secret_fp}" in caplog.text
    assert "account_fp=none" in caplog.text
    assert "account=" not in caplog.text
    for forbidden in (
        "CANARY_XYZ",
        "canary_xyz",
        "acct_secret_42",
        "CANARY_FP",
    ):
        assert forbidden not in caplog.text


# ---------------------------------------------------------------------------
# 9. R3 Independent Review (GPT 6.3 Astra) — Final 3 Narrow Compaction Edge Cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target_db", ["inbox", "ledger"])
@pytest.mark.parametrize(
    "edge_case",
    [
        "sqliteX_table",
        "utf8_blob",
        "invalid_utf8_blob_fallback",
        "duplicate_json_keys",
        "nested_duplicate_json_keys",
    ],
)
def test_r3_p1_1_compaction_detects_sqliteX_table_blob_utf8_and_duplicate_json_keys(
    tmp_path: Path, target_db: str, edge_case: str
) -> None:
    """R3 P1-1: Never skip sqliteX tables, UTF-8/raw BLOB columns, or shadowed duplicate JSON keys."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        target_ev_id = str(
            ro.execute(
                "SELECT evidence_id FROM trade_inbox_evidence "
                "WHERE inbox_id = ? AND source = 'backfill' "
                "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
                (fx["iid1"],),
            ).fetchone()[0]
        )
    escaped_ev_id = target_ev_id.replace(":", "\\u003a")
    db_to_inject = ledger_path if target_db == "ledger" else inbox_path

    with closing(sqlite3.connect(db_to_inject)) as conn, conn:
        if edge_case == "sqliteX_table":
            conn.execute("CREATE TABLE sqliteX (v TEXT)")
            conn.execute("INSERT INTO sqliteX (v) VALUES (?)", (f'["{escaped_ev_id}"]',))
        elif edge_case == "utf8_blob":
            conn.execute("CREATE TABLE refs (v TEXT)")
            conn.execute(
                "INSERT INTO refs (v) VALUES (?)",
                (f'["{escaped_ev_id}"]'.encode("utf-8"),),
            )
        elif edge_case == "invalid_utf8_blob_fallback":
            conn.execute("CREATE TABLE refs (v BLOB)")
            conn.execute(
                "INSERT INTO refs (v) VALUES (?)",
                (b"\xff\xfe" + target_ev_id.encode("utf-8") + b"\x80",),
            )
        elif edge_case == "duplicate_json_keys":
            # First "k" holds escaped target ID; second "k" overwrites it in standard dict json.loads!
            conn.execute("CREATE TABLE refs (v TEXT)")
            conn.execute(
                "INSERT INTO refs (v) VALUES (?)",
                (f'{{"k": "{escaped_ev_id}", "k": "ok"}}',),
            )
        else:
            # Double-encoded nested JSON with duplicate keys.
            inner = f'{{"k": "{escaped_ev_id}", "k": "ok"}}'
            conn.execute("CREATE TABLE refs (v TEXT)")
            conn.execute(
                "INSERT INTO refs (v) VALUES (?)",
                (json.dumps({"wrap": inner}),),
            )

    raw_before = inbox_path.read_bytes()
    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["reference_conflict_count"] >= 1
    assert out_dry["can_apply"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before


@pytest.mark.parametrize(
    "tamper_case",
    [
        "backfill_second_row_received_at_ms_zero",
        "push_row_received_at_ms_zero",
        "backfill_negative_received_at_ms",
    ],
)
def test_r3_p1_2_compaction_rejects_received_at_ms_zero_mismatch_for_backfill_and_push(
    tmp_path: Path, tamper_case: str
) -> None:
    """R3 P1-2: Column received_at_ms == 0 (or negative) mismatched against envelope MUST fail closed."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]

    with closing(sqlite3.connect(inbox_path)) as conn, conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        if tamper_case == "backfill_second_row_received_at_ms_zero":
            # Astra R3 exact counterexample: tamper 2nd backfill row's received_at_ms (310000 -> 0)
            # while envelope still has 310000. Must fail closed, never keep tampered row and delete 10000!
            row = conn.execute(
                "SELECT rowid, received_at_ms FROM trade_inbox_evidence "
                "WHERE inbox_id = ? AND source = 'backfill' "
                "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
                (fx["iid1"],),
            ).fetchone()
            assert row is not None and int(row[1]) == 310_000
            conn.execute(
                "UPDATE trade_inbox_evidence SET received_at_ms = 0 WHERE rowid = ?",
                (int(row[0]),),
            )
        elif tamper_case == "push_row_received_at_ms_zero":
            conn.execute(
                "UPDATE trade_inbox_evidence SET received_at_ms = 0 WHERE source = 'push'"
            )
        else:
            row = conn.execute(
                "SELECT rowid FROM trade_inbox_evidence WHERE inbox_id = ? AND source = 'backfill' LIMIT 1",
                (fx["iid1"],),
            ).fetchone()
            conn.execute(
                "UPDATE trade_inbox_evidence SET received_at_ms = -1 WHERE rowid = ?",
                (int(row[0]),),
            )

    raw_before = inbox_path.read_bytes()
    with closing(sqlite3.connect(inbox_path)) as ro:
        count_before = ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]

    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 2
    assert out_dry["ok"] is False
    assert out_dry["write_applied"] is False

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert inbox_path.read_bytes() == raw_before
    with closing(sqlite3.connect(inbox_path)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0] == count_before


@pytest.mark.parametrize(
    ("failure_point", "expected_stage"),
    [
        ("delete_conn_close_oserror", "delete_close"),
        ("vacuum_conn_close_oserror", "post_vacuum_close"),
        ("writer_lock_exit_oserror", "writer_lock_release"),
    ],
)
def test_r3_p1_3_compaction_post_commit_conn_close_and_writer_lock_exit_oserror_report_write_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    expected_stage: str,
) -> None:
    """R3 P1-3: Post-commit OSError in conn.close() or writer_lock.__exit__() MUST report write_applied=True."""
    from contextlib import contextmanager
    import src.application.trades.inbox_compaction as comp_mod

    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=6)
    inbox_path: Path = fx["inbox_path"]
    backup_target = tmp_path / f"r3_p1_3_{failure_point}_bak.sqlite3"

    class _FailCloseConnProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def close(self) -> None:
            self._inner.close()
            raise OSError(f"simulated {failure_point}")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def __setattr__(self, name: str, value: Any) -> None:
            if name == "_inner":
                super().__setattr__(name, value)
            else:
                setattr(self._inner, name, value)

    if failure_point in {"delete_conn_close_oserror", "vacuum_conn_close_oserror"}:
        orig_connect = comp_mod._connect
        target_call_index = 2 if failure_point == "delete_conn_close_oserror" else 3
        connect_calls = 0

        def _wrapped_connect(path: Path) -> Any:
            nonlocal connect_calls
            connect_calls += 1
            conn = orig_connect(path)
            if connect_calls == target_call_index:
                return _FailCloseConnProxy(conn)
            return conn

        monkeypatch.setattr(comp_mod, "_connect", _wrapped_connect)
    else:
        orig_lock = comp_mod._acquire_ledger_writer_lock

        @contextmanager
        def _fail_exit_lock(ledger_path: Path):
            with orig_lock(ledger_path):
                yield
            raise OSError("simulated writer_lock exit failure")

        monkeypatch.setattr(comp_mod, "_acquire_ledger_writer_lock", _fail_exit_lock)

    rc, out = _invoke_cli_compact(
        [
            "--runtime-root",
            str(tmp_path),
            "--apply",
            "--confirm",
            "--backup-path",
            str(backup_target),
        ]
    )
    assert rc == 2
    assert out["ok"] is False
    assert out["write_applied"] is True
    assert out["delete_committed"] is True
    assert out["deleted_rows"] == 5 + 2 + 1
    assert out["error_stage"] == expected_stage
    assert out["backup_path"] == str(backup_target.resolve())
    assert out["backup"]["path"] == str(backup_target.resolve())
    assert backup_target.is_file()
    assert any(str(backup_target.resolve()) in step for step in out["recovery_steps"])

    with closing(sqlite3.connect(inbox_path)) as ro:
        assert (
            ro.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
            == out["total_evidence_rows_before"] - out["deleted_rows"]
        )
    with closing(sqlite3.connect(backup_target)) as bconn:
        assert (
            bconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
            == out["total_evidence_rows_before"]
        )


# ---------------------------------------------------------------------------
# 10. R4 Independent Review (GPT 6.3 Astra) — Multi-Encoding JSON / Unicode BLOBs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target_db", ["inbox", "ledger"])
@pytest.mark.parametrize(
    "encoding",
    [
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
        "utf-8-sig",
    ],
)
@pytest.mark.parametrize(
    "payload_shape",
    [
        "json_array_escaped_evidence_id",
        "duplicate_json_key_escaped_evidence_id",
        "json_array_escaped_inbox_id",
    ],
)
def test_r4_p1_1_compaction_detects_utf16_utf32_utf8sig_json_blobs_in_both_dbs(
    tmp_path: Path, target_db: str, encoding: str, payload_shape: str
) -> None:
    """R4 P1-1: Detect UTF-16/UTF-32/UTF-8-SIG JSON BLOBs (with/without BOM, escapes, duplicate keys)."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        row = ro.execute(
            "SELECT inbox_id, evidence_id FROM trade_inbox_evidence "
            "WHERE inbox_id = ? AND source = 'backfill' "
            "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
            (fx["iid1"],),
        ).fetchone()
    target_iid, target_ev_id = str(row[0]), str(row[1])
    escaped_ev = target_ev_id.replace(":", "\\u003a")
    escaped_iid = "\\u{:04x}".format(ord(target_iid[0])) + target_iid[1:]

    if payload_shape == "json_array_escaped_evidence_id":
        json_text = f'["{escaped_ev}"]'
    elif payload_shape == "duplicate_json_key_escaped_evidence_id":
        json_text = f'{{"k": "{escaped_ev}", "k": "ok"}}'
    else:
        json_text = f'["{escaped_iid}"]'

    blob = json_text.encode(encoding)
    # Confirm Python stdlib json.loads natively parses this RFC 8259 byte payload!
    parsed_check = json.loads(blob)
    assert parsed_check is not None

    db_to_inject = ledger_path if target_db == "ledger" else inbox_path
    with closing(sqlite3.connect(db_to_inject)) as conn, conn:
        conn.execute("CREATE TABLE refs (v TEXT)")
        conn.execute("INSERT INTO refs (v) VALUES (?)", (blob,))
        assert conn.execute("SELECT typeof(v) FROM refs").fetchone()[0] == "blob"

    raw_before = inbox_path.read_bytes()
    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["can_apply"] is False
    assert out_dry["reference_conflict_count"] >= 1

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before


def test_r4_p1_1_compaction_detects_unaligned_garbage_wrapped_utf16_blob(
    tmp_path: Path,
) -> None:
    """R4 P1-1: Detect UTF-16 reference even when preceded by odd invalid prefix byte."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=5)
    inbox_path: Path = fx["inbox_path"]
    ledger_path: Path = fx["ledger_path"]

    with closing(sqlite3.connect(inbox_path)) as ro:
        target_ev_id = str(
            ro.execute(
                "SELECT evidence_id FROM trade_inbox_evidence "
                "WHERE inbox_id = ? AND source = 'backfill' "
                "ORDER BY received_at_ms ASC, rowid ASC LIMIT 1 OFFSET 1",
                (fx["iid1"],),
            ).fetchone()[0]
        )
    blob = b"\xff" + target_ev_id.encode("utf-16-le") + b"\xfe"
    with closing(sqlite3.connect(ledger_path)) as conn, conn:
        conn.execute("CREATE TABLE refs (v BLOB)")
        conn.execute("INSERT INTO refs (v) VALUES (?)", (blob,))

    raw_before = inbox_path.read_bytes()
    rc_dry, out_dry = _invoke_cli_compact(["--runtime-root", str(tmp_path), "--dry-run"])
    assert rc_dry == 0
    assert out_dry["can_apply"] is False
    assert out_dry["reference_conflict_count"] >= 1

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert out_apply["deleted_rows"] == 0
    assert inbox_path.read_bytes() == raw_before



def test_compaction_apply_rejects_unsupported_partial_ledger_schema(
    tmp_path: Path,
) -> None:
    """Apply must fail closed (rc=2, write_applied=False, zero rows deleted) if ledger schema is unsupported/partial."""
    fx = _seed_bloated_compaction_fixture(tmp_path, duplicates_per_deal=3)
    ledger_path = fx["ledger_path"]
    inbox_path = fx["inbox_path"]

    with closing(sqlite3.connect(ledger_path)) as lconn:
        lconn.execute(
            "ALTER TABLE wheel_events RENAME COLUMN event_schema_version TO old_version"
        )
        lconn.commit()
    with closing(sqlite3.connect(inbox_path)) as iconn:
        rows_before = int(
            iconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        )
    assert rows_before > 0

    rc_apply, out_apply = _invoke_cli_compact(
        ["--runtime-root", str(tmp_path), "--apply", "--confirm"]
    )
    assert rc_apply == 2
    assert out_apply["ok"] is False
    assert out_apply["write_applied"] is False
    assert "wheel_events has a legacy schema" in str(
        out_apply.get("error") or ""
    )

    with closing(sqlite3.connect(inbox_path)) as iconn:
        rows_after = int(
            iconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        )
    assert rows_after == rows_before
