from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import sqlite3

import pytest

from test_daily_decision_brief_repository_v2 import _brief, _action
from src.application.daily_decision_brief_repository import (
    DailyDecisionBriefStateError, persist_daily_decision_brief_success,
    persist_daily_decision_brief_failure, read_daily_decision_brief, read_latest_daily_decision_brief,
)
from src.infrastructure.decision_history_sqlite import DecisionHistoryStore, DecisionHistoryError, history_hash_read_scope, history_path


def test_replay_immutable_conflict_new_run_and_failure_current(tmp_path):
    source = _brief(run_id="first", actions=[_action()])
    first = persist_daily_decision_brief_success(base=tmp_path, brief=source)
    repeat = persist_daily_decision_brief_success(base=tmp_path, brief=source)
    assert repeat == first
    with pytest.raises(DailyDecisionBriefStateError, match="history_run_conflict"):
        persist_daily_decision_brief_success(base=tmp_path, brief={**source, "strategy_summary": "changed"})
    failure = persist_daily_decision_brief_failure(base=tmp_path, brief=_brief(run_id="failed", status="failed", actionability="blocked"))
    assert failure["revision"] == 1
    assert failure["actions"] == []
    assert read_latest_daily_decision_brief(base=tmp_path, account="lx", market="US")["brief"] == first["brief"]
    store = DecisionHistoryStore(history_path(tmp_path))
    assert store.get(account="lx", market="US", run_id="failed")["payload"] == failure
    with sqlite3.connect(history_path(tmp_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 2
        with pytest.raises(sqlite3.IntegrityError, match="immutable_decision"):
            conn.execute("UPDATE decisions SET run_id='oops'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable_decision"):
            conn.execute("DELETE FROM decisions")


def test_identical_input_and_payload_keep_independent_objects_and_hash_checks(tmp_path, monkeypatch):
    persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="first"))
    store = DecisionHistoryStore(history_path(tmp_path))
    with store.connect() as conn:
        row = dict(conn.execute("SELECT * FROM decisions").fetchone())
    row.update(input_json=row["payload_json"], input_hash=row["payload_hash"])
    decoded = store.decode(row)
    decoded["input"]["actions"].append("changed")
    assert "changed" not in decoded["payload"]["actions"]
    loads = json.loads
    payload_decodes = []

    def count_loads(encoded):
        if encoded == row["payload_json"]:
            payload_decodes.append(encoded)
        return loads(encoded)

    monkeypatch.setattr(json, "loads", count_loads)
    payload_only = store.decode(row, _payload_only=True)
    assert payload_only == {key: value for key, value in decoded.items() if key != "input"}
    assert len(payload_decodes) == 1
    row["input_hash"] = "0" * 64
    with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
        store.decode(row)
    with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
        store.decode(row, _payload_only=True)


def test_history_hash_reuse_checks_current_bytes_and_preserves_legacy_json(tmp_path):
    persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="first"))
    store = DecisionHistoryStore(history_path(tmp_path))
    with store.connect() as conn:
        row = dict(conn.execute("SELECT * FROM decisions").fetchone())
    with history_hash_read_scope():
        before = store.decode(row)
        assert store.decode(row) == before
        pretty = json.dumps(before["payload"], indent=2)
        assert store.decode({**row, "payload_json": pretty}) == before
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store.decode({**row, "payload_json": pretty, "payload_hash": hashlib.sha256(pretty.encode()).hexdigest()})
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store.decode({**row, "input_json": "{}"})
        with pytest.raises(DecisionHistoryError, match="history_identity_corrupt"):
            store.decode({**row, "run_id": "changed"})


def test_payload_only_reuses_verified_input_bytes_and_validates_changed_rows(tmp_path, monkeypatch):
    persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="first"))
    persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="second"))
    store = DecisionHistoryStore(history_path(tmp_path))
    with store.connect() as conn:
        row = dict(conn.execute("SELECT * FROM decisions WHERE run_id='second'").fetchone())
    assert row["input_json"] != row["payload_json"]
    loads = json.loads
    pretty = json.dumps(loads(row["input_json"]), indent=2)
    decoded_inputs = []

    def count_loads(encoded):
        if encoded in (row["input_json"], pretty):
            decoded_inputs.append(encoded)
        return loads(encoded)

    monkeypatch.setattr(json, "loads", count_loads)
    with history_hash_read_scope():
        first = store.decode(row, _payload_only=True)
        assert store.decode(row, _payload_only=True) == first
        assert decoded_inputs == [row["input_json"]]
        assert store.decode({**row, "input_json": pretty}, _payload_only=True) == first
        assert decoded_inputs[-1] == pretty
        for change, error in (
            ({"input_json": "{}"}, "history_content_corrupt"),
            ({"input_hash": "0" * 64}, "history_content_corrupt"),
            ({"scope_hash": "0" * 64}, "history_scope_corrupt"),
            ({"run_id": "changed"}, "history_identity_corrupt"),
        ):
            with pytest.raises(DecisionHistoryError, match=error):
                store.decode({**row, **change}, _payload_only=True)


def test_json_is_disposable_not_authority_and_missing_sqlite_is_not_empty(tmp_path):
    saved = persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="first"))
    for name in ("current", "revision", "run_brief"):
        saved["paths"][name].unlink()
    assert read_latest_daily_decision_brief(base=tmp_path, account="lx", market="US")["brief"] == saved["brief"]
    saved["paths"]["current"].write_text('{"fake":true}')
    assert read_daily_decision_brief(base=tmp_path, account="lx", market="US", market_trading_date="2026-07-21", revision=0)["brief"] == saved["brief"]
    history_path(tmp_path).unlink()
    result = read_latest_daily_decision_brief(base=tmp_path, account="lx", market="US")
    assert not result["available"] and result["error"] == "history_missing"
    assert not history_path(tmp_path).exists()


def test_concurrent_failed_and_successful_runs_allocate_unique_revisions(tmp_path):
    def write(i):
        brief = _brief(run_id=f"run-{i}")
        if i % 2:
            return persist_daily_decision_brief_failure(base=tmp_path, brief={**brief, "status": "failed", "actionability": "blocked"})["revision"]
        return persist_daily_decision_brief_success(base=tmp_path, brief=brief)["current_revision"]
    with ThreadPoolExecutor(max_workers=4) as workers:
        revisions = list(workers.map(write, range(12)))
    assert sorted(revisions) == list(range(12))


def test_bootstrap_cannot_reuse_legacy_revision(tmp_path):
    path = tmp_path / 'output_accounts/lx/state/daily_decision_brief.US.2026-07-21.r0000.json'
    path.parent.mkdir(parents=True)
    path.write_text('{}')
    with pytest.raises(DailyDecisionBriefStateError, match="history_migration_required"):
        persist_daily_decision_brief_success(base=tmp_path, brief=_brief(run_id="new"))
    assert path.read_text() == '{}'


def test_read_only_missing_and_bad_schema_never_repairs(tmp_path):
    path = history_path(tmp_path)
    with pytest.raises(DecisionHistoryError, match="history_missing"):
        DecisionHistoryStore(path).get(account="lx", market="US")
    assert not path.parent.exists()
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=99")
    before = path.read_bytes()
    with pytest.raises(DecisionHistoryError, match="history_schema_invalid"):
        DecisionHistoryStore(path).get(account="lx", market="US")
    assert path.read_bytes() == before


def test_nonfinite_evidence_is_missing_and_replay_is_stable(tmp_path):
    source = _brief(run_id="nonfinite")
    source["candidates"] = {"csp": [{"symbol": "NVDA", "quote": float("nan"), "metrics": {"iv": float("inf")}}]}
    first = persist_daily_decision_brief_success(base=tmp_path, brief=source)
    stored = DecisionHistoryStore(history_path(tmp_path)).get(account="lx", market="US", run_id="nonfinite")
    assert stored["input"]["candidates"]["csp"][0]["quote"] is None
    assert stored["payload"]["candidates"]["csp"][0]["metrics"]["iv"] is None
    assert persist_daily_decision_brief_success(base=tmp_path, brief=source) == first


def test_batch_methods_short_circuit_empty_keys_without_opening_db(tmp_path, monkeypatch):
    store = DecisionHistoryStore(history_path(tmp_path))
    connect_calls = []
    original_connect = store.connect

    def counted_connect(**kwargs):
        connect_calls.append(kwargs)
        return original_connect(**kwargs)

    monkeypatch.setattr(store, "connect", counted_connect)
    assert store.get_rows_batch(account="lx", market="US", keys=[]) == {}
    assert store.verify_payload_hashes_batch(account="lx", market="US", keys=[]) == {}
    assert connect_calls == []


@pytest.mark.parametrize("use_scope", [False, True])
@pytest.mark.parametrize("column", ["payload_json", "input_json", "scope_json"])
def test_sqlite_blob_columns_preserve_four_way_compatibility(tmp_path, use_scope, column):
    from contextlib import nullcontext
    from src.infrastructure.decision_history_sqlite import (
        _VERIFIED_HISTORY_ROW_PROOFS,
        history_hash_read_scope,
    )

    store = DecisionHistoryStore(history_path(tmp_path))
    source = _brief(run_id=f"blob-{column}-{use_scope}")
    store.append(source, successful=True, build=lambda rev, _p: {**source, "revision": rev})
    day = source["market_trading_date"]
    scope_ctx = history_hash_read_scope if use_scope else nullcontext

    # (a) Valid UTF-8 canonical JSON stored as SQLite BLOB: passes cold & warm, never enters proofs.
    with sqlite3.connect(store.path) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute(f"UPDATE decisions SET {column} = CAST({column} AS BLOB)")
    with scope_ctx():
        first = store.get(account="lx", market="US", market_date=day, revision=0, _payload_only=True)
        assert first is not None
        verified = store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])
        assert verified == {(day, 0): first["payload_hash"]}
        proofs = _VERIFIED_HISTORY_ROW_PROOFS.get()
        assert proofs is None or len(proofs) == 0

    # (b) Unparseable JSON BLOB: all three columns raise history_content_corrupt.
    with sqlite3.connect(store.path) as conn:
        conn.execute(f"UPDATE decisions SET {column} = CAST('not-json' AS BLOB)")
    with scope_ctx():
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])

    # (c) Valid UTF-8 JSON BLOB with mismatched hash: scope_json -> history_scope_corrupt, others -> history_content_corrupt.
    expected_code = "history_scope_corrupt" if column == "scope_json" else "history_content_corrupt"
    with sqlite3.connect(store.path) as conn:
        conn.execute(f"UPDATE decisions SET {column} = CAST('{{\"a\":1}}' AS BLOB)")
    with scope_ctx():
        with pytest.raises(DecisionHistoryError, match=expected_code):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])

    # (d) Non-UTF-8 BLOB: propagates baseline UnicodeDecodeError.
    with sqlite3.connect(store.path) as conn:
        conn.execute(f"UPDATE decisions SET {column} = CAST(x'80' AS BLOB)")
    with scope_ctx():
        with pytest.raises(UnicodeDecodeError):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])


def test_pretty_printed_json_accepts_canonical_hash_without_proof_and_rejects_pretty_hash(tmp_path):
    from src.infrastructure.decision_history_sqlite import (
        _VERIFIED_HISTORY_ROW_PROOFS,
        _json_hash,
        history_hash_read_scope,
    )

    store = DecisionHistoryStore(history_path(tmp_path))
    source = _brief(run_id="pretty-test")
    stored_payload, _ = store.append(source, successful=True, build=lambda rev, _p: {**source, "revision": rev})
    day = stored_payload["market_trading_date"]
    pretty = json.dumps(stored_payload, ensure_ascii=False, indent=2)
    with sqlite3.connect(store.path) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute("UPDATE decisions SET payload_json = ?", (pretty,))

    with history_hash_read_scope():
        decoded = store.get(account="lx", market="US", market_date=day, revision=0, _payload_only=True)
        assert decoded is not None
        assert len(_VERIFIED_HISTORY_ROW_PROOFS.get() or set()) == 0
        verified = store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])
        assert verified == {(day, 0): decoded["payload_hash"]}

    # Tampering payload_hash to sha256(pretty) must still be rejected.
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE decisions SET payload_hash = ?", (_json_hash(pretty),))
    with history_hash_read_scope():
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])


def test_warm_batch_fallback_on_bad_utf8_text_preserves_layered_exceptions_and_caller_order(tmp_path):
    from contextlib import closing
    from src.infrastructure.decision_history_sqlite import history_hash_read_scope

    store = DecisionHistoryStore(history_path(tmp_path))
    day1, day2 = "2026-07-21", "2026-07-22"
    s1 = {**_brief(run_id="r1"), "market_trading_date": day1}
    s2 = {**_brief(run_id="r2"), "market_trading_date": day2}
    store.append(s1, successful=True, build=lambda rev, _p: {**s1, "revision": rev})
    store.append(s2, successful=True, build=lambda rev, _p: {**s2, "revision": rev})

    with history_hash_read_scope():
        assert store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)])

        # Row 1 healthy, Row 2 corrupt UTF-8 TEXT:
        with closing(sqlite3.connect(store.path)) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute("UPDATE decisions SET scope_json = CAST(x'80' AS TEXT) WHERE market_date = ?", (day2,))
            conn.commit()

        # Layer 1: open conn passed directly -> per-key fallback raises sqlite3.OperationalError (no KeyError on Row 1).
        with store.connect() as conn:
            with pytest.raises(sqlite3.OperationalError):
                store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)], conn=conn)

        # Layer 2: exiting S.connect() converts sqlite3.OperationalError to DecisionHistoryError(history_database_error).
        with pytest.raises(DecisionHistoryError, match="history_database_error") as exc_info:
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)])
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)

        # Dual fault: Row 1 payload_hash corrupt + Row 2 bad UTF-8 TEXT -> caller order reports Row 1 first.
        with closing(sqlite3.connect(store.path)) as conn:
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day1,))
            conn.commit()
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)])


def test_batch_verify_rejects_non_first_key_tamper_and_isolates_cross_base_proofs(tmp_path):
    from src.infrastructure.decision_history_sqlite import history_hash_read_scope

    base_a = tmp_path / "a"
    base_b = tmp_path / "b"
    store_a = DecisionHistoryStore(history_path(base_a))
    store_b = DecisionHistoryStore(history_path(base_b))
    day1, day2 = "2026-07-21", "2026-07-22"
    a1 = {**_brief(run_id="a1"), "market_trading_date": day1, "strategy_summary": "base-a-day1"}
    a2 = {**_brief(run_id="a2"), "market_trading_date": day2, "strategy_summary": "base-a-day2"}
    b1 = {**_brief(run_id="b1"), "market_trading_date": day1, "strategy_summary": "base-b-day1"}
    store_a.append(a1, successful=True, build=lambda rev, _p: {**a1, "revision": rev})
    store_a.append(a2, successful=True, build=lambda rev, _p: {**a2, "revision": rev})
    store_b.append(b1, successful=True, build=lambda rev, _p: {**b1, "revision": rev})

    with history_hash_read_scope():
        ha = store_a.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)])
        hb = store_b.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0)])
        assert ha[(day1, 0)] != hb[(day1, 0)]
        # Re-read both bases cleanly without cross-base pollution.
        assert store_a.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)]) == ha
        assert store_b.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0)]) == hb

        # Tamper non-first key in base A -> rejected.
        with sqlite3.connect(store_a.path) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day2,))
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store_a.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0), (day2, 0)])

        # Tamper base B -> rejected despite A's valid day1 proof.
        with sqlite3.connect(store_b.path) as conn:
            conn.execute("DROP TRIGGER decisions_no_update")
            conn.execute("UPDATE decisions SET payload_hash = 'tampered' WHERE market_date = ?", (day1,))
        with pytest.raises(DecisionHistoryError, match="history_content_corrupt"):
            store_b.verify_payload_hashes_batch(account="lx", market="US", keys=[(day1, 0)])


def test_single_transaction_chunked_batch_snapshot_consistency_over_400_keys(tmp_path):
    store = DecisionHistoryStore(history_path(tmp_path))
    seed = {**_brief(run_id="chunk-seed"), "market_trading_date": "2026-07-21"}
    store.append(seed, successful=True, build=lambda rev, _p: {**seed, "revision": rev})

    # Seed 450 rows in WAL mode so a concurrent writer can commit between chunks.
    with sqlite3.connect(store.path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        for idx in range(1, 450):
            payload = {**seed, "run_id": f"chunk-{idx}", "revision": idx}
            DecisionHistoryStore.insert(conn, source=payload, payload=payload, successful=True, scope={})
        conn.commit()

    keys = [("2026-07-21", i) for i in range(450)]
    extra = {**seed, "run_id": "chunk-450", "revision": 450}
    keys_with_extra = [*keys, ("2026-07-21", 450)]

    # Open one read transaction, read chunk 1 (keys[:400]), commit row 450 from a
    # separate connection, then read chunk 2 (keys_with_extra[400:]) on the SAME transaction.
    with store.connect() as conn:
        first_chunk = store.get_rows_batch(account="lx", market="US", keys=keys_with_extra[:400], conn=conn)
        assert len(first_chunk) == 400
        with sqlite3.connect(store.path) as writer:
            DecisionHistoryStore.insert(writer, source=extra, payload=extra, successful=True, scope={})
            writer.commit()
        second_chunk = store.get_rows_batch(account="lx", market="US", keys=keys_with_extra[400:], conn=conn)
        assert len(second_chunk) == 50
        assert ("2026-07-21", 450) not in second_chunk

    # Next independent read transaction immediately sees the committed row 450.
    fresh = store.get_rows_batch(account="lx", market="US", keys=keys_with_extra)
    assert len(fresh) == 451
    assert ("2026-07-21", 450) in fresh


def test_row_proof_rejects_non_int_revisions_real_and_text(tmp_path):
    from contextlib import closing
    from src.application.daily_decision_brief_repository import read_run_daily_decision_brief
    from src.infrastructure.decision_history_sqlite import (
        _VERIFIED_HISTORY_ROW_PROOFS,
        canonical_json,
        content_hash,
        history_hash_read_scope,
    )

    store = DecisionHistoryStore(history_path(tmp_path))
    seed = _brief(run_id="seed-int")
    store.append(seed, successful=True, build=lambda rev, _p: {**seed, "revision": rev})
    day = seed["market_trading_date"]

    # Case 1: REAL revision 0.5 in both table and payload must NOT be registered as int 0.
    real_payload = {**seed, "run_id": "real-rev", "revision": 0.5}
    real_json = canonical_json(real_payload)
    real_hash = content_hash(real_payload)
    scope_json = canonical_json({})
    scope_hash = content_hash({})
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("DROP TRIGGER decisions_no_update")
        conn.execute("DROP TRIGGER decisions_no_delete")
        conn.execute("DELETE FROM decisions")
        conn.execute(
            "INSERT INTO decisions(account,market,market_date,run_id,revision,successful,"
            "scope_json,scope_hash,input_json,input_hash,payload_json,payload_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("lx", "US", day, "real-rev", 0.5, 1, scope_json, scope_hash, real_json, real_hash, real_json, real_hash),
        )
        conn.commit()

    with history_hash_read_scope():
        decoded = store.get(account="lx", market="US", run_id="real-rev", _payload_only=True)
        assert decoded is not None and decoded["revision"] == 0.5
        assert len(_VERIFIED_HISTORY_ROW_PROOFS.get() or set()) == 0
        # Externally tamper table revision from 0.5 -> 0: batch verify must reject with history_identity_corrupt.
        with closing(sqlite3.connect(store.path)) as conn:
            conn.execute("UPDATE decisions SET revision = 0 WHERE run_id = 'real-rev'")
            conn.commit()
        with pytest.raises(DecisionHistoryError, match="history_identity_corrupt"):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])

    # Case 2: Reverse — valid int revision 0 registered in proofs, then tampered to REAL 0.5 -> must reject.
    int_payload = {**seed, "run_id": "int-rev", "revision": 0}
    int_json = canonical_json(int_payload)
    int_hash = content_hash(int_payload)
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("DELETE FROM decisions")
        conn.execute(
            "INSERT INTO decisions(account,market,market_date,run_id,revision,successful,"
            "scope_json,scope_hash,input_json,input_hash,payload_json,payload_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("lx", "US", day, "int-rev", 0, 1, scope_json, scope_hash, int_json, int_hash, int_json, int_hash),
        )
        conn.commit()
    with history_hash_read_scope():
        assert store.get(account="lx", market="US", market_date=day, revision=0, _payload_only=True) is not None
        assert len(_VERIFIED_HISTORY_ROW_PROOFS.get() or set()) == 1
        with closing(sqlite3.connect(store.path)) as conn:
            conn.execute("UPDATE decisions SET revision = 0.5 WHERE run_id = 'int-rev'")
            conn.commit()
        with store.connect() as conn:
            row = conn.execute("SELECT * FROM decisions WHERE run_id = 'int-rev'").fetchone()
            with pytest.raises(DecisionHistoryError, match="history_identity_corrupt"):
                store.verify_row_payload_hash(row)

    # Case 3: Text revision "oops" in both table and payload must NOT raise bare ValueError under hash scope.
    text_payload = {**seed, "run_id": "text-rev", "revision": "oops"}
    text_json = canonical_json(text_payload)
    text_hash = content_hash(text_payload)
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("DELETE FROM decisions")
        conn.execute(
            "INSERT INTO decisions(account,market,market_date,run_id,revision,successful,"
            "scope_json,scope_hash,input_json,input_hash,payload_json,payload_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("lx", "US", day, "text-rev", "oops", 1, scope_json, scope_hash, text_json, text_hash, text_json, text_hash),
        )
        conn.commit()
    no_scope = read_run_daily_decision_brief(base=tmp_path, account="lx", market="US", run_id="text-rev")
    with history_hash_read_scope():
        with_scope = read_run_daily_decision_brief(base=tmp_path, account="lx", market="US", run_id="text-rev")
        assert len(_VERIFIED_HISTORY_ROW_PROOFS.get() or set()) == 0
    assert no_scope["reason"] == "state_invalid"
    assert with_scope == no_scope


def test_warm_batch_does_not_fallback_after_transaction_rollback(tmp_path, monkeypatch):
    store = DecisionHistoryStore(history_path(tmp_path))
    seed = _brief(run_id="tx-lost")
    store.append(seed, successful=True, build=lambda rev, _p: {**seed, "revision": rev})
    day = seed["market_trading_date"]

    get_calls = []
    original_get = store.get

    def tracked_get(*args, **kwargs):
        get_calls.append((args, kwargs))
        return original_get(*args, **kwargs)

    def rollback_and_fail(*, account, market, keys, conn=None):
        assert conn is not None and conn.in_transaction
        conn.rollback()
        raise sqlite3.OperationalError("simulated batch failure that ended transaction")

    monkeypatch.setattr(store, "get", tracked_get)
    monkeypatch.setattr(store, "get_rows_batch", rollback_and_fail)

    # Layer 1: direct open connection -> re-raises OperationalError with zero per-key get fallback.
    with store.connect() as conn:
        with pytest.raises(sqlite3.OperationalError, match="ended transaction"):
            store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)], conn=conn)
    assert get_calls == []

    # Layer 2: exiting S.connect() -> DecisionHistoryError(history_database_error) with zero per-key get fallback.
    with pytest.raises(DecisionHistoryError, match="history_database_error") as exc_info:
        store.verify_payload_hashes_batch(account="lx", market="US", keys=[(day, 0)])
    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert get_calls == []
