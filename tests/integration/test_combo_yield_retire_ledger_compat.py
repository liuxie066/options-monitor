"""Cross-version SQLite ledger compatibility (real v4.6.83 854a4b123 -> current), 11-group monthly/yearly performance parity, 3-way Long Call settlement, pre-write combo rejection, and zero-leakage tests."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tarfile
from typing import Any

import pytest

from domain.domain.combo_yield_lifecycle import build_option_group_inventory
from src.application.daily_decision_brief_renderer import render_fixed_report
from src.application.daily_decision_brief_service import _pending_attribution_for_brief
from src.application.ledger.api import (
    apply_trade_attribution,
    build_trade_attribution_view,
    list_combo_pair_inferences,
    preview_manual_position_adjust,
    preview_manual_position_open,
    read_trade_attribution_snapshot,
    record_lifecycle_expire_close,
    record_manual_exercise,
    record_manual_position_adjust,
    record_manual_position_close,
    record_manual_position_open,
    validate_combo_group_membership,
    write_trade_attribution_decision,
)
from src.application.ledger.combo_membership import resolve_combo_group_membership
from src.application.ledger.projector_implementation import (
    EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT,
)
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import query as perf_query
from src.application.performance import service as perf_service
from domain.domain.option_position_identity import normalize_broker


REPO_ROOT = Path(__file__).resolve().parents[2]
OLD_BASELINE_COMMIT = "854a4b1232bd8c9bd159eea4adc78229275bd7fb"
OLD_VERSION = "4.6.83"
BASE_MS = 1_780_000_000_000  # 2026-05-27T21:46:40Z (May 2026)
REPORT_NOW_MS = BASE_MS + 10 * 86_400_000  # 2026-06-06 UTC (after May 2026 closes)


def _sqlite_header_schema_cookie(db_path: Path) -> int:
    header = db_path.read_bytes()[:100]
    assert len(header) >= 44 and header.startswith(b"SQLite format 3\x00")
    return int(struct.unpack(">I", header[40:44])[0])


def _pragma_schema_version(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(conn.execute("PRAGMA schema_version").fetchone()[0])


def _projection_source_state_row(db_path: Path) -> dict[str, Any]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT singleton_id, source_generation, projector_schema,
                   projector_implementation_fingerprint, sqlite_schema_cookie,
                   checkpoint_mode, last_full_verified_source_generation
            FROM position_projection_source_state
            WHERE singleton_id = 1
            """
        ).fetchone()
    assert row is not None, "position_projection_source_state singleton row is missing"
    return dict(row)


def _projection_head_row(db_path: Path, account: str) -> dict[str, Any]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT account, lots_generation, built_source_generation, built_lots_generation,
                   projection_fingerprint, lot_count, projector_schema,
                   projector_implementation_fingerprint, status
            FROM position_projection_heads
            WHERE account = ?
            """,
            (account,),
        ).fetchone()
    assert row is not None, f"position_projection_heads row for {account} is missing"
    return dict(row)


def _copy_sqlite_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src) as source_conn, sqlite3.connect(dst) as dest_conn:
        source_conn.backup(dest_conn)


def _table_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "trade_events",
        "wheel_events",
        "strategy_group_identities",
        "combo_pair_inferences",
    )
    with sqlite3.connect(db_path) as conn:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def _extract_old_baseline_tree(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "archive",
            "--format=tar",
            OLD_BASELINE_COMMIT,
            "VERSION",
            "src",
            "domain",
            "configs",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
        tar.extractall(path=dst, filter="data")
    assert (dst / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    return dst


def _query_public_performance_report(
    repo: SQLiteOptionPositionsRepository,
    *,
    payload: dict[str, Any],
    base_dir: Path,
) -> dict[str, Any]:
    cfg = {"market": "us", "accounts": ["lx"]}
    data, warnings, _meta = perf_query.option_performance_report_tool(
        payload,
        load_runtime_config=lambda **kw: (base_dir / "config.us.json", cfg),
        resolve_public_data_config_path=lambda *args: base_dir / "portfolio.runtime.json",
        normalize_broker=normalize_broker,
        resolve_option_positions_repo=lambda **kw: (repo.db_path, repo),
        build_option_period_performance=perf_service.build_option_period_performance,
        repo_base=lambda: base_dir,
        mask_path=lambda p: "<bound-runtime>",
        now_ms=REPORT_NOW_MS,
    )
    assert warnings == []
    return data


def _seed_v4_6_83_db_with_real_baseline_code(tmp_path: Path, db_path: Path) -> dict[str, Any]:
    """Generate the baseline SQLite DB and frozen expectations using REAL v4.6.83 (854a4b123) code in a subprocess."""
    old_tree = _extract_old_baseline_tree(tmp_path / "old_v4_6_83_src")
    helper_script = tmp_path / "seed_v4_6_83_baseline.py"
    helper_script.write_text(
        f"""
from __future__ import annotations
import json
from pathlib import Path
import sqlite3
import struct
import sys

old_tree = Path({str(old_tree.resolve())!r}).resolve()
repo_root = Path({str(REPO_ROOT.resolve())!r}).resolve()
sys.path = [p for p in sys.path if Path(p or '.').resolve() != repo_root]
sys.path.insert(0, str(old_tree))

from domain.domain.combo_identity import build_combo_identity_intent, identity_from_intent
from domain.domain.combo_yield_lifecycle import build_option_group_inventory
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.option_position_identity import normalize_broker
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events
from src.application.ledger import repository as old_repo_mod
from src.application.ledger.position_projection_runtime import run_position_projection_forced_full
from src.application.ledger.projector_implementation import EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT as OLD_PROJECTOR_FINGERPRINT
from src.application.ledger.writer import persist_trade_event_objects_atomically
from src.application.performance import query as old_perf_query
from src.application.performance import service as old_perf_service

# Prove this subprocess executes strictly from the archived v4.6.83 source tree.
assert Path(old_repo_mod.__file__).resolve().is_relative_to(old_tree), old_repo_mod.__file__
assert Path(old_perf_service.__file__).resolve().is_relative_to(old_tree), old_perf_service.__file__
assert (old_tree / "VERSION").read_text(encoding="utf-8").strip() == {OLD_VERSION!r}

BASE_MS = {BASE_MS!r}
REPORT_NOW_MS = {REPORT_NOW_MS!r}
db_path = Path({str(db_path.resolve())!r})

repo = old_repo_mod.SQLiteOptionPositionsRepository(db_path, initialize=True)
group_ids = []
open_long_call_lot_ids = []

for idx in range(11):
    group_id = f"combo_yield:hist_{{idx:02d}}"
    group_ids.append(group_id)
    is_open_9992 = idx >= 9
    symbol = "9992.HK" if is_open_9992 else "NVDA"
    currency = "HKD" if is_open_9992 else "USD"
    multiplier = 200 if is_open_9992 else 100
    exp_put = "2026-09-29" if is_open_9992 else f"2026-06-{{10 + idx:02d}}"
    exp_call = "2026-12-30" if is_open_9992 else f"2026-06-{{10 + idx:02d}}"
    put_strike = 180.0 + idx if is_open_9992 else 100.0 + idx
    call_strike = 260.0 + (idx - 9) * 10.0 if is_open_9992 else 130.0 + idx
    t0 = BASE_MS + idx * 10_000

    put_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol=symbol,
        option_type="put", strike=put_strike, expiration_ymd=exp_put,
    )
    call_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol=symbol,
        option_type="call", strike=call_strike, expiration_ymd=exp_call,
    )
    put_event_id = f"hist-put-open-{{idx:02d}}"
    call_event_id = f"hist-call-open-{{idx:02d}}"
    put_lot_id = f"lot-put-{{idx:02d}}"
    call_lot_id = f"lot-call-{{idx:02d}}"

    fee_amount = 15.0 if currency == "HKD" else 1.25
    broker_base = {{
        "source_type": "broker_trade_event",
        "futu_account_id": "1001",
        "fee_amount": fee_amount,
    }}
    put_open = TradeEvent(
        event_id=put_event_id,
        event_type="open",
        event_time_ms=t0,
        contract_key=put_key,
        contracts=1,
        price=6.5 + idx * 0.25,
        currency=currency,
        multiplier=multiplier,
        source="opend_push",
        lot_id=put_lot_id,
        raw_payload={{
            **broker_base,
            "order_id": f"ord-put-open-{{idx:02d}}",
            "side": "sell",
            "strategy_snapshot": {{
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": group_id,
            }},
        }},
    )
    call_open = TradeEvent(
        event_id=call_event_id,
        event_type="open",
        event_time_ms=t0 + 100,
        contract_key=call_key,
        contracts=1,
        price=2.2 + idx * 0.1,
        currency=currency,
        multiplier=multiplier,
        source="opend_push",
        lot_id=call_lot_id,
        raw_payload={{
            **broker_base,
            "order_id": f"ord-call-open-{{idx:02d}}",
            "side": "buy",
            "strategy_snapshot": {{
                "strategy": "combo_yield",
                "leg_role": "participation_call",
                "strategy_group_id": group_id,
            }},
        }},
    )
    events = [
        put_open,
        call_open,
        TradeEvent(
            event_id=f"hist-put-close-{{idx:02d}}",
            event_type="close",
            event_time_ms=t0 + 500,
            contract_key=put_key,
            contracts=1,
            price=0.5,
            currency=currency,
            multiplier=multiplier,
            source="opend_push",
            target_lot_id=put_lot_id,
            raw_payload={{
                **broker_base,
                "order_id": f"ord-put-close-{{idx:02d}}",
                "side": "buy",
                "close_reason": "manual_take_profit",
            }},
        ),
    ]
    if not is_open_9992:
        events.append(
            TradeEvent(
                event_id=f"hist-call-close-{{idx:02d}}",
                event_type="close",
                event_time_ms=t0 + 600,
                contract_key=call_key,
                contracts=1,
                price=4.1 + idx * 0.15,
                currency=currency,
                multiplier=multiplier,
                source="opend_push",
                target_lot_id=call_lot_id,
                raw_payload={{
                    **broker_base,
                    "order_id": f"ord-call-close-{{idx:02d}}",
                    "side": "sell",
                    "close_reason": "manual_take_profit",
                }},
            )
        )
    else:
        open_long_call_lot_ids.append(call_lot_id)

    persist_trade_event_objects_atomically(repo, events)

    first_leg = {{
        "strategy_group_id": group_id,
        "strategy": "combo_yield",
        "broker": "富途",
        "account": "lx",
        "symbol": symbol,
        "leg_role": "funding_put",
        "contracts": 1,
        "open_event_id": put_event_id,
        "record_id": put_lot_id,
        "contract_key": put_key.to_dict(),
        "currency": currency,
        "multiplier": float(multiplier),
        "strike": put_strike,
        "expiration_ymd": exp_put,
    }}
    second_leg = {{
        "strategy_group_id": group_id,
        "strategy": "combo_yield",
        "broker": "富途",
        "account": "lx",
        "symbol": symbol,
        "leg_role": "participation_call",
        "contracts": 1,
        "open_event_id": call_event_id,
        "record_id": call_lot_id,
        "contract_key": call_key.to_dict(),
        "currency": currency,
        "multiplier": float(multiplier),
        "strike": call_strike,
        "expiration_ymd": exp_call,
    }}
    intent = build_combo_identity_intent(first_leg=first_leg, second_leg=second_leg)
    identity = identity_from_intent(intent, first_leg=first_leg, second_leg=second_leg)
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.insert_strategy_group_identity(identity, conn=conn)

# Insert one unlinked ordinary fill and one historical expired_unresolved combo_pair_inference.
ref = {{"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}}
ord_exec = {{
    "external_id_namespace": "futu.deal",
    "external_execution_id": "ord-open-1",
    "broker_account_ref": ref,
}}
ord_key = ContractKey.from_values(
    broker="富途", account="lx", underlying_symbol="NVDA",
    option_type="put", strike=95.0, expiration_ymd="2026-11-20",
)
persist_trade_event_objects_atomically(
    repo,
    [
        TradeEvent(
            event_id="ord-open-1",
            event_type="open",
            event_time_ms=BASE_MS + 500_000,
            contract_key=ord_key,
            contracts=1,
            price=3.0,
            currency="USD",
            multiplier=100,
            source="futu",
            lot_id="lot-ord-1",
            raw_payload={{
                "side": "sell",
                "execution_input": ord_exec,
                "execution_id": execution_identity_from_input(ord_exec),
            }},
        )
    ],
)
with repo._writer_connection(begin_immediate=True) as conn:
    repo.upsert_combo_pair_inference(
        {{
            "schema_version": "combo_pair_inference.v1",
            "algorithm_version": "post_trade_combo.v1",
            "inference_id": "hist-expired-inf-1",
            "account": "lx",
            "symbol": "NVDA",
            "market": "US",
            "market_date": "2026-06-01",
            "runtime_environment": "runtime",
            "put_record_id": "lot-ord-1",
            "put_open_event_id": "ord-open-1",
            "call_record_id": open_long_call_lot_ids[0],
            "call_open_event_id": "hist-call-open-09",
            "contracts": 1,
            "status": "expired_unresolved",
            "evidence_grade": "exact_delivered_candidate",
            "input_snapshot_hash": "a" * 64,
            "strategy_group_id": "combo_yield:expired_hist",
            "put_lot_snapshot": {{"lot_id": "lot-ord-1"}},
            "call_lot_snapshot": {{"lot_id": open_long_call_lot_ids[0]}},
            "candidate_exposure_ids": ["exp-hist-1"],
            "proposal_expires_at_ms": BASE_MS + 1000,
            "created_at_ms": BASE_MS,
            "updated_at_ms": BASE_MS + 2000,
        }},
        conn=conn,
    )

# Enable checkpointing and run forced-full projection in v4.6.83 so position_projection_source_state
# records concrete sqlite_schema_cookie, projector_implementation_fingerprint, and trusted head.
repo.set_position_projection_checkpoint_mode("enabled")
forced = run_position_projection_forced_full(repo, seed_checkpoint=True)
assert forced.publication.heads_trusted, forced

# Capture frozen v4.6.83 schema cookies, application source_state & head rows, 11-group inventory, and monthly/yearly performance reports.
header = db_path.read_bytes()[:100]
header_cookie = int(struct.unpack(">I", header[40:44])[0])
with sqlite3.connect(db_path) as conn:
    conn.row_factory = sqlite3.Row
    pragma_schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    source_state = dict(
        conn.execute(
            '''
            SELECT singleton_id, source_generation, projector_schema,
                   projector_implementation_fingerprint, sqlite_schema_cookie,
                   checkpoint_mode, last_full_verified_source_generation
            FROM position_projection_source_state
            WHERE singleton_id = 1
            '''
        ).fetchone()
    )
    head_lx = dict(
        conn.execute(
            '''
            SELECT account, lots_generation, built_source_generation, built_lots_generation,
                   projection_fingerprint, lot_count, projector_schema,
                   projector_implementation_fingerprint, status
            FROM position_projection_heads
            WHERE account = 'lx'
            '''
        ).fetchone()
    )

all_events = repo.list_trade_events()
all_lots = repo.list_position_lots()
strategy_meta = lot_strategy_metadata_from_trade_events(all_events)
lot_rows = []
for row in all_lots:
    fields = dict(repo.get_position_lot_fields(row["record_id"]) or {{}})
    ck = fields.get("contract_key") or {{}}
    meta = dict(strategy_meta.get(row["record_id"]) or {{}})
    lot_rows.append(
        {{
            "record_id": row["record_id"],
            "account": ck.get("account"),
            "symbol": ck.get("underlying_symbol"),
            "option_type": ck.get("option_type"),
            "side": fields.get("position_side"),
            "contracts": fields.get("contracts_opened"),
            "contracts_open": fields.get("contracts_open"),
            "contracts_closed": fields.get("contracts_closed"),
            "expiration_ymd": ck.get("expiration_ymd"),
            **meta,
        }}
    )
inventory = build_option_group_inventory(lot_rows)

def _old_perf(payload):
    cfg = {{"market": "us", "accounts": ["lx"]}}
    data, warnings, _meta = old_perf_query.option_performance_report_tool(
        payload,
        load_runtime_config=lambda **kw: (db_path.parent / "config.us.json", cfg),
        resolve_public_data_config_path=lambda *args: db_path.parent / "portfolio.runtime.json",
        normalize_broker=normalize_broker,
        resolve_option_positions_repo=lambda **kw: (db_path, repo),
        build_option_period_performance=old_perf_service.build_option_period_performance,
        repo_base=lambda: db_path.parent,
        mask_path=lambda p: "<bound-runtime>",
        now_ms=REPORT_NOW_MS,
    )
    assert warnings == []
    return data

monthly_report = _old_perf({{"config_key": "us", "account": "lx", "period": "month", "month": "2026-05", "include_rows": True}})
yearly_report = _old_perf({{"config_key": "us", "account": "lx", "period": "year", "year": 2026, "include_rows": True}})

print(json.dumps({{
    "version": {OLD_VERSION!r},
    "projector_fingerprint": OLD_PROJECTOR_FINGERPRINT,
    "group_ids": group_ids,
    "open_long_call_lot_ids": open_long_call_lot_ids,
    "ordinary_execution_key": execution_identity_from_input(ord_exec),
    "header_cookie": header_cookie,
    "pragma_schema_version": pragma_schema_version,
    "source_state": source_state,
    "head_lx": head_lx,
    "inventory": inventory,
    "monthly_report": monthly_report,
    "yearly_report": yearly_report,
}}, ensure_ascii=False))
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(old_tree)
    proc = subprocess.run(
        [sys.executable, str(helper_script)],
        cwd=str(old_tree),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert proc.returncode == 0, f"v4.6.83 baseline seeder failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_cross_version_sqlite_schema_cookie_11_groups_3_settlements_and_retired_write_guards(tmp_path: Path) -> None:
    base_db = tmp_path / "base_v4_6_83.sqlite3"
    baseline = _seed_v4_6_83_db_with_real_baseline_code(tmp_path, base_db)

    # 1. Cross-version verification: reopen real v4.6.83 (854a4b123) DB under CURRENT code with initialize=True.
    #    Verify SQLite header cookie, PRAGMA schema_version, application position_projection_source_state row
    #    (including sqlite_schema_cookie & projector_implementation_fingerprint), and position_projection_heads row.
    assert baseline["source_state"]["sqlite_schema_cookie"] is not None
    assert (
        baseline["source_state"]["projector_implementation_fingerprint"]
        == baseline["projector_fingerprint"]
    )
    assert baseline["head_lx"]["status"] == "trusted"

    reopened = SQLiteOptionPositionsRepository(base_db, initialize=True)
    assert _pragma_schema_version(base_db) == baseline["pragma_schema_version"]
    assert _sqlite_header_schema_cookie(base_db) == baseline["header_cookie"]
    reopened_source_state = _projection_source_state_row(base_db)
    assert reopened_source_state == baseline["source_state"]
    assert reopened_source_state["sqlite_schema_cookie"] == baseline["source_state"]["sqlite_schema_cookie"]
    assert (
        reopened_source_state["projector_implementation_fingerprint"]
        == baseline["projector_fingerprint"]
    )
    reopened_head_lx = _projection_head_row(base_db, "lx")
    assert reopened_head_lx == baseline["head_lx"]
    # Source identity changes invalidate cached projections without altering facts.
    # Rebuild the synthetic fixture under the current implementation before comparing
    # its business semantics with the historical report.
    from src.application.ledger.position_projection_runtime import run_position_projection_forced_full
    before_counts = _table_counts(base_db)
    run_position_projection_forced_full(reopened)
    assert _projection_source_state_row(base_db)["projector_implementation_fingerprint"] == EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT
    assert _projection_head_row(base_db, "lx")["projector_implementation_fingerprint"] == EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT
    assert _table_counts(base_db) == before_counts

    # 2. Verify all 11 historical groups' identities, exact memberships, inventory, read-only inference adapter,
    #    AND exact cross-version monthly & yearly performance amounts and attribution via public query entry.
    identities = reopened.list_strategy_group_identities(account="lx")
    assert len(identities) == 11
    assert {row["group_id"] for row in identities} == set(baseline["group_ids"])
    all_events = reopened.list_trade_events()
    all_lots = reopened.list_position_lots()
    for group_id in baseline["group_ids"]:
        membership = resolve_combo_group_membership(
            group_id=group_id,
            account="lx",
            trade_events=all_events,
            projected_position_lots=all_lots,
        )
        assert membership.fact["status"] == "exact"
        assert validate_combo_group_membership(membership.fact).status == "valid"

    from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events

    strategy_meta = lot_strategy_metadata_from_trade_events(all_events)
    lot_rows = []
    for row in all_lots:
        fields = dict(reopened.get_position_lot_fields(row["record_id"]) or {})
        ck = fields.get("contract_key") or {}
        meta = dict(strategy_meta.get(row["record_id"]) or {})
        lot_rows.append(
            {
                "record_id": row["record_id"],
                "account": ck.get("account"),
                "symbol": ck.get("underlying_symbol"),
                "option_type": ck.get("option_type"),
                "side": fields.get("position_side"),
                "contracts": fields.get("contracts_opened"),
                "contracts_open": fields.get("contracts_open"),
                "contracts_closed": fields.get("contracts_closed"),
                "expiration_ymd": ck.get("expiration_ymd"),
                **meta,
            }
        )
    inventory = build_option_group_inventory(lot_rows)
    assert len(inventory) == 11
    assert inventory == baseline["inventory"]

    # Monthly & yearly public performance queries must match v4.6.83 (854a4b123) byte-for-byte on amounts & attribution.
    current_monthly = _query_public_performance_report(
        reopened,
        payload={"config_key": "us", "account": "lx", "period": "month", "month": "2026-05", "include_rows": True},
        base_dir=tmp_path,
    )
    current_yearly = _query_public_performance_report(
        reopened,
        payload={"config_key": "us", "account": "lx", "period": "year", "year": 2026, "include_rows": True},
        base_dir=tmp_path,
    )
    assert current_monthly == baseline["monthly_report"]
    assert current_yearly == baseline["yearly_report"]
    # Verify concrete non-null amounts and all 11 groups' csp_lc attribution are genuinely present in the period reports.
    for report in (current_monthly, current_yearly):
        by_ccy = report["terminated_option_net_income"]["by_currency"]
        assert by_ccy["USD"]["status"] == "observed"
        assert by_ccy["HKD"]["status"] == "observed"
        assert by_ccy["USD"]["amount"] > 0
        assert by_ccy["HKD"]["amount"] > 0
        combo_rows = [row for row in report["rows"] if row.get("attribution_strategy") == "csp_lc"]
        # 9 closed NVDA pairs (18 closed legs) + 2 closed 9992.HK funding puts = 20 terminated combo rows across all 11 groups.
        assert len(combo_rows) == 20
        assert {row.get("strategy_group_id") for row in combo_rows} == set(baseline["group_ids"])
        assert all(row.get("terminated_option_net_income") is not None for row in combo_rows)
        assert all(row.get("status") == "observed" for row in combo_rows)

    class _WrappedRepo:
        def __init__(self, primary_repo: Any) -> None:
            self.primary_repo = primary_repo

    inferences = list_combo_pair_inferences(repo=_WrappedRepo(reopened), account="lx")
    assert len(inferences) == 1 and inferences[0]["status"] == "expired_unresolved"

    # 3. Verify 3 independent settlement paths (close / expire / exercise) on the open 9992.HK 2026-12-30 Long Call.
    target_lot_id = baseline["open_long_call_lot_ids"][0]
    target_fields = reopened.get_position_lot_fields(target_lot_id)
    assert target_fields is not None
    assert target_fields["contracts_open"] == 1

    # 3a. Close copy
    close_db = tmp_path / "settle_close.sqlite3"
    _copy_sqlite_db(base_db, close_db)
    close_repo = SQLiteOptionPositionsRepository(close_db, initialize=True)
    close_res = record_manual_position_close(
        close_repo,
        lot_id=target_lot_id,
        fields=close_repo.get_position_lot_fields(target_lot_id),
        contracts_to_close=1,
        close_price=5.5,
        close_reason="manual_take_profit",
        as_of_ms=BASE_MS + 900_000,
    )
    assert close_res.result.event_id
    closed_fields = close_repo.get_position_lot_fields(target_lot_id)
    assert closed_fields["contracts_open"] == 0
    assert closed_fields["status"] == "close"

    # 3b. Expire copy
    expire_db = tmp_path / "settle_expire.sqlite3"
    _copy_sqlite_db(base_db, expire_db)
    expire_repo = SQLiteOptionPositionsRepository(expire_db, initialize=True)
    expire_res = record_lifecycle_expire_close(
        expire_repo,
        broker="富途",
        account="lx",
        symbol="9992.HK",
        option_type="call",
        position_side="long",
        strike=float(target_fields["contract_key"]["strike"]),
        expiration_ymd="2026-12-30",
        contracts_to_close=1,
        event_time_ms=BASE_MS + 950_000,
        case_id="case-expire-9992",
        evidence_ids=["ev-expire-1"],
    )
    assert expire_res["writes"]
    expired_fields = expire_repo.get_position_lot_fields(target_lot_id)
    assert expired_fields["contracts_open"] == 0

    # 3c. Exercise copy (verifies assigned stock lineage is created cleanly)
    exercise_db = tmp_path / "settle_exercise.sqlite3"
    _copy_sqlite_db(base_db, exercise_db)
    exercise_repo = SQLiteOptionPositionsRepository(exercise_db, initialize=True)
    multiplier = int(target_fields.get("multiplier") or 200)
    exercise_res = record_manual_exercise(
        exercise_repo,
        lot_id=target_lot_id,
        broker="富途",
        account="lx",
        symbol="9992.HK",
        option_type="call",
        position_side="long",
        strike=float(target_fields["contract_key"]["strike"]),
        expiration_ymd="2026-12-30",
        contracts_to_close=1,
        stock_side="buy",
        stock_qty=multiplier,
        stock_price=float(target_fields["contract_key"]["strike"]),
        as_of_ms=BASE_MS + 990_000,
    )
    assert exercise_res["operations"]
    assert exercise_res["stock_settlement"]["shares"] == multiplier
    exercised_fields = exercise_repo.get_position_lot_fields(target_lot_id)
    assert exercised_fields["contracts_open"] == 0
    exercise_events = [
        ev for ev in exercise_repo.list_trade_events()
        if ev.get("event_type") == "exercise" and ev.get("target_lot_id") == target_lot_id
    ]
    assert len(exercise_events) == 1
    assert exercise_events[0]["raw_payload"]["stock_settlement"]["shares"] == multiplier
    from src.application.positions.assigned_stock_view import build_assigned_stock_view

    stock_view = build_assigned_stock_view(
        exercise_repo, broker="富途", account="lx", as_of_ms=BASE_MS + 995_000
    )
    assert any(
        row.get("symbol") == "9992.HK" and row.get("shares_remaining") == multiplier
        for row in stock_view["assigned_stock_lots"]
    )

    # 4. Pre-write rejection of new combo plans via ledger/api.py::write_trade_attribution_decision -> ZERO rows added!
    reject_db = tmp_path / "reject_combo_write.sqlite3"
    _copy_sqlite_db(base_db, reject_db)
    reject_repo = SQLiteOptionPositionsRepository(reject_db, initialize=True)
    counts_before = _table_counts(reject_db)
    for bad_plan in (
        {"action": "combo", "fact": {}, "patch": {}},
        {"action": "ordinary", "inference": {"inference_id": "new-inf"}, "fact": {}, "patch": {}},
        {"action": "ordinary", "candidate_id": "combo:combo_yield:lx:new", "fact": {}, "patch": {}},
        {
            "action": "ordinary",
            "fact": {},
            "patch": {"strategy": "combo_yield", "strategy_group_id": "combo_yield:lx:new"},
        },
        {
            "action": "ordinary",
            "fact": {},
            "patch": {"strategy": "ye"},
        },
    ):
        with pytest.raises(ValueError, match="combo_yield attribution write has been retired"):
            with reject_repo._writer_connection(begin_immediate=True) as conn:
                write_trade_attribution_decision(
                    reject_repo,
                    conn=conn,
                    account="lx",
                    request_id="req-combo-blocked",
                    actor="test",
                    input_hash="h" * 64,
                    plans=[bad_plan],
                    conflicts=[],
                    branch_generations={},
                    now_ms=BASE_MS + 1_000_000,
                    manual=True,
                )
    assert _table_counts(reject_db) == counts_before

    # Also verify BOTH preview & commit of manual open & manual adjust reject strategy=combo_yield, aliases, and combo_yield: group IDs.
    for bad_snapshot in (
        {"strategy": "combo_yield"},
        {"strategy": "ye"},
        {"strategy": "combo-yield"},
        {"strategy_group_id": "combo_yield:lx:new-pair", "leg_role": "funding_put"},
    ):
        open_kwargs = dict(
            broker="富途",
            account="lx",
            symbol="NVDA",
            option_type="put",
            side="short",
            contracts=1,
            currency="USD",
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-12-18",
            premium_per_share=2.5,
            strategy_snapshot=bad_snapshot,
        )
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            preview_manual_position_open(reject_repo, **open_kwargs)
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            record_manual_position_open(reject_repo, **open_kwargs)
    for bad_adjust_kwargs in (
        {"strategy": "combo_yield"},
        {"strategy": "ye"},
        {"strategy": "combo-yield"},
        {"strategy_group_id": "combo_yield:lx:new-pair"},
        {"strategy_snapshot": {"strategy": "ye"}},
    ):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            preview_manual_position_adjust(
                reject_repo,
                lot_id="lot-ord-1",
                contracts=None,
                strike=None,
                expiration_ymd=None,
                premium_per_share=None,
                opened_at_ms=None,
                **bad_adjust_kwargs,
            )
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            record_manual_position_adjust(
                reject_repo,
                lot_id="lot-ord-1",
                fields=reject_repo.get_position_lot_fields("lot-ord-1"),
                **bad_adjust_kwargs,
            )
    assert _table_counts(reject_db) == counts_before

    # 5. Ordinary attribution preview -> commit -> independent post-commit readback works cleanly on the same DB.
    us_cfg = {
        "market": "us",
        "accounts": ["lx"],
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    snapshot = read_trade_attribution_snapshot(reject_repo, account="lx", market="us")
    view = build_trade_attribution_view(
        snapshot, config=us_cfg, account="lx", market="us", now_ms=BASE_MS + 1_100_000
    )
    ord_row = next(r for r in view["rows"] if r["execution_key"] == baseline["ordinary_execution_key"])
    assert ord_row["evidence_complete"] is True
    assert not any(c.get("strategy") == "combo_yield" for c in ord_row["candidates"])
    assert "combo_confirmation_required" not in ord_row["reason_codes"]
    assert "combo_proposal_expired" not in ord_row["reason_codes"]

    preview = apply_trade_attribution(
        reject_repo,
        account="lx",
        market="us",
        config=us_cfg,
        execution_key=ord_row["execution_key"],
        candidate_id="ordinary",
        expected_input_hash=ord_row["input_hash"],
        request_id="req-ord-1",
        actor="test:operator",
        manual=True,
        apply_changes=False,
    )
    assert preview["write_applied"] is False
    assert _table_counts(reject_db) == counts_before

    committed = apply_trade_attribution(
        reject_repo,
        account="lx",
        market="us",
        config=us_cfg,
        execution_key=ord_row["execution_key"],
        candidate_id="ordinary",
        expected_input_hash=ord_row["input_hash"],
        request_id="req-ord-1",
        actor="test:operator",
        manual=True,
        apply_changes=True,
    )
    assert committed["write_applied"] is True
    assert committed["status"] == "ordinary"

    # Independently read back the committed ordinary attribution decision from the reopened DB.
    post_snap = read_trade_attribution_snapshot(reject_repo, account="lx", market="us")
    post_view = build_trade_attribution_view(
        post_snap, config=us_cfg, account="lx", market="us", now_ms=BASE_MS + 1_200_000
    )
    post_ord_row = next(r for r in post_view["rows"] if r["execution_key"] == baseline["ordinary_execution_key"])
    assert post_ord_row["status"] == "ordinary"

    # 6. Historical expired_unresolved inference row must NOT leak into current Daily Brief.
    brief_root = tmp_path / "brief_root"
    brief_db = brief_root / "output_shared" / "state" / "option_positions.sqlite3"
    _copy_sqlite_db(base_db, brief_db)
    SQLiteOptionPositionsRepository(brief_db, initialize=True)
    pending, err = _pending_attribution_for_brief(
        base=brief_root,
        config=us_cfg,
        account="lx",
        market="US",
        now_ms=BASE_MS + 1_100_000,
    )
    assert err is None
    for row in pending:
        assert "combo_proposal_expired" not in (row.get("reason_codes") or [])
        assert "combo_confirmation_required" not in (row.get("reason_codes") or [])
    brief_payload = {
        "account": "lx",
        "market": "US",
        "actionability": "actionable",
        "candidates": {"sell_put": [], "covered_call": []},
        "positions": [],
        "attribution_pending": pending,
        "funds": {},
        "data_gaps": [],
    }
    rendered = render_fixed_report(brief_payload)
    assert "组合提案已过期" not in rendered
    assert "重新核验确认" not in rendered


def _norm_combo_deal(
    *,
    deal_id: str,
    effect: str = "open",
    price: float = 2.0,
    contracts: int = 1,
    strike: float = 100.0,
    trade_time_ms: int = 1_750_000_000_000,
    raw_payload: dict[str, Any] | None = None,
):
    from src.application.trades.normalizer import NormalizedTradeDeal

    return NormalizedTradeDeal(
        broker="富途", futu_account_id="1001", internal_account="lx",
        deal_id=deal_id, order_id=f"ord-{deal_id}", symbol="NVDA",
        option_type="put", side="sell", position_effect=effect,
        contracts=contracts, price=price, strike=strike,
        multiplier=100, multiplier_source="cache",
        expiration_ymd="2026-06-19", currency="USD",
        trade_time_ms=trade_time_ms,
        raw_payload={"source_deal_id": deal_id, "futu_account_id": "1001", **(raw_payload or {})},
    )


def _seed_historical_combo_open(
    repo: SQLiteOptionPositionsRepository,
    *,
    deal_id: str,
    raw_payload: dict[str, Any],
    price: float = 2.0,
    trade_time_ms: int = 1_750_000_000_000,
) -> tuple[str, str]:
    from dataclasses import replace as dc_replace
    from domain.domain.ledger.events import lot_id_for_open_event
    from src.application.ledger.writer import _trade_event_from_normalized_deal, persist_trade_event_object

    base_event = _trade_event_from_normalized_deal(
        _norm_combo_deal(deal_id=deal_id, price=price, trade_time_ms=trade_time_ms, raw_payload=raw_payload)
    )
    event = dc_replace(base_event, raw_payload={**(base_event.raw_payload or {}), **raw_payload})
    persist_trade_event_object(repo, event)
    return event.event_id, str(event.lot_id or lot_id_for_open_event({"event_id": event.event_id}))


def test_r2_1_and_r3_1_normalized_adjust_rejects_retired_combo_and_preserves_historical_replay(tmp_path: Path) -> None:
    from src.application.ledger.writer import (
        _trade_event_from_normalized_deal,
        persist_normalized_trade_events_atomically,
        persist_trade_event,
        persist_trade_event_object,
    )

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    lot_id = persist_trade_event(repo, _norm_combo_deal(deal_id="open-1")).lot_id
    assert lot_id
    events_before = list(repo.list_trade_events())

    for idx, raw in enumerate((
        {"target_lot_id": lot_id, "patch": {"strategy": "combo_yield"}},
        {"target_lot_id": lot_id, "patch": {"strategy_group_id": "combo_yield:lx:g1"}},
        {"target_lot_id": lot_id, "patch": {"leg_role": "funding_put"}},
        {"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "income_upside_enhancement"}},
        {"target_lot_id": lot_id, "patch": {"strategy_snapshot": {"yield_enhancement_mode": "csp_lc"}}},
        {"target_lot_id": lot_id, "attribution_decision": {"target_strategy": "combo_yield", "members": [{"after": {"strategy": "combo_yield"}}]}},
    )):
        adj = _norm_combo_deal(deal_id=f"adj-bad-{idx}", effect="adjust", price=0.0, contracts=0, raw_payload=raw)
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_trade_event(repo, adj)
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [adj])
    assert repo.list_trade_events() == events_before

    hist_adj = _norm_combo_deal(
        deal_id="adj-hist-1", effect="adjust", price=0.0, contracts=0,
        trade_time_ms=1_750_000_000_100,
        raw_payload={"target_lot_id": lot_id, "patch": {"strategy": "combo_yield", "yield_enhancement_mode": "csp_lc"}},
    )
    persist_trade_event_object(repo, _trade_event_from_normalized_deal(hist_adj))
    assert persist_trade_event(repo, hist_adj).created is False


def test_r2_2_r2_3_r3_3_r4_4_historical_combo_open_replay_and_conflict_rules(tmp_path: Path) -> None:
    from src.application.ledger.writer import persist_trade_event

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    hist_raw = {
        "strategy": "combo_yield",
        "strategy_group_id": "G-OLD",
        "leg_role": "funding_put",
        "strategy_snapshot": {"pair_intent_id": "pair-A"},
        "fee_amount": 1.25,
    }
    _seed_historical_combo_open(repo, deal_id="hist-open-1", raw_payload=hist_raw)
    assert persist_trade_event(repo, _norm_combo_deal(deal_id="hist-open-1", raw_payload=hist_raw)).created is False
    assert persist_trade_event(repo, _norm_combo_deal(deal_id="hist-open-1", raw_payload={"fee_amount": 1.25})).created is False

    for conflicting_raw in (
        {**hist_raw, "strategy_group_id": "G-NEW"},
        {**hist_raw, "strategy_snapshot": {"pair_intent_id": "pair-B"}},
        {**hist_raw, "fee_amount": 9.99},
    ):
        with pytest.raises(ValueError, match="trade event conflict|fee"):
            persist_trade_event(repo, _norm_combo_deal(deal_id="hist-open-1", raw_payload=conflicting_raw))

    _seed_historical_combo_open(
        repo, deal_id="hist-csp-lc", trade_time_ms=1_750_000_001_000,
        raw_payload={"strategy": "csp_lc", "strategy_group_id": "G-CSP"},
    )
    assert persist_trade_event(
        repo, _norm_combo_deal(deal_id="hist-csp-lc", trade_time_ms=1_750_000_001_000, raw_payload={"strategy": "sp_lc", "strategy_group_id": "G-CSP"})
    ).created is False
    with pytest.raises(ValueError, match="trade event conflict"):
        persist_trade_event(
            repo, _norm_combo_deal(deal_id="hist-csp-lc", trade_time_ms=1_750_000_001_000, raw_payload={"strategy": "cc_lp", "strategy_group_id": "G-CSP"})
        )


def test_r6_6_r7_5_historical_combo_forbids_rebind_and_allows_explicit_clear(tmp_path: Path) -> None:
    from src.application.ledger.writer import persist_trade_event

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    _event_id, lot_id = _seed_historical_combo_open(
        repo,
        deal_id="hist-rebind-1",
        raw_payload={
            "strategy": "combo_yield",
            "strategy_group_id": "G-OLD",
            "leg_role": "funding_put",
            "strategy_snapshot": {"strategy": "combo_yield", "strategy_group_id": "G-OLD", "pair_intent_id": "pair-A"},
        },
    )
    events_before = list(repo.list_trade_events())

    for bad_manual in ({"strategy_group_id": "G-NEW"}, {"strategy_snapshot": {"pair_intent_id": "pair-B"}}):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            preview_manual_position_adjust(
                repo, lot_id=lot_id, contracts=None, strike=None, expiration_ymd=None,
                premium_per_share=None, opened_at_ms=None, **bad_manual,
            )
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            record_manual_position_adjust(repo, lot_id=lot_id, **bad_manual)
    for idx, patch in enumerate(({"strategy_group_id": "G-NEW"}, {"strategy_snapshot": {"pair_intent_id": "pair-B"}})):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_trade_event(
                repo,
                _norm_combo_deal(
                    deal_id=f"norm-rebind-{idx}", effect="adjust", price=0.0, contracts=0,
                    trade_time_ms=1_750_000_002_000 + idx, raw_payload={"target_lot_id": lot_id, "patch": patch},
                ),
            )
    assert repo.list_trade_events() == events_before

    assert record_manual_position_adjust(repo, lot_id=lot_id, strategy_group_id="G-OLD").result.created is True
    assert persist_trade_event(
        repo,
        _norm_combo_deal(
            deal_id="norm-clear-group", effect="adjust", price=0.0, contracts=0,
            trade_time_ms=1_750_000_003_000,
            raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": ""}},
        ),
    ).created is True


def test_r4_3_normalized_sequential_and_800_row_ledger_o_n_performance(tmp_path: Path) -> None:
    import time
    from domain.domain.ledger import ContractKey, TradeEvent
    from domain.domain.ledger.events import lot_id_for_open_event
    from src.application.ledger import api
    from src.application.ledger.writer import persist_normalized_trade_events_atomically, persist_trade_event

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    lot_id = persist_trade_event(repo, _norm_combo_deal(deal_id="seq-open")).lot_id
    assert lot_id
    before = list(repo.list_trade_events())

    with pytest.raises(ValueError, match="combo_yield has been retired"):
        persist_normalized_trade_events_atomically(
            repo,
            [
                _norm_combo_deal(deal_id="seq-1", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_010,
                                 raw_payload={"target_lot_id": lot_id, "patch": {"leg_role": "sell_put"}}),
                _norm_combo_deal(deal_id="seq-2", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_020,
                                 raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": "G-TEMP"}}),
                _norm_combo_deal(deal_id="seq-3", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_030,
                                 raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": ""}}),
            ],
        )
    assert repo.list_trade_events() == before

    base_ts = 1_750_000_100_000
    for i in range(800):
        repo.upsert_trade_event(
            TradeEvent(
                event_id=f"bulk-open-{i}", event_type="open", event_time_ms=base_ts + i,
                contract_key=ContractKey.from_values(
                    broker="富途", account="lx", underlying_symbol="NVDA",
                    option_type="put", strike=90.0 + (i % 20), expiration_ymd="2026-06-19",
                ),
                contracts=1, price=1.5, currency="USD", source="synthetic", multiplier=100,
                lot_id=lot_id_for_open_event({"event_id": f"bulk-open-{i}"}),
                raw_payload={"source_type": "synthetic", "side": "sell"},
            )
        )
    api.refresh_position_lot_projection(repo)

    t0 = time.perf_counter()
    assert record_manual_position_adjust(repo, lot_id=lot_id, premium_per_share=2.1).result.created is True
    assert time.perf_counter() - t0 < 3.0
