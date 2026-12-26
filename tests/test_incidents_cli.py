"""Integration and adversarial tests for `./om incidents list` (S1-S6, redaction, zero-write, readbacks)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shlex
import sqlite3
from typing import Any

import pytest

from domain.domain.incidents import (
    EMPTY_BASELINE_CURSOR,
    EVENT_ALLOWED_KEYS,
    INCIDENT_SCHEMA_VERSION,
    is_valid_event_keys,
)
from src.application.config_yaml_init import init_yaml_config
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.quality.model import (
    POLICY_VERSION,
    SCHEMA_VERSION as QUALITY_SCHEMA_VERSION,
    check_result,
    dataset_status,
    summarize,
)
from src.interfaces.cli import main as cli_main

REPO = Path(__file__).resolve().parents[1]


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _snapshot_tree(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def _run_cli(
    argv: list[str],
    *,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    rc = cli_main.main(["--no-local-env-file", *argv])
    out = capsys.readouterr().out
    return rc, json.loads(out)


def _build_quality_payload(
    *,
    observed_at_utc: str,
    runtime_checks: list[dict[str, Any]] | None = None,
    datasets: list[dict[str, Any]] | None = None,
    instance_id: str = "om-prod-us",
) -> dict[str, Any]:
    r_checks = list(runtime_checks or [])
    d_list = list(datasets or [])
    runtime_status = "unhealthy" if any(c.get("status") == "fail" for c in r_checks) else "healthy"
    payload: dict[str, Any] = {
        "schema_version": QUALITY_SCHEMA_VERSION,
        "producer": {
            "service": "options-monitor",
            "producer_version": "4.6.114",
            "policy_version": POLICY_VERSION,
            "instance_id": instance_id,
        },
        "observed_at_utc": observed_at_utc,
        "runtime": {
            "status": runtime_status,
            "as_of_utc": observed_at_utc,
            "checks": r_checks,
        },
        "datasets": d_list,
        "incidents": [],
    }
    payload["summary"] = summarize(payload)
    return payload


def _create_trade_inbox_db(
    path: Path,
    *,
    wal_mode: bool = False,
    include_result_json: bool = True,
    rows: list[tuple[Any, ...]] = (),
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        cols = (
            "inbox_id TEXT PRIMARY KEY, source TEXT NOT NULL, status TEXT NOT NULL, "
            "attempt_count INTEGER NOT NULL DEFAULT 0, received_at_ms INTEGER NOT NULL, "
            "updated_at_ms INTEGER NOT NULL, last_error TEXT"
        )
        if include_result_json:
            cols += ", result_json TEXT"
        conn.execute(f"CREATE TABLE trade_inbox ({cols})")
        if rows:
            placeholders = ",".join("?" for _ in rows[0])
            conn.executemany(f"INSERT INTO trade_inbox VALUES ({placeholders})", rows)
        conn.commit()
    finally:
        conn.close()


def test_missing_runtime_root_is_strictly_zero_write_and_returns_baseline_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_root = tmp_path / "does_not_exist"
    rc, envelope = _run_cli(
        ["--runtime-root", str(missing_root), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc == 0
    assert envelope["ok"] is True
    assert envelope["tool_name"] == "incidents.list"
    data = envelope["data"]
    assert data["schema_version"] == INCIDENT_SCHEMA_VERSION
    assert data["product"] == "om"
    assert data["read_only"] is True
    assert data["since"] is None
    assert data["next_cursor"] == EMPTY_BASELINE_CURSOR
    assert data["has_more"] is False
    assert data["count"] == 0
    assert data["incidents"] == []
    assert not missing_root.exists()


def test_s1_system_alerts_anti_spam_recovery_and_zero_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_json(rt / "config.us.json", {})
    alerts_path = state_dir / "system_alerts.json"

    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:00:00+00:00",
                "first_error_at": "2026-12-24T00:59:00+00:00",
                "last_attempt_at": "2026-12-24T01:00:00+00:00",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
            },
            "k2": {
                "status": "recovered",
                "reserved_at": "2026-12-24T00:10:00+00:00",
                "recovered_at": "2026-12-24T00:20:00+00:00",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_TIMEOUT",
                "stage": "timeout",
            },
            "k3": {
                "status": "retired",
                "reserved_at": "2026-12-24T00:05:00+00:00",
                "unit": "options-monitor-root-disk",
                "market": "host",
                "account": "system",
                "failure_code": "ROOT_DISK_USAGE_85",
                "stage": "disk_capacity",
            },
        },
    )

    before = _snapshot_tree(rt)
    rc1, env1 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1 == 0
    assert _snapshot_tree(rt) == before
    assert not (state_dir / "system_alerts.lock").exists()

    incidents1 = env1["data"]["incidents"]
    assert len(incidents1) == 1
    ev = incidents1[0]
    assert is_valid_event_keys(ev)
    assert ev["error_code"] == "TICK_EXEC_FAILED"
    assert ev["severity"] == "high"
    assert ev["account"] == "lx"
    assert ev["occurred_at"] == "2026-12-24T01:00:00.000000Z"
    assert ev["first_seen_at"] == "2026-12-24T00:59:00.000000Z"
    assert ev["suggested_readback_cmd"] == "./om status --config-key us --json"
    cursor1 = env1["data"]["next_cursor"]

    # Simulate 600s silence-window retry bumping ONLY last_attempt_at while reserved_at stays fixed.
    alerts = json.loads(alerts_path.read_text(encoding="utf-8"))
    alerts["k1"]["last_attempt_at"] = "2026-12-24T01:20:00+00:00"
    _write_json(alerts_path, alerts)

    rc2, env2 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cursor1, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2 == 0
    assert env2["data"]["incidents"] == []
    assert env2["data"]["next_cursor"] == cursor1

    # Simulate a brand-new episode after recovery (new reserved_at).
    alerts["k1"]["reserved_at"] = "2026-12-24T03:00:00+00:00"
    alerts["k1"]["first_error_at"] = "2026-12-24T03:00:00+00:00"
    _write_json(alerts_path, alerts)

    rc3, env3 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cursor1, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc3 == 0
    assert len(env3["data"]["incidents"]) == 1
    assert env3["data"]["incidents"][0]["occurred_at"] == "2026-12-24T03:00:00.000000Z"


def test_p1_1_opend_family_promotion_and_s1_s3_deduplication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_json(rt / "config.us.json", {})

    # Case 1: S1 family OPEND_LOGIN_ACTION_REQUIRED with specific opend_login_state promotes and suppresses S3.
    _write_json(
        state_dir / "system_alerts.json",
        {
            "opend_auth": {
                "status": "failed",
                "reserved_at": "2026-12-24T02:00:00Z",
                "first_error_at": "2026-12-24T02:00:00Z",
                "unit": "OpenD",
                "market": "all",
                "account": "all",
                "failure_code": "OPEND_LOGIN_ACTION_REQUIRED",
                "stage": "watchdog",
                "opend_login_state": "OPEND_NEEDS_PHONE_VERIFY",
            },
            "opend_port": {
                "status": "failed",
                "reserved_at": "2026-12-24T02:05:00Z",
                "first_error_at": "2026-12-24T02:05:00Z",
                "unit": "OpenD",
                "market": "all",
                "account": "all",
                "failure_code": "OPEND_UNHEALTHY",
                "stage": "watchdog",
                "opend_login_state": "OPEND_PORT_CLOSED",
            },
        },
    )
    _write_json(
        state_dir / "opend_phone_verify_pending.json",
        {
            "pending": True,
            "detected_at_utc": "2026-12-24T02:01:00Z",
            "detail": "raw secret phone detail must never leak",
        },
    )

    rc, env = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc == 0
    by_code = {item["error_code"]: item for item in env["data"]["incidents"]}
    assert set(by_code.keys()) == {"OPEND_NEEDS_PHONE_VERIFY", "OPEND_PORT_CLOSED"}
    assert by_code["OPEND_NEEDS_PHONE_VERIFY"]["severity"] == "critical"
    assert by_code["OPEND_PORT_CLOSED"]["severity"] == "high"
    assert "raw secret phone detail" not in json.dumps(env)

    # Case 2: Family code with opend_login_state="unknown" preserves family severity & still suppresses S3.
    _write_json(
        state_dir / "system_alerts.json",
        {
            "opend_auth": {
                "status": "failed",
                "reserved_at": "2026-12-24T02:00:00Z",
                "unit": "OpenD",
                "market": "all",
                "account": "all",
                "failure_code": "OPEND_LOGIN_ACTION_REQUIRED",
                "stage": "watchdog",
                "opend_login_state": "unknown",
            },
            "opend_unhealthy": {
                "status": "failed",
                "reserved_at": "2026-12-24T02:05:00Z",
                "unit": "OpenD",
                "market": "all",
                "account": "all",
                "failure_code": "OPEND_UNHEALTHY",
                "stage": "watchdog",
                "opend_login_state": "unknown",
            },
        },
    )
    rc2, env2 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc2 == 0
    by_code2 = {item["error_code"]: item for item in env2["data"]["incidents"]}
    assert set(by_code2.keys()) == {"OPEND_LOGIN_ACTION_REQUIRED", "OPEND_UNHEALTHY"}
    assert by_code2["OPEND_LOGIN_ACTION_REQUIRED"]["severity"] == "critical"
    assert by_code2["OPEND_UNHEALTHY"]["severity"] == "high"

    # Case 3: Standalone S3 (without S1) emits critical OPEND_NEEDS_PHONE_VERIFY without detail.
    (state_dir / "system_alerts.json").unlink()
    rc3, env3 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc3 == 0
    assert len(env3["data"]["incidents"]) == 1
    assert env3["data"]["incidents"][0]["error_code"] == "OPEND_NEEDS_PHONE_VERIFY"
    assert env3["data"]["incidents"][0]["severity"] == "critical"
    assert "raw secret phone detail" not in json.dumps(env3)


def test_p1_5_s2_tick_cron_error_code_dedup_accounts_and_day_anchoring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_json(rt / "config.us.json", {})
    _write_json(rt / "config.hk.json", {})

    # S1 covers us TICK_EXEC_FAILED; S2 has status="evidence_incomplete" with same error_code="TICK_EXEC_FAILED" -> must dedup!
    _write_json(
        state_dir / "system_alerts.json",
        {
            "us_tick": {
                "status": "failed",
                "reserved_at": "2026-12-24T04:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
            }
        },
    )
    _write_json(
        state_dir / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "evidence_incomplete",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "event_at_utc": "2026-12-24T04:15:00Z",
        },
    )
    # HK fails with 2 accounts (no S1) -> account must be None, anchored to utc_day_start.
    hk_path = _write_json(
        state_dir / "current" / "tick_cron_last_result.hk.current.json",
        {
            "status": "failed",
            "market": "hk",
            "accounts": ["lx", "sy"],
            "error_code": "TICK_TIMEOUT",
            "stage": "timeout",
            "event_at_utc": "2026-12-24T05:00:00Z",
        },
    )

    rc1, env1 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1 == 0
    items1 = env1["data"]["incidents"]
    assert len(items1) == 2
    by_code = {item["error_code"]: item for item in items1}
    assert by_code["TICK_EXEC_FAILED"]["source"] == "system_alerts"
    assert by_code["TICK_TIMEOUT"]["source"] == "tick_cron"
    assert by_code["TICK_TIMEOUT"]["account"] is None
    assert by_code["TICK_TIMEOUT"]["occurred_at"] == "2026-12-24T00:00:00.000000Z"

    # Rewriting HK tick_cron 15 minutes later same day must NOT re-emit past cursor.
    _write_json(
        hk_path,
        {
            "status": "failed",
            "market": "hk",
            "accounts": ["lx", "sy"],
            "error_code": "TICK_TIMEOUT",
            "stage": "timeout",
            "event_at_utc": "2026-12-24T05:15:00Z",
        },
    )
    rc2, env2 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env1["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2 == 0
    assert env2["data"]["incidents"] == []

    # Single-account S2 assigns account cleanly; status="ok" excluded.
    _write_json(
        hk_path,
        {
            "status": "failed",
            "market": "hk",
            "accounts": ["sy"],
            "error_code": "TICK_PREFLIGHT_FAILED",
            "stage": "preflight",
            "event_at_utc": "2026-12-25T01:00:00Z",
        },
    )
    rc3, env3 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--config-key", "hk", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc3 == 0
    assert [i["error_code"] for i in env3["data"]["incidents"]] == ["TICK_PREFLIGHT_FAILED"]
    assert env3["data"]["incidents"][0]["account"] == "sy"


def test_p1_2_and_p1_3_s4_quality_real_codes_anti_spam_exclusions_and_hot_path_cutover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    q_dir = rt / "output_shared" / "state" / "quality"
    _write_json(rt / "config.us.json", {})

    t_obs1 = "2026-12-24T09:00:00Z"
    t_obs2 = "2026-12-24T09:15:00Z"

    def _make_status(obs: str, *, run_id: str, led_pass_reason: str = "LEDGER_CURRENT_PROJECTION_TRUSTED") -> dict[str, Any]:
        return _build_quality_payload(
            observed_at_utc=obs,
            runtime_checks=[
                check_result(check_id="RT-OM-001", status="fail", scope={"source": "service-profile"}, observed_at_utc=obs, reason_code="OM_SERVICE_INACTIVE", message="inactive"),
                check_result(check_id="RT-OM-002", status="fail", scope={"account": "lx", "source": "trade-intake"}, observed_at_utc=obs, reason_code="LISTENER_HEARTBEAT_STALE", message="stale"),
                check_result(check_id="RT-OM-003", status="unknown", scope={"source": "service-profile"}, observed_at_utc=obs, reason_code="TIMER_STATUS_UNAVAILABLE", message="unknown"),
                check_result(check_id="RT-OM-004", status="unknown", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code="OPEND_AUTHORITATIVE_QUERY_FAILED", message="unknown"),
            ],
            datasets=[
                # Persistent divergence: must anchor to first_seen_at_utc, NOT observed_at_utc.
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-POS-002", status="fail", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code="POSITION_DIVERGENCE_PERSISTENT", message="div"),
                    ],
                    extensions={"convergence": {"first_seen_at_utc": "2026-12-23T15:30:00Z", "mismatch_count": 1}},
                ),
                # Contract terms drift: first_seen_at_utc gets overwritten every refresh -> must anchor to utc_day_start!
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "sy", "market": "us"},
                    status="untrusted",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-POS-002", status="fail", scope={"account": "sy", "market": "us"}, observed_at_utc=obs, reason_code="POSITION_CONTRACT_TERMS_DRIFT", message="drift"),
                    ],
                    extensions={"convergence": {"kind": "contract_terms_drift", "first_seen_at_utc": obs}},
                ),
                # Explicit unknown exemption: POSITION_IDENTITY_INCOMPLETE must be included!
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "qa", "market": "us"},
                    status="unavailable",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-POS-002", status="unknown", scope={"account": "qa", "market": "us"}, observed_at_utc=obs, reason_code="POSITION_IDENTITY_INCOMPLETE", message="incomplete"),
                    ],
                ),
                # Transient divergence + grace warnings + excluded checks must NOT appear.
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "tr", "market": "us"},
                    status="partial",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-POS-002", status="warn", scope={"account": "tr", "market": "us"}, observed_at_utc=obs, reason_code="POSITION_DIVERGENCE_TRANSIENT", message="transient"),
                    ],
                ),
                dataset_status(
                    dataset_id="om.lifecycle_summary",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-LCY-CURRENT-001", status="fail", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code="CURRENT_LIFECYCLE_QUALITY_BLOCKED", message="blocked"),
                        check_result(check_id="OM-LCY-SHADOW-001", status="fail", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code="CURRENT_DECISION_QUALITY_MISMATCH", message="shadow"),
                        check_result(check_id="OM-LCY-003", status="fail", severity="warning", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code="LEGACY_EVIDENCE_GAP", message="legacy"),
                        check_result(check_id="DQ-OM-SCAN-001", status="fail", severity="warning", scope={"account": "lx", "market": "us", "run_id": run_id}, observed_at_utc=obs, reason_code="SCAN_UNAVAILABLE_RATE_CRITICAL", message="scan"),
                    ],
                ),
                # Hot-path OM-LED-001 pass (must NOT suppress integrity_status.v1.json full replay failure!).
                dataset_status(
                    dataset_id="om.ledger_projection",
                    scope={"account": "lx", "market": "us"},
                    status="trusted",
                    as_of_utc=obs,
                    checks=[
                        check_result(check_id="OM-LED-001", status="pass", scope={"account": "lx", "market": "us"}, observed_at_utc=obs, reason_code=led_pass_reason, message="ok"),
                    ],
                ),
            ],
        )

    # Older integrity_status.v1.json reports full-replay LEDGER_REPLAY_MISMATCH.
    integrity_payload = _build_quality_payload(
        observed_at_utc="2026-12-24T08:00:00Z",
        datasets=[
            dataset_status(
                dataset_id="om.ledger_projection",
                scope={"account": "lx", "market": "us"},
                status="untrusted",
                as_of_utc="2026-12-24T08:00:00Z",
                checks=[
                    check_result(check_id="OM-LED-001", status="fail", scope={"account": "lx", "market": "us"}, observed_at_utc="2026-12-24T08:00:00Z", reason_code="LEDGER_REPLAY_MISMATCH", message="mismatch"),
                ],
            )
        ],
    )
    _write_json(q_dir / "integrity_status.v1.json", integrity_payload)
    _write_json(q_dir / "status.v1.json", _make_status(t_obs1, run_id="run-1"))

    # Delivery meta signals in S1 must NOT suppress RT-OM-002.
    _write_json(
        rt / "output_shared" / "state" / "system_alerts.json",
        {
            "rcpt": {
                "status": "failed",
                "reserved_at": "2026-12-24T08:30:00Z",
                "unit": "options-monitor-trade-intake-lx.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
            }
        },
    )

    rc1, env1 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1 == 0
    assert env1["data"]["instance"] == "om-prod-us"
    by_code = {item["error_code"]: item for item in env1["data"]["incidents"]}
    expected_codes = {
        "OM_SERVICE_INACTIVE",
        "LISTENER_HEARTBEAT_STALE",
        "POSITION_DIVERGENCE_PERSISTENT",
        "POSITION_CONTRACT_TERMS_DRIFT",
        "POSITION_IDENTITY_INCOMPLETE",
        "CURRENT_LIFECYCLE_QUALITY_BLOCKED",
        "SCAN_UNAVAILABLE_RATE_CRITICAL",
        "LEDGER_REPLAY_MISMATCH",
        "TRADE_RECEIPT_UNCONFIRMED",
    }
    assert set(by_code.keys()) == expected_codes
    assert by_code["POSITION_DIVERGENCE_PERSISTENT"]["occurred_at"] == "2026-12-23T15:30:00.000000Z"
    assert by_code["POSITION_CONTRACT_TERMS_DRIFT"]["occurred_at"] == "2026-12-24T00:00:00.000000Z"
    assert by_code["POSITION_IDENTITY_INCOMPLETE"]["severity"] == "high"
    assert by_code["CURRENT_LIFECYCLE_QUALITY_BLOCKED"]["severity"] == "high"
    assert by_code["SCAN_UNAVAILABLE_RATE_CRITICAL"]["severity"] == "medium"
    assert by_code["LEDGER_REPLAY_MISMATCH"]["severity"] == "critical"
    scan_fp1 = by_code["SCAN_UNAVAILABLE_RATE_CRITICAL"]["fingerprint"]

    # 15 minutes later same UTC day + different scan run_id -> zero new incidents past cursor, same scan fingerprint!
    _write_json(q_dir / "status.v1.json", _make_status(t_obs2, run_id="run-2"))
    rc2, env2 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env1["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2 == 0
    assert env2["data"]["incidents"] == []

    # Full list confirms scan fingerprint did not change with run_id.
    rc2_full, env2_full = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc2_full == 0
    scan_fp2 = {i["error_code"]: i["fingerprint"] for i in env2_full["data"]["incidents"]}["SCAN_UNAVAILABLE_RATE_CRITICAL"]
    assert scan_fp2 == scan_fp1

    # When status.v1.json reports full-replay LEDGER_REPLAY_MATCHED, older integrity OM-LED-001 IS suppressed.
    _write_json(q_dir / "status.v1.json", _make_status(t_obs2, run_id="run-2", led_pass_reason="LEDGER_REPLAY_MATCHED"))
    rc3, env3 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc3 == 0
    assert "LEDGER_REPLAY_MISMATCH" not in {i["error_code"] for i in env3["data"]["incidents"]}


def test_p1_4_s6_sqlite_wal_readonly_dir_busy_corrupt_and_legacy_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_json(rt / "config.us.json", {})
    ledger_db = state_dir / "option_positions.sqlite3"
    inbox_db = state_dir / "option_positions.sqlite3.trade_intake_inbox.sqlite3"

    # Create WAL-mode ledger & inbox DBs and close cleanly (removing -wal/-shm to trigger mode=ro SELECT failure!).
    conn = sqlite3.connect(str(ledger_db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    t_first_ms = int(datetime(2026, 12, 24, 6, 0, 0, tzinfo=UTC).timestamp() * 1000)
    t_last_ms = int(datetime(2026, 12, 24, 6, 30, 0, tzinfo=UTC).timestamp() * 1000)
    _create_trade_inbox_db(
        inbox_db,
        wal_mode=True,
        include_result_json=True,
        rows=[
            ("i1", "push", "identity_needs_review", 1, t_first_ms, t_last_ms, "raw secret err", None),
            ("i2", "backfill", "conflict", 1, t_first_ms, t_last_ms, "raw conflict err", None),
            ("i3", "push", "pending", 20, t_first_ms, t_last_ms, "exhausted", None),
            ("i4", "push", "handled", 22, t_first_ms, t_last_ms, "manual", json.dumps({"receipt_kind": "manual_required"})),
            # Malformed JSON row must not crash json_extract!
            ("i5", "push", "handled", 22, t_first_ms, t_last_ms, "bad-json", "{malformed-json"),
            # Transient pending (< 20 attempts) and normal handled must be excluded!
            ("i6", "push", "pending", 3, t_first_ms, t_last_ms, "retryable", None),
            ("i7", "push", "handled", 1, t_first_ms, t_last_ms, None, json.dumps({"receipt_kind": "recorded"})),
            # Dirty source must be normalized to "other".
            ("i8", "futu:99887766", "conflict", 1, t_first_ms, t_last_ms, "dirty", None),
        ],
    )
    for sidecar in (
        Path(f"{ledger_db}-wal"),
        Path(f"{ledger_db}-shm"),
        Path(f"{inbox_db}-wal"),
        Path(f"{inbox_db}-shm"),
    ):
        if sidecar.exists():
            sidecar.unlink()

    # Lock state_dir to 0o555 read-only and verify WAL fallback + zero files created!
    before = _snapshot_tree(rt)
    os.chmod(state_dir, 0o555)
    try:
        rc, env = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
        assert rc == 0
        assert _snapshot_tree(rt) == before
    finally:
        os.chmod(state_dir, 0o755)

    items = env["data"]["incidents"]
    by_key = {(i["error_code"], i["summary"]): i for i in items}
    assert any(code == "TRADE_INBOX_IDENTITY_NEEDS_REVIEW" for code, _ in by_key)
    assert any(code == "TRADE_INBOX_CONFLICT" and "(source backfill)" in s for code, s in by_key)
    assert any(code == "TRADE_INBOX_CONFLICT" and "(source other)" in s for code, s in by_key)
    exhausted = [i for i in items if i["error_code"] == "TRADE_INBOX_RETRY_EXHAUSTED"]
    assert len(exhausted) == 1
    assert exhausted[0]["occurrence_count"] == 2  # i3 + i4 (i5 malformed ignored, i6 <20 excluded)
    assert "99887766" not in json.dumps(env)
    assert "raw secret err" not in json.dumps(env)

    # Legacy schema without result_json column works cleanly.
    legacy_inbox = tmp_path / "legacy.sqlite3.trade_intake_inbox.sqlite3"
    _create_trade_inbox_db(
        legacy_inbox,
        include_result_json=False,
        rows=[("l1", "file", "pending", 20, t_first_ms, t_last_ms, "old")],
    )
    rc_leg, env_leg = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--db", str(tmp_path / "legacy.sqlite3"), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_leg == 0
    assert any(i["error_code"] == "TRADE_INBOX_RETRY_EXHAUSTED" for i in env_leg["data"]["incidents"])

    # Corrupt DBs emit LEDGER_DB_UNREADABLE & TRADE_INBOX_DB_UNREADABLE anchored to file_mtime.
    corrupt_rt = tmp_path / "corrupt_rt"
    c_state = corrupt_rt / "output_shared" / "state"
    c_state.mkdir(parents=True)
    (c_state / "option_positions.sqlite3").write_bytes(b"not a valid sqlite file header")
    (c_state / "option_positions.sqlite3.trade_intake_inbox.sqlite3").write_bytes(b"garbage bytes")
    rc_cor, env_cor = _run_cli(
        ["--runtime-root", str(corrupt_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_cor == 0
    cor_codes = {i["error_code"] for i in env_cor["data"]["incidents"]}
    assert cor_codes == {"LEDGER_DB_UNREADABLE", "TRADE_INBOX_DB_UNREADABLE"}
    assert str(corrupt_rt) not in json.dumps(env_cor)

    # Simulated transient SQLite busy/locked must NOT emit *_UNREADABLE (only non-blocking warning).
    from src.application import incidents as incidents_mod

    orig_connect = incidents_mod.sqlite3.connect

    def _busy_connect(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(incidents_mod.sqlite3, "connect", _busy_connect)
    try:
        rc_busy, env_busy = _run_cli(
            ["--runtime-root", str(corrupt_rt), "incidents", "list", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc_busy == 0
        assert env_busy["data"]["incidents"] == []
        assert "sqlite_read_busy:ledger" in env_busy["warnings"]
        assert "sqlite_read_busy:trade_inbox" in env_busy["warnings"]
    finally:
        monkeypatch.setattr(incidents_mod.sqlite3, "connect", orig_connect)


def test_p0_2_real_offline_execution_of_all_suggested_readback_cmds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inst = tmp_path / "inst"
    inst.mkdir()
    source = inst / "config.yaml"
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=inst,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    SQLiteOptionPositionsRepository(inst / "output_shared" / "state" / "option_positions.sqlite3")
    state_dir = inst / "output_shared" / "state"

    _write_json(
        state_dir / "system_alerts.json",
        {
            "a1": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
            },
            "a2": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:01:00Z",
                "unit": "options-monitor-worker.service",
                "market": "all",
                "account": "all",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
            },
            "a3": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:02:00Z",
                "unit": "options-monitor-trade-intake-lx.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
            },
            "a4": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:03:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "NOTIFICATION_DELIVERY_UNCONFIRMED",
                "stage": "delivery",
            },
        },
    )
    _write_json(
        state_dir / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-24T01:05:00Z",
            datasets=[
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-24T01:05:00Z",
                    checks=[
                        check_result(
                            check_id="OM-POS-002",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-24T01:05:00Z",
                            reason_code="POSITION_DIVERGENCE_PERSISTENT",
                            message="div",
                        )
                    ],
                    extensions={"convergence": {"first_seen_at_utc": "2026-12-24T00:10:00Z"}},
                )
            ],
        ),
    )
    _write_json(
        state_dir / "option_positions" / "current" / "projection_verify.latest.json",
        {"ok": False, "generated_at_utc": "2026-12-24T01:06:00Z"},
    )

    rc, env = _run_cli(
        ["--runtime-root", str(inst), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc == 0
    cmds = sorted({item["suggested_readback_cmd"] for item in env["data"]["incidents"]})
    assert cmds

    # Execute every single generated suggested_readback_cmd offline against inst!
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst))
    for cmd in cmds:
        tokens = shlex.split(cmd)
        assert tokens[0] == "./om"
        rb_rc, rb_payload = _run_cli(
            ["--runtime-root", str(inst), *tokens[1:]],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        err_code = (rb_payload.get("error") or {}).get("code") if isinstance(rb_payload, dict) else None
        assert err_code not in {"CONFIG_ERROR", "INPUT_ERROR", "UNKNOWN_COMMAND"}, (
            f"readback failed: {cmd} -> rc={rb_rc} payload={rb_payload}"
        )

    # Without any config.*.json, global alerts fall back to `./om quality status --json`.
    no_cfg_rt = tmp_path / "no_cfg"
    _write_json(
        no_cfg_rt / "output_shared" / "state" / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-24T02:00:00Z"},
    )
    rc_nc, env_nc = _run_cli(
        ["--runtime-root", str(no_cfg_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_nc == 0
    assert env_nc["data"]["incidents"][0]["suggested_readback_cmd"] == "./om quality status --json"


def test_p0_1_and_p2_3_redaction_penetration_with_dynamic_fixtures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "redact_rt"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})

    # Dynamically constructed sensitive strings to comply with --check-sensitive-artifacts.
    fake_token = "sk-" + "proj-" + "0123456789abcdef0123456789"
    fake_key = "-----BEGIN " + "PRIVATE KEY-----"
    fake_home = "/" + "Users" + "/" + "alice" + "/secret.env"
    fake_acc_digits = "281756455" + "988247915"
    fake_acc_futu = "futu:" + "12345678"
    fake_acc_pref = "acc_" + "12345678"

    _write_json(
        state_dir / "system_alerts.json",
        {
            "d1": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:00:00Z",
                "unit": f"unit-{fake_home}",
                "market": "us",
                "account": fake_acc_digits,
                "failure_code": "TICK_EXEC_FAILED",
                "stage": fake_token,
                "reason": fake_key,
            },
            "d2": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:01:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": fake_acc_futu,
                "failure_code": "TICK_TIMEOUT",
                "stage": "timeout",
            },
            "d3": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:02:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": fake_acc_pref,
                "failure_code": "TICK_START_FAILED",
                "stage": "start",
            },
        },
    )
    _create_trade_inbox_db(
        state_dir / "option_positions.sqlite3.trade_intake_inbox.sqlite3",
        rows=[
            (
                "r1",
                fake_acc_futu,
                "identity_needs_review",
                1,
                int(datetime(2026, 12, 24, 1, 5, 0, tzinfo=UTC).timestamp() * 1000),
                int(datetime(2026, 12, 24, 1, 5, 0, tzinfo=UTC).timestamp() * 1000),
                f"{fake_token} {fake_key} {fake_home}",
                None,
            )
        ],
    )

    rc, env = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc == 0
    serialized = json.dumps(env, ensure_ascii=False)
    for forbidden in (fake_token, fake_key, fake_home, fake_acc_digits, fake_acc_futu, fake_acc_pref, str(rt)):
        assert forbidden not in serialized

    for ev in env["data"]["incidents"]:
        assert is_valid_event_keys(ev)
        assert tuple(ev.keys()) == EVENT_ALLOWED_KEYS
        assert ev["account"] is None


def test_p2_1_profile_path_priority_shared_state_fallback_and_symlink_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_rt = tmp_path / "env_rt"
    prof_rt = tmp_path / "prof_rt"
    explicit_rt = tmp_path / "explicit_rt"

    for root, code in ((env_rt, "TICK_START_FAILED"), (prof_rt, "TICK_TIMEOUT"), (explicit_rt, "TICK_EXEC_FAILED")):
        _write_json(root / "config.us.json", {})
        _write_json(
            root / "output_shared" / "state" / "system_alerts.json",
            {
                "k": {
                    "status": "failed",
                    "reserved_at": "2026-12-24T01:00:00Z",
                    "unit": "options-monitor-tick-us.service",
                    "market": "us",
                    "account": "lx",
                    "failure_code": code,
                    "stage": "child_exit",
                }
            },
        )

    # Profile declares ONLY paths.shared_state_dir (omitting runtime_root) -> derives runtime_root = prof_rt!
    real_profile = _write_json(
        prof_rt / "service.profile.json",
        {"paths": {"shared_state_dir": str(prof_rt / "output_shared" / "state")}},
    )
    symlink_profile = tmp_path / "profile-link.json"
    symlink_profile.symlink_to(real_profile)

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(env_rt))
    # --profile-path (via valid symlink) must beat OM_RUNTIME_ROOT and detect config.us.json!
    rc_prof, env_prof = _run_cli(
        ["incidents", "list", "--profile-path", str(symlink_profile), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_prof == 0
    assert env_prof["data"]["incidents"][0]["error_code"] == "TICK_TIMEOUT"
    assert env_prof["data"]["incidents"][0]["suggested_readback_cmd"] == "./om status --config-key us --json"

    # Explicit --runtime-root beats --profile-path.
    rc_exp, env_exp = _run_cli(
        ["--runtime-root", str(explicit_rt), "incidents", "list", "--profile-path", str(symlink_profile), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_exp == 0
    assert env_exp["data"]["incidents"][0]["error_code"] == "TICK_EXEC_FAILED"

    # Symlinked internal state file must be rejected safely as SYSTEM_ALERT_STATE_UNREADABLE.
    sym_rt = tmp_path / "sym_rt"
    sym_state = sym_rt / "output_shared" / "state"
    sym_state.mkdir(parents=True)
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    (sym_state / "system_alerts.json").symlink_to(target)
    rc_sym, env_sym = _run_cli(
        ["--runtime-root", str(sym_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_sym == 0
    assert [i["error_code"] for i in env_sym["data"]["incidents"]] == ["SYSTEM_ALERT_STATE_UNREADABLE"]


def test_cli_schema_errors_and_text_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Offline --schema checks.
    rc_grp = cli_main.main(["incidents", "--schema"])
    assert rc_grp == 0
    grp = json.loads(capsys.readouterr().out)
    assert grp["kind"] == "resource_group"
    assert "list" in grp["actions"]

    rc_act = cli_main.main(["incidents", "list", "--schema"])
    assert rc_act == 0
    act = json.loads(capsys.readouterr().out)
    assert act["command"] == "om incidents list"
    assert act["side_effects"]["mode"] == "read_only"
    assert act["side_effects"]["mutating"] is False
    assert act["side_effects"]["network_dependencies"] == []

    # Invalid cursor -> INVALID_CURSOR (exit 2).
    rc_bad_cur, err_cur = _run_cli(
        ["--runtime-root", str(tmp_path / "empty"), "incidents", "list", "--since", "bad-cursor", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_bad_cur == 2
    assert err_cur["ok"] is False
    assert err_cur["error"]["code"] == "INVALID_CURSOR"

    # Invalid limit & invalid instance -> INPUT_ERROR (exit 2).
    for extra in (["--limit", "0"], ["--limit", "501"], ["--instance", "bad/instance"]):
        rc_err, err_obj = _run_cli(
            ["--runtime-root", str(tmp_path / "empty"), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc_err == 2
        assert err_obj["ok"] is False
        assert err_obj["error"]["code"] == "INPUT_ERROR"

    # Missing explicit --profile-path -> CONFIG_ERROR (exit 2).
    rc_prof, err_prof = _run_cli(
        ["incidents", "list", "--profile-path", str(tmp_path / "absent-profile.json"), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_prof == 2
    assert err_prof["ok"] is False
    assert err_prof["error"]["code"] == "CONFIG_ERROR"

    # --format text output works cleanly.
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    rc_txt = cli_main.main(["--no-local-env-file", "--runtime-root", str(tmp_path / "empty"), "incidents", "list", "--format", "text"])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "options-monitor incidents" in txt
    assert "no active incidents" in txt


def test_s5_projection_verify_dedup_and_readback_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "s5_rt"
    state_dir = rt / "output_shared" / "state"
    pv_path = state_dir / "option_positions" / "current" / "projection_verify.latest.json"

    # Without config.*.json and without integrity_status.v1.json -> fallback `./om quality status --json`.
    _write_json(pv_path, {"ok": False, "generated_at_utc": "2026-12-24T04:00:00Z"})
    rc1, env1 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1 == 0
    assert len(env1["data"]["incidents"]) == 1
    ev = env1["data"]["incidents"][0]
    assert ev["error_code"] == "LEDGER_PROJECTION_VERIFY_FAILED"
    assert ev["severity"] == "critical"
    assert ev["occurred_at"] == "2026-12-24T00:00:00.000000Z"
    assert ev["suggested_readback_cmd"] == "./om quality status --json"

    # When ok=True -> excluded.
    _write_json(pv_path, {"ok": True, "generated_at_utc": "2026-12-24T05:00:00Z"})
    rc2, env2 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc2 == 0
    assert env2["data"]["incidents"] == []

    # When ok=False AND a newer S4 OM-LED-001 failure exists -> S5 is deduplicated!
    _write_json(pv_path, {"ok": False, "generated_at_utc": "2026-12-24T04:00:00Z"})
    _write_json(
        state_dir / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-24T06:00:00Z",
            datasets=[
                dataset_status(
                    dataset_id="om.ledger_projection",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-24T06:00:00Z",
                    checks=[
                        check_result(
                            check_id="OM-LED-001",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-24T06:00:00Z",
                            reason_code="LEDGER_REPLAY_MISMATCH",
                            message="mismatch",
                        )
                    ],
                )
            ],
        ),
    )
    rc3, env3 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc3 == 0
    assert [i["error_code"] for i in env3["data"]["incidents"]] == ["LEDGER_REPLAY_MISMATCH"]


def test_r1_p1_1_corrupt_integrity_artifact_and_cross_snapshot_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Corrupt JSON integrity_status.v1.json emits QUALITY_ARTIFACT_UNREADABLE and S5 does NOT point to integrity-status.
    rt_corrupt = tmp_path / "corrupt_int"
    q_dir = rt_corrupt / "output_shared" / "state" / "quality"
    q_dir.mkdir(parents=True)
    (q_dir / "integrity_status.v1.json").write_text("{corrupt json!!!", encoding="utf-8")
    _write_json(
        rt_corrupt / "output_shared" / "state" / "option_positions" / "current" / "projection_verify.latest.json",
        {"ok": False, "generated_at_utc": "2026-12-24T04:00:00Z"},
    )
    rc_c, env_c = _run_cli(
        ["--runtime-root", str(rt_corrupt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_c == 0
    by_code_c = {i["error_code"]: i for i in env_c["data"]["incidents"]}
    assert set(by_code_c.keys()) == {"QUALITY_ARTIFACT_UNREADABLE", "LEDGER_PROJECTION_VERIFY_FAILED"}
    assert by_code_c["QUALITY_ARTIFACT_UNREADABLE"]["severity"] == "high"
    assert by_code_c["QUALITY_ARTIFACT_UNREADABLE"]["suggested_readback_cmd"] == "./om quality status --json"
    assert by_code_c["LEDGER_PROJECTION_VERIFY_FAILED"]["suggested_readback_cmd"] == "./om quality status --json"

    # 2. Schema-invalid integrity_status.v1.json also emits QUALITY_ARTIFACT_UNREADABLE.
    _write_json(q_dir / "integrity_status.v1.json", {"schema_version": "wrong"})
    rc_inv, env_inv = _run_cli(
        ["--runtime-root", str(rt_corrupt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_inv == 0
    assert "QUALITY_ARTIFACT_UNREADABLE" in {i["error_code"] for i in env_inv["data"]["incidents"]}

    # 3. Shared RT-OM-001 & OM-POS-002 across status.v1.json (newer) and integrity_status.v1.json (older):
    # occurrence_count must stay 1 and first_seen_at must NOT be pulled back to stale integrity episode!
    rt_dup = tmp_path / "dup_int"
    dup_q = rt_dup / "output_shared" / "state" / "quality"
    _write_json(rt_dup / "config.us.json", {})
    _write_json(
        dup_q / "integrity_status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-24T08:00:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-24T08:00:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="inactive",
                )
            ],
            datasets=[
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-24T08:00:00Z",
                    checks=[
                        check_result(
                            check_id="OM-POS-002",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-24T08:00:00Z",
                            reason_code="POSITION_DIVERGENCE_PERSISTENT",
                            message="stale div",
                        )
                    ],
                    extensions={"convergence": {"first_seen_at_utc": "2026-12-20T00:00:00Z"}},
                )
            ],
        ),
    )
    _write_json(
        dup_q / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-24T09:00:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-24T09:00:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="inactive",
                )
            ],
            datasets=[
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-24T09:00:00Z",
                    checks=[
                        check_result(
                            check_id="OM-POS-002",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-24T09:00:00Z",
                            reason_code="POSITION_DIVERGENCE_PERSISTENT",
                            message="new div",
                        )
                    ],
                    extensions={"convergence": {"first_seen_at_utc": "2026-12-24T08:30:00Z"}},
                )
            ],
        ),
    )

    rc_d, env_d = _run_cli(
        ["--runtime-root", str(rt_dup), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_d == 0
    by_code_d = {i["error_code"]: i for i in env_d["data"]["incidents"]}
    assert set(by_code_d.keys()) == {"OM_SERVICE_INACTIVE", "POSITION_DIVERGENCE_PERSISTENT"}
    assert by_code_d["OM_SERVICE_INACTIVE"]["occurrence_count"] == 1
    assert by_code_d["POSITION_DIVERGENCE_PERSISTENT"]["occurrence_count"] == 1
    assert by_code_d["POSITION_DIVERGENCE_PERSISTENT"]["first_seen_at"] == "2026-12-24T08:30:00.000000Z"


def test_r1_p1_2_profile_path_discover_local_ignores_corrupt_user_record_and_other_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prof_rt = tmp_path / "prof_rt"
    _write_json(prof_rt / "config.us.json", {})
    _write_json(
        prof_rt / "output_shared" / "state" / "system_alerts.json",
        {
            "k": {
                "status": "failed",
                "reserved_at": "2026-12-24T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_TIMEOUT",
                "stage": "timeout",
            }
        },
    )
    profile_file = _write_json(prof_rt / "service.profile.json", {"runtime_root": str(prof_rt)})

    # Scenario A: Corrupt user_record in HOME must NOT block or leak path when discover_local=True.
    fake_home = tmp_path / "home_a"
    bad_record = fake_home / ".config" / "options-monitor" / "runtime-root"
    bad_record.parent.mkdir(parents=True)
    bad_record.write_text("/nonexistent/poisoned/path\n", encoding="utf-8")
    os.chmod(bad_record, 0o600)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.delenv("OM_INSTANCE_ID", raising=False)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")

    rc_a = cli_main.main(["incidents", "list", "--profile-path", str(profile_file), "--json"], discover_local=True)
    out_a = capsys.readouterr().out
    payload_a = json.loads(out_a)
    assert rc_a == 0
    assert payload_a["ok"] is True
    assert [i["error_code"] for i in payload_a["data"]["incidents"]] == ["TICK_TIMEOUT"]
    assert str(bad_record) not in out_a

    # Scenario B: Valid user_record pointing to other_rt with OM_INSTANCE_ID in options-monitor.env must NOT pollute instance.
    other_rt = tmp_path / "other_rt"
    other_rt.mkdir()
    (other_rt / "config.yaml").write_text("accounts: {}\n", encoding="utf-8")
    (other_rt / "options-monitor.env").write_text("OM_INSTANCE_ID=wrong-other-instance\n", encoding="utf-8")
    bad_record.write_text(f"{other_rt}\n", encoding="utf-8")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(other_rt))

    rc_b = cli_main.main(["incidents", "list", "--profile-path", str(profile_file), "--json"], discover_local=True)
    payload_b = json.loads(capsys.readouterr().out)
    assert rc_b == 0
    assert payload_b["ok"] is True
    assert payload_b["data"]["instance"] == "om-local"
    assert [i["error_code"] for i in payload_b["data"]["incidents"]] == ["TICK_TIMEOUT"]


def test_r1_p2_1_p2_2_p2_3_overflow_fail_fast_and_sqlite_symlink_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from domain.domain.incidents import IncidentCursorError
    from src.application import incidents as incidents_mod
    from src.application.agent_tool_contracts import AgentToolError

    # P2-1: Overflow timestamp in system_alerts.json falls back cleanly to file mtime (no crash).
    rt_ovf = tmp_path / "ovf_rt"
    _write_json(rt_ovf / "config.us.json", {})
    _write_json(
        rt_ovf / "output_shared" / "state" / "system_alerts.json",
        {
            "ovf": {
                "status": "failed",
                "reserved_at": "9999-12-31T23:59:59-08:00",
                "first_error_at": "9999-12-31T23:59:59-08:00",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
            }
        },
    )
    rc_ovf, env_ovf = _run_cli(
        ["--runtime-root", str(rt_ovf), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_ovf == 0
    assert [i["error_code"] for i in env_ovf["data"]["incidents"]] == ["TICK_EXEC_FAILED"]

    # P2-2: list_incidents validates limit, instance, and since BEFORE performing any disk/SQLite I/O.
    def _forbid_io(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("I/O must not execute when input arguments are invalid")

    monkeypatch.setattr(incidents_mod, "_read_json_readonly", _forbid_io)
    monkeypatch.setattr(incidents_mod, "_run_sqlite_readonly_query", _forbid_io)
    with pytest.raises(IncidentCursorError):
        incidents_mod.list_incidents(repo_root=REPO, runtime_root=rt_ovf, since="not-a-cursor")
    with pytest.raises(AgentToolError) as err_inst:
        incidents_mod.list_incidents(repo_root=REPO, runtime_root=rt_ovf, instance="bad/instance")
    assert err_inst.value.code == "INPUT_ERROR"
    with pytest.raises(AgentToolError) as err_lim:
        incidents_mod.list_incidents(repo_root=REPO, runtime_root=rt_ovf, limit=0)
    assert err_lim.value.code == "INPUT_ERROR"
    monkeypatch.undo()

    # P2-3: Implicit SQLite symlinks under shared_state_dir are rejected, while explicit --db symlinks are allowed.
    ext_dir = tmp_path / "external_dbs"
    ext_dir.mkdir()
    ext_ledger = ext_dir / "ext_ledger.sqlite3"
    conn = sqlite3.connect(str(ext_ledger))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    t_ms = int(datetime(2026, 12, 24, 6, 0, 0, tzinfo=UTC).timestamp() * 1000)
    ext_inbox = ext_dir / "ext_ledger.sqlite3.trade_intake_inbox.sqlite3"
    _create_trade_inbox_db(ext_inbox, rows=[("e1", "push", "conflict", 1, t_ms, t_ms, "err", None)])

    sym_rt = tmp_path / "sym_db_rt"
    sym_state = sym_rt / "output_shared" / "state"
    sym_state.mkdir(parents=True)
    _write_json(sym_rt / "config.us.json", {})
    (sym_state / "option_positions.sqlite3").symlink_to(ext_ledger)
    (sym_state / "option_positions.sqlite3.trade_intake_inbox.sqlite3").symlink_to(ext_inbox)

    rc_imp, env_imp = _run_cli(
        ["--runtime-root", str(sym_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_imp == 0
    assert {i["error_code"] for i in env_imp["data"]["incidents"]} == {
        "LEDGER_DB_UNREADABLE",
        "TRADE_INBOX_DB_UNREADABLE",
    }

    # Explicit --db pointing to a valid symlinked DB + companion symlinked inbox DB succeeds cleanly.
    explicit_link_dir = tmp_path / "explicit_links"
    explicit_link_dir.mkdir()
    link_ledger = explicit_link_dir / "linked.sqlite3"
    link_inbox = explicit_link_dir / "linked.sqlite3.trade_intake_inbox.sqlite3"
    link_ledger.symlink_to(ext_ledger)
    link_inbox.symlink_to(ext_inbox)

    rc_exp, env_exp = _run_cli(
        ["--runtime-root", str(tmp_path / "clean_rt"), "incidents", "list", "--db", str(link_ledger), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_exp == 0
    assert [i["error_code"] for i in env_exp["data"]["incidents"]] == ["TRADE_INBOX_CONFLICT"]
