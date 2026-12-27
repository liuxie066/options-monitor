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
    assert (
        ev["suggested_readback_cmd"]
        == f"./om --runtime-root {shlex.quote(str(rt.resolve()))} status --config-key us --shared-state-dir {shlex.quote(str(state_dir.resolve()))} --json"
    )
    assert ev["app_version"] == (REPO / "VERSION").read_text(encoding="utf-8").strip()
    assert ev["state"] == "active"
    assert ev["error_reason"] == "unit=options-monitor-tick-us.service; stage=child_exit"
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
    # Internal runtime path may appear ONLY as the caller-provided locator in suggested_readback_cmd, never in summary/error_reason/warnings.
    for ev in env_cor["data"]["incidents"]:
        for key, val in ev.items():
            if key == "suggested_readback_cmd":
                assert str(corrupt_rt.resolve()) in str(val)
            else:
                assert str(corrupt_rt) not in json.dumps(val, ensure_ascii=False)
    assert str(corrupt_rt) not in json.dumps(env_cor["warnings"], ensure_ascii=False)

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

    # Execute every single generated suggested_readback_cmd directly offline WITHOUT OM_RUNTIME_ROOT!
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    for cmd in cmds:
        tokens = shlex.split(cmd)
        assert tokens[0] == "./om"
        rb_rc, rb_payload = _run_cli(
            tokens[1:],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        err_code = (rb_payload.get("error") or {}).get("code") if isinstance(rb_payload, dict) else None
        assert err_code not in {"CONFIG_ERROR", "INPUT_ERROR", "UNKNOWN_COMMAND"}, (
            f"readback failed: {cmd} -> rc={rb_rc} payload={rb_payload}"
        )

    # Without any config.*.json, global alerts fall back to `./om --runtime-root <rt> quality status --json`.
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
    assert (
        env_nc["data"]["incidents"][0]["suggested_readback_cmd"]
        == f"./om --runtime-root {shlex.quote(str(no_cfg_rt.resolve()))} quality status --json"
    )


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
    for forbidden in (fake_token, fake_key, fake_home, fake_acc_digits, fake_acc_futu, fake_acc_pref):
        assert forbidden not in serialized

    for ev in env["data"]["incidents"]:
        assert is_valid_event_keys(ev)
        assert tuple(ev.keys()) == EVENT_ALLOWED_KEYS
        assert ev["account"] is None
        for key, val in ev.items():
            if key != "suggested_readback_cmd":
                assert str(rt) not in json.dumps(val, ensure_ascii=False)
    by_code = {ev["error_code"]: ev for ev in env["data"]["incidents"]}
    assert by_code["TICK_EXEC_FAILED"]["error_reason"] is None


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
    assert (
        env_prof["data"]["incidents"][0]["suggested_readback_cmd"]
        == f"./om --runtime-root {prof_rt.resolve()} status --config-key us --profile-path {symlink_profile} --json"
    )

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
    assert ev["suggested_readback_cmd"] == f"./om --runtime-root {shlex.quote(str(rt.resolve()))} quality status --json"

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
    expected_q_cmd = f"./om --runtime-root {shlex.quote(str(rt_corrupt.resolve()))} quality status --json"
    assert by_code_c["QUALITY_ARTIFACT_UNREADABLE"]["suggested_readback_cmd"] == expected_q_cmd
    assert by_code_c["LEDGER_PROJECTION_VERIFY_FAILED"]["suggested_readback_cmd"] == expected_q_cmd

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


def test_self_sufficient_contract_fields_and_inactive_unit_error_reasons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    q_dir = state_dir / "quality"
    _write_json(rt / "config.us.json", {})
    expected_version = (REPO / "VERSION").read_text(encoding="utf-8").strip()

    fake_secret = "sk-" + "live-" + "abcdef0123456789abcdef0123"
    fake_path = "/" + "etc" + "/options-monitor/secrets.env"

    _write_json(
        state_dir / "system_alerts.json",
        {
            "tick_us": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T00:58:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
                "reason": f"tick child exited with rc=1 while reading {fake_path} token={fake_secret}",
            },
            "svc_a": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:01:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "all",
                "account": "all",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 2,
            },
            "svc_b": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:02:00Z",
                "unit": "options-monitor-worker.service",
                "market": "all",
                "account": "all",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 3,
            },
        },
    )
    _write_json(
        q_dir / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-26T01:05:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="At least one configured OM service is inactive or failed.",
                    observed={
                        "service_count": 3,
                        "statuses": ["ok", "warn"],
                        "inactive_services": [
                            "options-monitor-feishu-ws.service",
                            "options-monitor-trade-intake.service",
                        ],
                    },
                ),
                check_result(
                    check_id="RT-OM-003",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="TIMER_INACTIVE",
                    message="At least one configured OM timer is inactive or failed.",
                    observed={
                        "timer_count": 2,
                        "statuses": ["ok", "warn"],
                        "inactive_timers": ["options-monitor-tick-us.timer"],
                    },
                ),
            ],
        ),
    )

    rc, env = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc == 0
    serialized = json.dumps(env, ensure_ascii=False)
    assert fake_secret not in serialized
    assert fake_path not in serialized

    items = env["data"]["incidents"]
    assert len(items) == 4
    for ev in items:
        assert is_valid_event_keys(ev, require_extensions=True)
        assert ev["app_version"] == expected_version
        assert ev["state"] == "active"

    by_code = {ev["error_code"]: ev for ev in items}
    assert (
        by_code["OM_SERVICE_INACTIVE"]["error_reason"]
        == "inactive_services=options-monitor-feishu-ws.service,options-monitor-trade-intake.service"
    )
    assert by_code["TIMER_INACTIVE"]["error_reason"] == "inactive_timers=options-monitor-tick-us.timer"
    # Raw free-text reason is dropped; only strictly controlled unit/stage/rc fields are projected.
    assert by_code["TICK_EXEC_FAILED"]["error_reason"] == "unit=options-monitor-tick-us.service; stage=child_exit; rc=1"

    # Multiple failed service units keep the exact backward-compatible v1 fingerprint
    # while surfacing BOTH failed units deterministically in error_reason (P1-3).
    svc_ev = by_code["SERVICE_TERMINAL_FAILURE"]
    assert svc_ev["occurrence_count"] == 2
    assert (
        svc_ev["error_reason"]
        == "unit=options-monitor-feishu-ws.service; stage=unit_failed; rc=2 | "
        "unit=options-monitor-worker.service; stage=unit_failed; rc=3"
    )

    # Text format surfaces state, version, and error_reason.
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    rc_txt = cli_main.main(["--no-local-env-file", "--runtime-root", str(rt), "incidents", "list", "--format", "text"])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert f"version={expected_version}" in txt
    assert "state=active" in txt
    assert "inactive_services=options-monitor-feishu-ws.service,options-monitor-trade-intake.service" in txt


def test_include_resolved_lifecycle_retry_root_cause_and_version_change_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    (fake_repo / "VERSION").write_text("4.6.119\n", encoding="utf-8")

    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    alerts_path = state_dir / "system_alerts.json"

    from src.application import incidents as incidents_mod

    # 1. Initial active failure on v4.6.119.
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T01:00:00Z",
                "last_attempt_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
                "reason": "OPEND_TIMEOUT",
            }
        },
    )
    data1, _w1, _m1 = incidents_mod.list_incidents(repo_root=fake_repo, runtime_root=rt)
    assert data1["count"] == 1
    ev1 = data1["incidents"][0]
    assert ev1["app_version"] == "4.6.119"
    assert ev1["state"] == "active"
    assert ev1["error_reason"] == "unit=options-monitor-tick-us.service; stage=child_exit; rc=1; reason=OPEND_TIMEOUT"
    fp1 = ev1["fingerprint"]
    cursor1 = data1["next_cursor"]

    # 2. Retry on same version (last_attempt_at bumps, reserved_at unchanged) -> no duplicate past cursor.
    alerts = json.loads(alerts_path.read_text(encoding="utf-8"))
    alerts["k1"]["last_attempt_at"] = "2026-12-26T01:10:00Z"
    _write_json(alerts_path, alerts)
    data_retry, _wr, _mr = incidents_mod.list_incidents(repo_root=fake_repo, runtime_root=rt, since=cursor1)
    assert data_retry["count"] == 0
    assert data_retry["next_cursor"] == cursor1

    # 3. Incident recovers -> default poll returns 0, --include-resolved with --since returns resolved transition!
    alerts["k1"]["status"] = "recovered"
    alerts["k1"]["recovered_at"] = "2026-12-26T01:20:00Z"
    _write_json(alerts_path, alerts)
    data_default, _wd, _md = incidents_mod.list_incidents(repo_root=fake_repo, runtime_root=rt)
    assert data_default["count"] == 0

    data_res, _wres, _mres = incidents_mod.list_incidents(
        repo_root=fake_repo, runtime_root=rt, since=cursor1, include_resolved=True
    )
    assert data_res["count"] == 1
    ev_res = data_res["incidents"][0]
    assert ev_res["fingerprint"] == fp1
    assert ev_res["state"] == "resolved"
    assert ev_res["occurred_at"] == "2026-12-26T01:20:00.000000Z"
    assert ev_res["app_version"] == "4.6.119"
    cursor_res = data_res["next_cursor"]

    # 4. Upgrade to v4.6.120 and recurrence with a NEW controlled root cause -> same fingerprint, new app_version & error_reason!
    (fake_repo / "VERSION").write_text("4.6.120\n", encoding="utf-8")
    alerts["k1"]["status"] = "failed"
    alerts["k1"]["reserved_at"] = "2026-12-26T02:00:00Z"
    alerts["k1"]["first_error_at"] = "2026-12-26T02:00:00Z"
    alerts["k1"].pop("recovered_at", None)
    alerts["k1"]["rc"] = 2
    alerts["k1"]["reason"] = "CONFIG_SCHEMA_MISMATCH"
    _write_json(alerts_path, alerts)

    data_rec, _wrec, _mrec = incidents_mod.list_incidents(
        repo_root=fake_repo, runtime_root=rt, since=cursor_res, include_resolved=True
    )
    assert data_rec["count"] == 1
    ev_rec = data_rec["incidents"][0]
    assert ev_rec["fingerprint"] == fp1
    assert ev_rec["state"] == "active"
    assert ev_rec["app_version"] == "4.6.120"
    assert ev_rec["error_reason"] == "unit=options-monitor-tick-us.service; stage=child_exit; rc=2; reason=CONFIG_SCHEMA_MISMATCH"

    # CLI flag --include-resolved works end-to-end.
    alerts["k1"]["status"] = "recovered"
    alerts["k1"]["recovered_at"] = "2026-12-26T02:30:00Z"
    _write_json(alerts_path, alerts)
    rc_cli, env_cli = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_cli == 0
    assert env_cli["data"]["count"] == 1
    assert env_cli["data"]["incidents"][0]["state"] == "resolved"


def test_readback_locator_consistency_for_profile_config_and_runtime_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inst = tmp_path / "prod_inst"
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
    profile_path = _write_json(
        inst / "service.profile.json",
        {
            "runtime_root": str(inst),
            "markets": ["us"],
            "config_paths": {"us": str(inst / "config.us.json")},
            "paths": {"shared_state_dir": str(state_dir)},
        },
    )
    _write_json(
        state_dir / "system_alerts.json",
        {
            "a1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "a2": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:02:00Z",
                "unit": "options-monitor-trade-intake-lx.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
            },
        },
    )
    _write_json(
        state_dir / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-26T01:05:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="inactive",
                    observed={"service_count": 1, "statuses": ["warn"], "inactive_services": ["options-monitor-feishu-ws.service"]},
                )
            ],
            datasets=[
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-26T01:05:00Z",
                    checks=[
                        check_result(
                            check_id="OM-POS-002",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-26T01:05:00Z",
                            reason_code="POSITION_DIVERGENCE_PERSISTENT",
                            message="div",
                        )
                    ],
                    extensions={"convergence": {"first_seen_at_utc": "2026-12-26T00:10:00Z"}},
                )
            ],
        ),
    )

    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    for mode, argv, expected_flag in (
        ("profile", ["incidents", "list", "--profile-path", str(profile_path), "--json"], "--profile-path"),
        ("config", ["incidents", "list", "--config-path", str(inst / "config.us.json"), "--json"], "--config-path"),
        ("runtime", ["--runtime-root", str(inst), "incidents", "list", "--json"], "--runtime-root"),
    ):
        rc, env = _run_cli(argv, capsys=capsys, monkeypatch=monkeypatch)
        assert rc == 0, f"{mode} failed: {env}"
        cmds = sorted({ev["suggested_readback_cmd"] for ev in env["data"]["incidents"]})
        assert any(expected_flag in cmd for cmd in cmds), f"{mode} missing {expected_flag} in {cmds}"
        for cmd in cmds:
            tokens = shlex.split(cmd)
            assert tokens[0] == "./om"
            rb_rc, rb_payload = _run_cli(tokens[1:], capsys=capsys, monkeypatch=monkeypatch)
            err_code = (rb_payload.get("error") or {}).get("code") if isinstance(rb_payload, dict) else None
            assert err_code not in {"CONFIG_ERROR", "INPUT_ERROR", "UNKNOWN_COMMAND"}, (
                f"{mode} readback failed: {cmd} -> rc={rb_rc} payload={rb_payload}"
            )


def test_default_profile_probe_and_missing_state_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.application import incidents as incidents_mod
    from src.application.platform_profile import PlatformProfile

    fake_repo = tmp_path / "release_checkout"
    fake_repo.mkdir()
    (fake_repo / "VERSION").write_text("4.6.119\n", encoding="utf-8")

    prod_root = tmp_path / "var_lib_om"
    prod_state = prod_root / "output_shared" / "state"
    _write_json(prod_root / "config.us.json", {})
    _write_json(
        prod_state / "system_alerts.json",
        {
            "k": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    prod_profile = _write_json(
        prod_root / "service.profile.json",
        {
            "runtime_root": str(prod_root),
            "markets": ["us"],
            "paths": {"shared_state_dir": str(prod_state)},
        },
    )

    fake_platform = PlatformProfile(
        platform="linux",
        system="Linux",
        service_target="systemd",
        default_install_prefix=tmp_path / "apps",
        default_runtime_root=prod_root,
        default_env_file=tmp_path / "etc" / "options-monitor.env",
        local_env_file=Path(".env/options-monitor.env"),
        prerequisite_hints=(),
        service_notes=(),
    )
    monkeypatch.setattr(incidents_mod, "current_platform_profile", lambda: fake_platform)
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    fake_home = tmp_path / "empty_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # 1. Without --profile-path or --runtime-root, auto-probes platform default service.profile.json
    # instead of silently returning count=0!
    data, warnings, meta = incidents_mod.list_incidents(repo_root=fake_repo, allow_default_profile_probe=True)
    assert data["count"] == 1
    assert data["incidents"][0]["error_code"] == "TICK_EXEC_FAILED"
    assert f"--profile-path {shlex.quote(str(prod_profile))}" in data["incidents"][0]["suggested_readback_cmd"]
    assert meta["profile_source"] == "default_service_profile"
    assert meta["runtime_root_source"] == "default_service_profile"
    assert warnings == []

    # 2. With allow_default_profile_probe=False (e.g., --no-local-env-file isolation), never reads prod_root
    # AND emits an explicit path-free shared_state_dir_missing warning instead of silent count=0.
    data_iso, warnings_iso, _meta_iso = incidents_mod.list_incidents(
        repo_root=fake_repo, allow_default_profile_probe=False
    )
    assert data_iso["count"] == 0
    assert any(w.startswith("shared_state_dir_missing:") for w in warnings_iso)
    assert str(fake_repo) not in json.dumps(warnings_iso)
    assert str(prod_root) not in json.dumps(warnings_iso)

    # 3. When platform default service.profile.json is unreadable/malformed, emits explicit warning.
    prod_profile.write_text("{corrupt", encoding="utf-8")
    data_bad, warnings_bad, _meta_bad = incidents_mod.list_incidents(
        repo_root=fake_repo, allow_default_profile_probe=True
    )
    assert data_bad["count"] == 0
    assert any(w.startswith("default_service_profile_unreadable:") for w in warnings_bad)
    assert any(w.startswith("shared_state_dir_missing:") for w in warnings_bad)
    assert str(prod_root) not in json.dumps(warnings_bad)

    # 4. --runtime-root with custom paths.shared_state_dir in <runtime_root>/service.profile.json matches `om status`.
    custom_rt = tmp_path / "custom_rt"
    custom_state = tmp_path / "external_shared_state"
    _write_json(custom_rt / "config.us.json", {})
    _write_json(
        custom_rt / "service.profile.json",
        {"runtime_root": str(custom_rt), "paths": {"shared_state_dir": str(custom_state)}},
    )
    _write_json(
        custom_state / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T02:00:00Z"},
    )
    rc_cust, env_cust = _run_cli(
        ["--runtime-root", str(custom_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_cust == 0
    assert [ev["error_code"] for ev in env_cust["data"]["incidents"]] == ["OPEND_NEEDS_PHONE_VERIFY"]
    assert env_cust["meta"]["profile_source"] == "runtime_service_profile"


def test_review_p1_1_free_text_secrets_and_version_fallback_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.application import incidents as incidents_mod

    # Repo WITHOUT VERSION file.
    no_ver_repo = tmp_path / "no_ver_repo"
    no_ver_repo.mkdir()
    rt = tmp_path / "rt"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})

    secret_pw = "DEMO_" + "pw_999"
    secret_tok = "DEMO_" + "tok_888"
    secret_redis = "redis://" + "demo:" + secret_pw + "@localhost:6379"
    bad_prod_ver = "ghp_" + "DemoOnlyAbcdefgh"

    _write_json(
        state_dir / "system_alerts.json",
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "/unsafe/path/unit",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "bad stage!",
                "reason": json.dumps({"password": secret_pw, "access_token": secret_tok, "cache": secret_redis}),
            }
        },
    )
    q_payload = _build_quality_payload(
        observed_at_utc="2026-12-26T01:05:00Z",
        runtime_checks=[
            check_result(
                check_id="RT-OM-001",
                status="fail",
                scope={"source": "service-profile"},
                observed_at_utc="2026-12-26T01:05:00Z",
                reason_code="OM_SERVICE_INACTIVE",
                message=f'{"{"}"password": "{secret_pw}", "uri": "{secret_redis}"{"}"}',
            )
        ],
    )
    q_payload["producer"]["producer_version"] = bad_prod_ver
    _write_json(state_dir / "quality" / "status.v1.json", q_payload)

    data1, _w1, _m1 = incidents_mod.list_incidents(repo_root=no_ver_repo, runtime_root=rt)
    serialized1 = json.dumps(data1, ensure_ascii=False)
    for forbidden in (secret_pw, secret_tok, secret_redis, bad_prod_ver):
        assert forbidden not in serialized1
    by_code1 = {ev["error_code"]: ev for ev in data1["incidents"]}
    assert by_code1["TICK_EXEC_FAILED"]["error_reason"] is None
    assert by_code1["TICK_EXEC_FAILED"]["app_version"] is None
    assert by_code1["OM_SERVICE_INACTIVE"]["error_reason"] is None
    assert by_code1["OM_SERVICE_INACTIVE"]["app_version"] is None

    # Valid SemVer producer_version in status.v1.json falls back ONLY to same-source quality events, NEVER S1!
    q_payload["producer"]["producer_version"] = "4.6.118"
    _write_json(state_dir / "quality" / "status.v1.json", q_payload)
    data2, _w2, _m2 = incidents_mod.list_incidents(repo_root=no_ver_repo, runtime_root=rt)
    by_code2 = {ev["error_code"]: ev for ev in data2["incidents"]}
    assert by_code2["OM_SERVICE_INACTIVE"]["app_version"] == "4.6.118"
    assert by_code2["TICK_EXEC_FAILED"]["app_version"] is None


def test_review_p1_2_and_p2_1_sensitive_readback_paths_redacted_and_text_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sensitive_names = [
        "alice@example.com",
        "sk-" + "proj-" + "0123456789abcdef",
        "dir with space",
        "o'brien",
        "$(whoami)",
    ]
    for idx, bad_seg in enumerate(sensitive_names):
        rt = tmp_path / f"case_{idx}" / bad_seg / "rt"
        state_dir = rt / "output_shared" / "state"
        _write_json(rt / "config.us.json", {})
        _write_json(
            state_dir / "system_alerts.json",
            {
                "k": {
                    "status": "failed",
                    "reserved_at": "2026-12-26T01:00:00Z",
                    "unit": "options-monitor-tick-us.service",
                    "market": "us",
                    "account": "lx",
                    "failure_code": "TICK_EXEC_FAILED",
                    "stage": "child_exit",
                    "rc": 1,
                }
            },
        )
        rc, env = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        serialized = json.dumps(env, ensure_ascii=False)
        assert bad_seg not in serialized
        assert str(rt) not in serialized
        cmd = env["data"]["incidents"][0]["suggested_readback_cmd"]
        assert "--runtime-root <runtime-root>" in cmd
        assert any(w.startswith("readback_locator_redacted:") for w in env["warnings"])

        # Text output also never leaks sensitive path AND surfaces sanitized warnings (P2-1).
        monkeypatch.setenv("OM_SECRET_BACKEND", "env")
        rc_txt = cli_main.main(
            ["--no-local-env-file", "--runtime-root", str(rt), "incidents", "list", "--format", "text"]
        )
        assert rc_txt == 0
        txt = capsys.readouterr().out
        assert bad_seg not in txt
        assert "warnings:" in txt
        assert "readback_locator_redacted:" in txt

    # Missing state dir in --format text surfaces shared_state_dir_missing warning (P2-1).
    missing_rt = tmp_path / "absent_text_rt"
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    rc_miss = cli_main.main(
        ["--no-local-env-file", "--runtime-root", str(missing_rt), "incidents", "list", "--format", "text"]
    )
    assert rc_miss == 0
    txt_miss = capsys.readouterr().out
    assert "no active incidents" in txt_miss
    assert "warnings:" in txt_miss
    assert "shared_state_dir_missing:" in txt_miss
    assert str(missing_rt) not in txt_miss


def test_review_p1_3_v1_fingerprint_and_cursor_backward_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from domain.domain.incidents import compute_incident_fingerprint, encode_cursor

    rt = tmp_path / "compat_rt"
    _write_json(rt / "config.us.json", {})
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC)
    _write_json(
        rt / "output_shared" / "state" / "system_alerts.json",
        {
            "svc": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            }
        },
    )
    expected_v1_fp = compute_incident_fingerprint(
        "service",
        "SERVICE_TERMINAL_FAILURE",
        "unit:service:market:us:account:lx:stage:unit_failed",
    )
    assert expected_v1_fp.startswith("sha256:24505a82")
    legacy_cursor = encode_cursor(ts, expected_v1_fp)

    rc_full, env_full = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_full == 0
    assert env_full["data"]["incidents"][0]["fingerprint"] == expected_v1_fp

    # Passing the pre-upgrade v1 next_cursor MUST NOT replay the incident.
    rc_inc, env_inc = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", legacy_cursor, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_inc == 0
    assert env_inc["data"]["count"] == 0
    assert env_inc["data"]["next_cursor"] == legacy_cursor


def test_review_p1_4_real_reopen_path_preserves_reserved_at_and_never_misses_increment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application import incidents as incidents_mod
    from src.application import system_alerts

    rt = tmp_path / "reopen_rt"
    _write_json(rt / "config.us.json", {})
    cfg = {"notifications": {"enabled": True, "provider": "feishu", "target": "chat:test"}}
    fields = {
        "base": rt,
        "config": cfg,
        "unit": "options-monitor-trade-intake-lx.service",
        "market": "account",
        "account": "lx",
        "failure_code": "TRADE_INTAKE_UNAVAILABLE",
        "stage": "heartbeat",
    }

    t1 = datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC)
    t3_retry = datetime(2026, 12, 26, 3, 5, 0, tzinfo=UTC)

    class _FakeDatetime(datetime):
        current = t1

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(system_alerts, "datetime", _FakeDatetime)

    # 01:00 failure (confirmed send).
    monkeypatch.setattr(
        system_alerts,
        "_send",
        lambda *_a, **_kw: {
            "delivery_confirmed": True,
            "provider": "feishu",
            "fallback_used": False,
            "attempted": True,
            "confirmed_recipients": [{"route_id": "r1", "identity_key": "k1"}],
        },
    )
    assert (
        system_alerts.report_system_failure(
            **fields, run_id="r1", rc=-1, first_error_at=t1.isoformat(), opend_login_state="unknown"
        )
        == "confirmed"
    )
    data1, _w1, _m1 = incidents_mod.list_incidents(repo_root=REPO, runtime_root=rt, include_resolved=True)
    assert data1["count"] == 1
    assert data1["incidents"][0]["state"] == "active"
    assert data1["incidents"][0]["occurred_at"] == "2026-12-26T01:00:00.000000Z"
    assert "unit=options-monitor-trade-intake-lx.service" in str(data1["incidents"][0]["error_reason"])
    cursor1 = data1["next_cursor"]

    # 02:00 recovery where recovery delivery is uncertain (unknown) + failure_recipients_frozen=True.
    _FakeDatetime.current = t2
    monkeypatch.setattr(
        system_alerts,
        "_send",
        lambda *_a, **_kw: {
            "delivery_confirmed": False,
            "provider": "feishu",
            "fallback_used": False,
            "attempted": True,
        },
    )
    assert system_alerts.report_system_recovery(**fields, freeze_failure_recipients=True) == "unconfirmed"
    data2, _w2, _m2 = incidents_mod.list_incidents(
        repo_root=REPO, runtime_root=rt, since=cursor1, include_resolved=True
    )
    by_code2 = {ev["error_code"]: ev for ev in data2["incidents"]}
    assert "TRADE_INTAKE_UNAVAILABLE" in by_code2
    assert by_code2["TRADE_INTAKE_UNAVAILABLE"]["state"] == "resolved"
    assert by_code2["TRADE_INTAKE_UNAVAILABLE"]["occurred_at"] == "2026-12-26T02:00:00.000000Z"
    assert "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED" in by_code2
    assert "reason=TRADE_INTAKE_UNAVAILABLE:heartbeat" in str(
        by_code2["SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED"]["error_reason"]
    )
    cursor2 = data2["next_cursor"]

    # 03:00 real listener_watchdog reopen: passes incident_id=reserved_at (01:00), cancels recovery, keeps reserved_at=01:00.
    _FakeDatetime.current = t3
    assert (
        system_alerts.report_system_failure(
            **fields,
            run_id="r3",
            rc=-1,
            first_error_at=t1.isoformat(),
            opend_login_state="unknown",
            incident_id=t1.isoformat(),
        )
        == "suppressed"
    )
    alerts_state = json.loads((rt / "output_shared" / "state" / "system_alerts.json").read_text(encoding="utf-8"))
    reopened_row = next(
        row for row in alerts_state.values() if isinstance(row, dict) and row.get("failure_code") == "TRADE_INTAKE_UNAVAILABLE"
    )
    assert reopened_row["status"] == "failed"
    assert reopened_row["recovery_delivery"] == "cancelled"
    assert reopened_row["reserved_at"] == t1.isoformat()
    assert reopened_row["state_changed_at"] == t3.isoformat()

    # Incremental poll from cursor2 MUST observe the 03:00 reopen (TRADE_INTAKE_UNAVAILABLE counts: 1, 1, 1)!
    data3, _w3, _m3 = incidents_mod.list_incidents(
        repo_root=REPO, runtime_root=rt, since=cursor2, include_resolved=True
    )
    assert data3["count"] == 1
    assert data3["incidents"][0]["error_code"] == "TRADE_INTAKE_UNAVAILABLE"
    assert data3["incidents"][0]["state"] == "active"
    assert data3["incidents"][0]["occurred_at"] == "2026-12-26T03:00:00.000000Z"
    assert data3["incidents"][0]["first_seen_at"] == "2026-12-26T01:00:00.000000Z"
    cursor3 = data3["next_cursor"]

    # 03:05 pure retry while already active MUST NOT advance state_changed_at or spam cursor3.
    _FakeDatetime.current = t3_retry
    assert (
        system_alerts.report_system_failure(
            **fields,
            run_id="r4",
            rc=-1,
            first_error_at=t1.isoformat(),
            opend_login_state="unknown",
            incident_id=t1.isoformat(),
        )
        == "suppressed"
    )
    data4, _w4, _m4 = incidents_mod.list_incidents(
        repo_root=REPO, runtime_root=rt, since=cursor3, include_resolved=True
    )
    assert data4["count"] == 0
    assert data4["next_cursor"] == cursor3


def test_review_p1_5_cross_source_state_arbitration_uses_actual_observation_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Direction A: S1 recovered at 02:00, S2 failed LATER at 03:00 -> active in BOTH default & --include-resolved, count=1!
    rt_a = tmp_path / "dir_a"
    state_a = rt_a / "output_shared" / "state"
    _write_json(rt_a / "config.us.json", {})
    _write_json(
        state_a / "system_alerts.json",
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_a / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T03:00:00Z",
        },
    )

    rc_def_a, env_def_a = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch
    )
    assert rc_def_a == 0
    assert env_def_a["data"]["count"] == 1
    assert env_def_a["data"]["incidents"][0]["state"] == "active"
    assert env_def_a["data"]["incidents"][0]["occurrence_count"] == 1
    assert env_def_a["data"]["incidents"][0]["error_reason"] == "stage=child_exit; rc=2"

    rc_res_a, env_res_a = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_res_a == 0
    assert env_res_a["data"]["count"] == 1
    ev_a = env_res_a["data"]["incidents"][0]
    assert ev_a["state"] == "active"
    assert ev_a["occurrence_count"] == 1
    assert ev_a["error_reason"] == "stage=child_exit; rc=2"
    assert ev_a["occurred_at"] == "2026-12-26T02:00:00.000001Z"

    # Direction B: S2 failed EARLIER at 01:00, S1 recovered LATER at 02:00 -> 0 active by default, resolved with --include-resolved!
    rt_b = tmp_path / "dir_b"
    state_b = rt_b / "output_shared" / "state"
    _write_json(rt_b / "config.us.json", {})
    _write_json(
        state_b / "system_alerts.json",
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_b / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:00:00Z",
        },
    )

    rc_def_b, env_def_b = _run_cli(
        ["--runtime-root", str(rt_b), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch
    )
    assert rc_def_b == 0
    assert env_def_b["data"]["count"] == 0

    rc_res_b, env_res_b = _run_cli(
        ["--runtime-root", str(rt_b), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_res_b == 0
    assert env_res_b["data"]["count"] == 1
    ev_b = env_res_b["data"]["incidents"][0]
    assert ev_b["state"] == "resolved"
    assert ev_b["occurrence_count"] == 1
    assert ev_b["occurred_at"] == "2026-12-26T02:00:00.000000Z"


def test_review_p1_6_readback_target_accuracy_for_hk_config_custom_shared_state_and_profile_configs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # (a) Dual-market runtime root + explicit --config-path config.hk.json + market-less event -> preserves hk & --config-path!
    dual_rt = tmp_path / "dual_rt"
    _write_json(dual_rt / "config.us.json", {})
    hk_cfg = _write_json(dual_rt / "config.hk.json", {})
    _write_json(
        dual_rt / "output_shared" / "state" / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T01:00:00Z"},
    )
    rc_a, env_a = _run_cli(
        ["incidents", "list", "--config-path", str(hk_cfg), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_a == 0
    cmd_a = env_a["data"]["incidents"][0]["suggested_readback_cmd"]
    assert f"--config-key hk --config-path {hk_cfg.resolve()}" in cmd_a

    # (b) Custom profile paths.shared_state_dir outside <runtime_root>/output_shared/state ->
    # quality readback MUST NOT point to wrong <runtime_root>, emits explicit placeholder + warning!
    ext_rt = tmp_path / "ext_rt"
    ext_state = tmp_path / "external_shared_dir"
    _write_json(ext_rt / "config.us.json", {})
    _write_json(
        ext_state / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-26T01:05:00Z",
            datasets=[
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="untrusted",
                    as_of_utc="2026-12-26T01:05:00Z",
                    checks=[
                        check_result(
                            check_id="OM-POS-002",
                            status="fail",
                            scope={"account": "lx", "market": "us"},
                            observed_at_utc="2026-12-26T01:05:00Z",
                            reason_code="POSITION_DIVERGENCE_PERSISTENT",
                            message="div",
                        )
                    ],
                )
            ],
        ),
    )
    ext_profile = _write_json(
        ext_rt / "service.profile.json",
        {"runtime_root": str(ext_rt), "paths": {"shared_state_dir": str(ext_state)}},
    )
    rc_b, env_b = _run_cli(
        ["incidents", "list", "--profile-path", str(ext_profile), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_b == 0
    cmd_b = env_b["data"]["incidents"][0]["suggested_readback_cmd"]
    assert str(ext_rt) not in cmd_b
    assert "--runtime-root <shared-state-runtime-root> quality status" in cmd_b
    assert any(w.startswith("readback_custom_shared_state_unsupported:") for w in env_b["warnings"])
    assert str(ext_state) not in json.dumps(env_b["warnings"])

    # (c) Profile declaring custom config_paths.us passes --config-path to receipts readback & executes offline!
    cfg_inst = tmp_path / "cfg_inst"
    custom_cfg_dir = tmp_path / "custom_configs"
    cfg_inst.mkdir()
    custom_cfg_dir.mkdir()
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=custom_cfg_dir / "config.yaml",
        runtime_output_dir=custom_cfg_dir,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    custom_us_cfg = custom_cfg_dir / "config.us.json"
    _write_json(
        cfg_inst / "output_shared" / "state" / "system_alerts.json",
        {
            "rcpt": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:02:00Z",
                "unit": "options-monitor-trade-intake-lx.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
            }
        },
    )
    custom_profile = _write_json(
        cfg_inst / "service.profile.json",
        {
            "runtime_root": str(cfg_inst),
            "markets": ["us"],
            "config_paths": {"us": str(custom_us_cfg)},
        },
    )
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    rc_c, env_c = _run_cli(
        ["incidents", "list", "--profile-path", str(custom_profile), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_c == 0
    cmd_c = env_c["data"]["incidents"][0]["suggested_readback_cmd"]
    assert f"--config-path {custom_us_cfg.resolve()}" in cmd_c
    rb_rc, rb_payload = _run_cli(shlex.split(cmd_c)[1:], capsys=capsys, monkeypatch=monkeypatch)
    assert rb_rc == 0
    assert rb_payload["ok"] is True


def test_review_p1_7_isolation_corrupt_runtime_profile_and_empty_repo_state_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.application import incidents as incidents_mod
    from src.application.platform_profile import PlatformProfile

    # (a) Isolation mode (allow_default_profile_probe=False / --no-local-env-file) MUST NOT read repo_root/service.profile.json!
    iso_repo = tmp_path / "iso_repo"
    iso_repo.mkdir()
    (iso_repo / "VERSION").write_text("4.6.119\n", encoding="utf-8")
    ext_state = tmp_path / "ext_state"
    _write_json(
        ext_state / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T01:00:00Z"},
    )
    _write_json(
        iso_repo / "service.profile.json",
        {"runtime_root": str(tmp_path / "ext_rt"), "paths": {"shared_state_dir": str(ext_state)}},
    )
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    fake_home = tmp_path / "home_iso"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    data_a, warnings_a, _meta_a = incidents_mod.list_incidents(
        repo_root=iso_repo, allow_default_profile_probe=False
    )
    assert data_a["count"] == 0
    assert any(w.startswith("repo_service_profile_skipped:") for w in warnings_a)
    assert str(iso_repo) not in json.dumps(warnings_a)
    assert str(ext_state) not in json.dumps(warnings_a)

    # (b) Explicit --runtime-root with corrupt service.profile.json + existing empty state dir ->
    # preserves --runtime-root AND emits explicit runtime_service_profile_unreadable warning (never silent count=0 warnings=[]).
    bad_prof_rt = tmp_path / "bad_prof_rt"
    (bad_prof_rt / "output_shared" / "state").mkdir(parents=True)
    (bad_prof_rt / "service.profile.json").write_text("{broken json", encoding="utf-8")
    rc_b, env_b = _run_cli(
        ["--runtime-root", str(bad_prof_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_b == 0
    assert env_b["data"]["count"] == 0
    assert any(w.startswith("runtime_service_profile_unreadable:") for w in env_b["warnings"])
    assert str(bad_prof_rt) not in json.dumps(env_b["warnings"])

    # (c) Empty repo_root/output_shared/state dir while platform default service.profile.json exists ->
    # does NOT silently switch instances AND does NOT return silent count=0 warnings=[]!
    empty_state_repo = tmp_path / "empty_state_repo"
    (empty_state_repo / "output_shared" / "state").mkdir(parents=True)
    (empty_state_repo / "VERSION").write_text("4.6.119\n", encoding="utf-8")

    plat_root = tmp_path / "plat_root"
    _write_json(
        plat_root / "output_shared" / "state" / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T01:00:00Z"},
    )
    _write_json(plat_root / "service.profile.json", {"runtime_root": str(plat_root)})
    fake_plat = PlatformProfile(
        platform="linux",
        system="Linux",
        service_target="systemd",
        default_install_prefix=tmp_path / "apps",
        default_runtime_root=plat_root,
        default_env_file=tmp_path / "etc" / "options-monitor.env",
        local_env_file=Path(".env/options-monitor.env"),
        prerequisite_hints=(),
        service_notes=(),
    )
    monkeypatch.setattr(incidents_mod, "current_platform_profile", lambda: fake_plat)
    data_c, warnings_c, meta_c = incidents_mod.list_incidents(
        repo_root=empty_state_repo, allow_default_profile_probe=True
    )
    assert data_c["count"] == 0
    assert meta_c["runtime_root_source"] == "repo_default"
    assert any(w.startswith("runtime_state_source_ambiguous:") for w in warnings_c)
    assert str(plat_root) not in json.dumps(warnings_c)
    assert str(empty_state_repo) not in json.dumps(warnings_c)


def test_r2_p1_1_cross_source_reopen_cursor_continuity_and_retry_stability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """01:00 S1 fail -> 02:00 S1 recover -> 03:00 S2 fail (both default & --include-resolved hit 1) -> 03:05 S2 retry (0)."""
    rt = tmp_path / "r2_p1_1"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    alerts_path = state_dir / "system_alerts.json"
    tick_path = state_dir / "current" / "tick_cron_last_result.us.current.json"

    # 1. 01:00 S1 failure -> take cursors for both default and --include-resolved consumers.
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    rc1_def, env1_def = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1_def == 0 and env1_def["data"]["count"] == 1
    cursor_def_1 = env1_def["data"]["next_cursor"]

    rc1_res, env1_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc1_res == 0 and env1_res["data"]["count"] == 1
    cursor_res_1 = env1_res["data"]["next_cursor"]

    # 2. 02:00 S1 recovery.
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    rc2_res, env2_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--since", cursor_res_1, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2_res == 0 and env2_res["data"]["count"] == 1
    assert env2_res["data"]["incidents"][0]["state"] == "resolved"
    cursor_res_2 = env2_res["data"]["next_cursor"]

    # 3. 03:00 S2 failure -> BOTH default (since 01:00) AND --include-resolved (since 02:00) MUST hit 1 active incident!
    _write_json(
        tick_path,
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T03:00:00Z",
        },
    )
    rc3_def, env3_def = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cursor_def_1, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc3_def == 0 and env3_def["data"]["count"] == 1
    assert env3_def["data"]["incidents"][0]["state"] == "active"
    assert env3_def["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:00:00.000001Z"
    cursor_def_3 = env3_def["data"]["next_cursor"]

    rc3_res, env3_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--since", cursor_res_2, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc3_res == 0 and env3_res["data"]["count"] == 1
    assert env3_res["data"]["incidents"][0]["state"] == "active"
    assert env3_res["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:00:00.000001Z"
    cursor_res_3 = env3_res["data"]["next_cursor"]

    # 4. 03:05 S2 pure retry (same day, same failure) -> BOTH modes MUST return 0 past cursor (zero retry spam)!
    _write_json(
        tick_path,
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T03:05:00Z",
        },
    )
    rc4_def, env4_def = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cursor_def_3, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc4_def == 0 and env4_def["data"]["count"] == 0 and env4_def["data"]["next_cursor"] == cursor_def_3

    rc4_res, env4_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--since", cursor_res_3, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc4_res == 0 and env4_res["data"]["count"] == 0 and env4_res["data"]["next_cursor"] == cursor_res_3


def test_r2_p1_2_same_timestamp_active_wins_and_cross_account_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Case A: Same account/stage/code with S1 recovered at EXACT 02:00 and S2 failed at EXACT 02:00 -> active/rc=2 wins!
    rt_tie = tmp_path / "r2_p1_2_tie"
    _write_json(rt_tie / "config.us.json", {})
    _write_json(
        rt_tie / "output_shared" / "state" / "system_alerts.json",
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        rt_tie / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T02:00:00Z",
        },
    )
    tie_cursors: dict[bool, str] = {}
    for inc_res, extra in ((False, []), (True, ["--include-resolved"])):
        rc, env = _run_cli(
            ["--runtime-root", str(rt_tie), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 1
        ev = env["data"]["incidents"][0]
        assert ev["state"] == "active"
        assert ev["error_reason"] == "stage=child_exit; rc=2"
        tie_cursors[inc_res] = env["data"]["next_cursor"]

    # R6 P2: Pure retry 5 minutes later (02:05) after same-timestamp (02:00) S1 recovery + S2 failure
    # MUST NOT treat recovered_at == prev_event_dt as a new recovery or duplicate on incremental poll!
    import io
    from src.application import tick_cron as tick_cron_mod

    class _TieRetryDatetime(datetime):
        current = datetime(2026, 12, 26, 2, 5, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _TieRetryDatetime)
    tie_plan = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx"],
        config_path=str(rt_tie / "config.us.json"),
        no_send=True,
    )
    tick_cron_mod._record_failure(
        base=rt_tie,
        run_id="tie-retry-0205",
        plan=tie_plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="retry after same-timestamp tie",
        stderr=io.StringIO(),
        cwd=rt_tie,
    )
    tie_snap = json.loads(
        (rt_tie / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json").read_text(
            encoding="utf-8"
        )
    )
    assert tie_snap["episode_started_at"] == "2026-12-26T00:00:00+00:00"
    for inc_res, extra in ((False, []), (True, ["--include-resolved"])):
        rc_retry, env_retry = _run_cli(
            ["--runtime-root", str(rt_tie), "incidents", "list", "--since", tie_cursors[inc_res], *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc_retry == 0 and env_retry["data"]["count"] == 0

    # Case B: Account lx recovered at 02:00 MUST NOT swallow different account sy failing at 01:30!
    rt_acct = tmp_path / "r2_p1_2_acct"
    _write_json(rt_acct / "config.us.json", {})
    _write_json(
        rt_acct / "output_shared" / "state" / "system_alerts.json",
        {
            "lx_rec": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        rt_acct / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["sy"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 3,
            "event_at_utc": "2026-12-26T01:30:00Z",
        },
    )
    rc_def, env_def = _run_cli(
        ["--runtime-root", str(rt_acct), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch
    )
    assert rc_def == 0
    assert env_def["data"]["count"] == 1
    assert env_def["data"]["incidents"][0]["account"] == "sy"
    assert env_def["data"]["incidents"][0]["state"] == "active"
    assert env_def["data"]["incidents"][0]["error_reason"] == "stage=child_exit; rc=3"


def test_r2_p1_3_same_fingerprint_services_never_cancel_each_other(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """feishu-ws 01:00 failed + worker 02:00 recovered under same v1 fingerprint -> stays active for feishu-ws ONLY."""
    rt = tmp_path / "r2_p1_3"
    _write_json(rt / "config.us.json", {})
    alerts_path = rt / "output_shared" / "state" / "system_alerts.json"
    _write_json(
        alerts_path,
        {
            "feishu": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "first_error_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
            "worker": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-worker.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 2,
            },
        },
    )
    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 1
        ev = env["data"]["incidents"][0]
        assert ev["state"] == "active"
        assert ev["occurrence_count"] == 1
        assert ev["error_reason"] == "unit=options-monitor-feishu-ws.service; stage=unit_failed; rc=1"

    # Once feishu-ws ALSO recovers at 03:00, default returns 0 and --include-resolved returns resolved @ 03:00.
    alerts = json.loads(alerts_path.read_text(encoding="utf-8"))
    alerts["feishu"]["status"] = "recovered"
    alerts["feishu"]["recovered_at"] = "2026-12-26T03:00:00Z"
    _write_json(alerts_path, alerts)

    rc_def, env_def = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc_def == 0 and env_def["data"]["count"] == 0

    rc_res, env_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_res == 0 and env_res["data"]["count"] == 1
    assert env_res["data"]["incidents"][0]["state"] == "resolved"
    assert env_res["data"]["incidents"][0]["occurred_at"] == "2026-12-26T03:00:00.000000Z"


def test_r2_p1_4_status_readback_beats_conflicting_om_runtime_root_and_custom_profile_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Build two real instances A (hk) and B (us) to prove OM_RUNTIME_ROOT=B never hijacks readback for A!
    inst_a = tmp_path / "inst_a"
    inst_b = tmp_path / "inst_b"
    custom_cfg_dir = tmp_path / "custom_hk_cfg"
    for d in (inst_a, inst_b, custom_cfg_dir):
        d.mkdir()

    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=inst_a / "config.yaml",
        runtime_output_dir=inst_a,
        markets=["hk"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        hk_symbols=["00700"],
        symbol_policies={"00700": {"strategy": "csp", "csp_max_strike": 300}},
    )
    init_yaml_config(
        account_label="sy",
        repo_root=REPO,
        output_config_yaml_path=inst_b / "config.yaml",
        runtime_output_dir=inst_b,
        markets=["us"],
        futu_acc_id="54321",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    init_yaml_config(
        account_label="qa",
        repo_root=REPO,
        output_config_yaml_path=custom_cfg_dir / "config.yaml",
        runtime_output_dir=custom_cfg_dir,
        markets=["hk"],
        futu_acc_id="67890",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        hk_symbols=["00700"],
        symbol_policies={"00700": {"strategy": "csp", "csp_max_strike": 300}},
    )
    SQLiteOptionPositionsRepository(inst_a / "output_shared" / "state" / "option_positions.sqlite3")
    SQLiteOptionPositionsRepository(inst_b / "output_shared" / "state" / "option_positions.sqlite3")
    # Distinct projection_verify markers in A (ok=True) vs B (ok=False) prove which instance `om status` actually reads!
    _write_json(
        inst_a / "output_shared" / "state" / "option_positions" / "current" / "projection_verify.latest.json",
        {"ok": True, "generated_at_utc": "2026-12-26T00:30:00Z"},
    )
    _write_json(
        inst_b / "output_shared" / "state" / "option_positions" / "current" / "projection_verify.latest.json",
        {"ok": False, "generated_at_utc": "2026-12-26T00:30:00Z"},
    )
    _write_json(
        inst_a / "output_shared" / "state" / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T01:00:00Z"},
    )

    # (a) config.hk.json in A while OM_RUNTIME_ROOT=B (run WITHOUT --no-local-env-file to avoid masking env conflict!).
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rc_a = cli_main.main(["incidents", "list", "--config-path", str(inst_a / "config.hk.json"), "--json"])
    env_a = json.loads(capsys.readouterr().out)
    assert rc_a == 0
    cmd_a = env_a["data"]["incidents"][0]["suggested_readback_cmd"]
    assert f"--runtime-root {inst_a.resolve()}" in cmd_a
    assert f"--config-path {(inst_a / 'config.hk.json').resolve()}" in cmd_a

    # Execute cmd_a directly WITHOUT --no-local-env-file while OM_RUNTIME_ROOT=B is STILL set!
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rb_rc_a = cli_main.main(shlex.split(cmd_a)[1:])
    rb_a = json.loads(capsys.readouterr().out)
    assert rb_rc_a == 0 and rb_a["ok"] is True
    assert rb_a["data"]["config"]["config_key"] == "hk"
    assert rb_a["data"]["config"]["accounts"] == ["lx"]
    assert rb_a["data"]["projection_verify"]["exists"] is True
    assert rb_a["data"]["projection_verify"]["ok"] is True

    # (b) Explicit --runtime-root A with profile.config_paths.hk pointing to custom_hk_cfg/config.hk.json!
    (inst_a / "config.hk.json").unlink()
    custom_hk_cfg = custom_cfg_dir / "config.hk.json"
    _write_json(
        inst_a / "service.profile.json",
        {
            "runtime_root": str(inst_a),
            "markets": ["hk"],
            "config_paths": {"hk": str(custom_hk_cfg)},
        },
    )
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rc_b = cli_main.main(["--runtime-root", str(inst_a), "incidents", "list", "--json"])
    env_b = json.loads(capsys.readouterr().out)
    assert rc_b == 0
    cmd_b = env_b["data"]["incidents"][0]["suggested_readback_cmd"]
    assert f"--runtime-root {inst_a.resolve()}" in cmd_b
    assert f"--config-path {custom_hk_cfg.resolve()}" in cmd_b

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rb_rc_b = cli_main.main(shlex.split(cmd_b)[1:])
    rb_b = json.loads(capsys.readouterr().out)
    assert rb_rc_b == 0 and rb_b["ok"] is True
    assert rb_b["data"]["config"]["accounts"] == ["qa"]
    assert rb_b["data"]["projection_verify"]["exists"] is True
    assert rb_b["data"]["projection_verify"]["ok"] is True

    # (c) Relative shared_state_dir in service.profile.json resolves against repo_root (matching `om status`).
    from src.application import incidents as incidents_mod

    rel_repo = tmp_path / "rel_repo"
    rel_state = rel_repo / "rel_shared_state"
    rel_prof_dir = tmp_path / "rel_prof_dir"
    _write_json(
        rel_state / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T02:00:00Z"},
    )
    rel_profile = _write_json(
        rel_prof_dir / "service.profile.json",
        {"runtime_root": str(rel_prof_dir), "paths": {"shared_state_dir": "rel_shared_state"}},
    )
    data_c, _w_c, _m_c = incidents_mod.list_incidents(repo_root=rel_repo, profile_path=rel_profile)
    assert [ev["error_code"] for ev in data_c["incidents"]] == ["OPEND_NEEDS_PHONE_VERIFY"]


def test_r2_p1_5_and_p2_1_akia_opaque_token_path_redaction_and_empty_explicit_state_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # P1-5: Path segments with AKIA+16 uppercase chars or 36-char mixed opaque string MUST be redacted!
    akia_seg = "AKIA" + "ABCDEFGHIJKLMNOP"
    opaque_36 = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    for bad_seg in (akia_seg, opaque_36):
        rt = tmp_path / bad_seg / "rt"
        _write_json(rt / "config.us.json", {})
        _write_json(
            rt / "output_shared" / "state" / "opend_phone_verify_pending.json",
            {"pending": True, "detected_at_utc": "2026-12-26T01:00:00Z"},
        )
        rc, env = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        serialized = json.dumps(env, ensure_ascii=False)
        assert bad_seg not in serialized
        assert "--runtime-root <runtime-root>" in env["data"]["incidents"][0]["suggested_readback_cmd"]
        assert any(w.startswith("readback_locator_redacted:") for w in env["warnings"])

    # P2-1: Explicit --runtime-root with existing EMPTY state dir and no profile emits shared_state_dir_empty warning!
    empty_explicit_rt = tmp_path / "empty_explicit_rt"
    (empty_explicit_rt / "output_shared" / "state").mkdir(parents=True)
    rc_e, env_e = _run_cli(
        ["--runtime-root", str(empty_explicit_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_e == 0
    assert env_e["data"]["count"] == 0
    assert any(w.startswith("shared_state_dir_empty:") for w in env_e["warnings"])
    assert str(empty_explicit_rt) not in json.dumps(env_e["warnings"])


def test_r3_p1_1_active_s1_never_swallows_s2_of_different_account_or_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Active S1 deduplicates S2 ONLY on exact (market, error_code, account, stage)."""
    # Case A: different account (S1: lx/child_exit, S2: sy/child_exit) -> BOTH must appear.
    rt_acc = tmp_path / "r3_p1_1_acc"
    state_acc = rt_acc / "output_shared" / "state"
    _write_json(rt_acc / "config.us.json", {})
    _write_json(
        state_acc / "system_alerts.json",
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_acc / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["sy"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T01:30:00Z",
        },
    )
    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt_acc), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 2
        assert {ev["account"] for ev in env["data"]["incidents"]} == {"lx", "sy"}

    # Case B: different stage (S1: lx/child_exit, S2: lx/preflight) -> BOTH must appear.
    rt_stage = tmp_path / "r3_p1_1_stage"
    state_stage = rt_stage / "output_shared" / "state"
    _write_json(rt_stage / "config.us.json", {})
    _write_json(
        state_stage / "system_alerts.json",
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_stage / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "preflight",
            "rc": 3,
            "event_at_utc": "2026-12-26T01:30:00Z",
        },
    )
    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt_stage), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 2
        reasons = {ev["error_reason"] for ev in env["data"]["incidents"]}
        assert any("stage=child_exit" in (r or "") for r in reasons)
        assert any("stage=preflight" in (r or "") for r in reasons)


def test_r3_p1_2_tick_cron_episode_started_at_survives_intervening_cursor_without_retry_spam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """01:00 S1 fail -> 02:00 S1 recover -> 02:30 other worker advances cursor -> 03:00 S2 reopen hits 1 -> 03:05 S2 retry hits 0."""
    import io
    from src.application import tick_cron as tick_cron_mod

    rt = tmp_path / "r3_p1_2"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    alerts_path = state_dir / "system_alerts.json"

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)

    plan = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx"],
        config_path=str(rt / "config.us.json"),
        no_send=True,
    )

    # 1. 01:00 S1 fails + S2 initial failure recorded.
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    tick_cron_mod._record_failure(
        base=rt,
        run_id="run-1",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=1,
        message="initial fail",
        stderr=io.StringIO(),
        cwd=rt,
    )
    rc1_d, env1_d = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    rc1_r, env1_r = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc1_d == 0 and env1_d["data"]["count"] == 1
    assert rc1_r == 0 and env1_r["data"]["count"] == 1

    # 2. 02:00 S1 recovers AND 02:30 another service fails -> advances cursors to 02:30!
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_other": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:30:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    rc2_d, env2_d = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env1_d["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc2_r, env2_r = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env1_r["data"]["next_cursor"], "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2_d == 0 and [ev["error_code"] for ev in env2_d["data"]["incidents"]] == ["SERVICE_TERMINAL_FAILURE"]
    assert rc2_r == 0 and [ev["error_code"] for ev in env2_r["data"]["incidents"]] == [
        "TICK_EXEC_FAILED",
        "SERVICE_TERMINAL_FAILURE",
    ]
    cur2_d = env2_d["data"]["next_cursor"]
    cur2_r = env2_r["data"]["next_cursor"]

    # 3. 03:00 S2 fails again via tick_cron._record_failure -> episode_started_at advances to 03:00 (beats 02:30 cursor!).
    _FakeDatetime.current = datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="run-3",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="reopened fail",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap3 = json.loads((state_dir / "current" / "tick_cron_last_result.us.current.json").read_text(encoding="utf-8"))
    assert snap3["episode_started_at"] == "2026-12-26T03:00:00+00:00"

    rc3_d, env3_d = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur2_d, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc3_r, env3_r = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur2_r, "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc3_d == 0 and env3_d["data"]["count"] == 1
    assert rc3_r == 0 and env3_r["data"]["count"] == 1
    for env3 in (env3_d, env3_r):
        ev = env3["data"]["incidents"][0]
        assert ev["error_code"] == "TICK_EXEC_FAILED"
        assert ev["state"] == "active"
        assert ev["occurred_at"] == "2026-12-26T03:00:00.000000Z"

    # 4. 03:05 S2 pure retry -> episode_started_at MUST remain 03:00 -> incremental poll returns 0!
    _FakeDatetime.current = datetime(2026, 12, 26, 3, 5, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="run-4",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="pure retry",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap4 = json.loads((state_dir / "current" / "tick_cron_last_result.us.current.json").read_text(encoding="utf-8"))
    assert snap4["episode_started_at"] == "2026-12-26T03:00:00+00:00"
    assert snap4["event_at_utc"] == "2026-12-26T03:05:00+00:00"

    rc4_d, env4_d = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env3_d["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc4_r, env4_r = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env3_r["data"]["next_cursor"], "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc4_d == 0 and env4_d["data"]["count"] == 0
    assert rc4_r == 0 and env4_r["data"]["count"] == 0

    # 5. 03:10 S2 stage change -> resets episode_started_at to 03:10 -> incremental poll observes 1!
    _FakeDatetime.current = datetime(2026, 12, 26, 3, 10, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="run-5",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="preflight",
        rc=3,
        message="stage changed",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap5 = json.loads((state_dir / "current" / "tick_cron_last_result.us.current.json").read_text(encoding="utf-8"))
    assert snap5["episode_started_at"] == "2026-12-26T03:10:00+00:00"
    rc5, env5 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env4_d["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc5 == 0 and env5["data"]["count"] == 1
    assert env5["data"]["incidents"][0]["occurred_at"] == "2026-12-26T03:10:00.000000Z"


def test_r3_p1_4_redacted_service_units_isolated_by_opaque_sub_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two service units whose display names redact to empty still arbitrate independently without leaking raw names."""
    rt = tmp_path / "r3_p1_4"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    alerts_path = state_dir / "system_alerts.json"

    _write_json(
        alerts_path,
        {
            "svc_a": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "worker-lx123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
            "svc_b": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "worker-sy123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )

    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 1
        ev = env["data"]["incidents"][0]
        assert ev["state"] == "active"
        assert ev["occurred_at"] == "2026-12-26T01:00:00.000000Z"
        assert ev["occurrence_count"] == 1
        serialized = json.dumps(env, ensure_ascii=False)
        assert "123456" not in serialized
        assert "worker-lx" not in serialized
        assert "worker-sy" not in serialized
        assert "sub_key" not in serialized

    # Once svc_a also recovers at 03:00, default returns 0 and --include-resolved returns resolved.
    _write_json(
        alerts_path,
        {
            "svc_a": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T03:00:00Z",
                "unit": "worker-lx123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
            "svc_b": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "worker-sy123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    rc_def, env_def = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch
    )
    rc_res, env_res = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_def == 0 and env_def["data"]["count"] == 0
    assert rc_res == 0 and env_res["data"]["count"] == 1
    assert env_res["data"]["incidents"][0]["state"] == "resolved"
    assert env_res["data"]["incidents"][0]["occurred_at"] == "2026-12-26T03:00:00.000000Z"


def test_r3_p2_1_and_p2_2_combined_runtime_root_config_path_and_relative_profile_config_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P2-1: --runtime-root + --config-path preserves matching --config-path in status & receipts;
    P2-2: --profile-path with relative config_paths passes unified resolved absolute --config-path to status & receipts."""
    # P2-1 setup: inst_a runtime root + custom_cfg/config.hk.json + conflicting OM_RUNTIME_ROOT=inst_b
    inst_a = tmp_path / "inst_a"
    inst_b = tmp_path / "inst_b"
    custom_dir = tmp_path / "custom_hk"
    for d in (inst_a, inst_b, custom_dir):
        d.mkdir()
    init_yaml_config(
        account_label="qa",
        repo_root=REPO,
        output_config_yaml_path=custom_dir / "config.yaml",
        runtime_output_dir=custom_dir,
        markets=["hk"],
        futu_acc_id="67890",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        hk_symbols=["00700"],
        symbol_policies={"00700": {"strategy": "csp", "csp_max_strike": 300}},
    )
    SQLiteOptionPositionsRepository(inst_a / "output_shared" / "state" / "option_positions.sqlite3")
    _write_json(
        inst_a / "output_shared" / "state" / "option_positions" / "current" / "projection_verify.latest.json",
        {"ok": True, "generated_at_utc": "2026-12-26T00:30:00Z"},
    )
    _write_json(
        inst_a / "output_shared" / "state" / "system_alerts.json",
        {
            "hk_tick": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-hk.service",
                "market": "hk",
                "account": "qa",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "hk_receipt": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:05:00Z",
                "unit": "options-monitor-trade-intake-qa.service",
                "market": "hk",
                "account": "qa",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
                "rc": 1,
            },
            "us_tick": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:10:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
        },
    )
    custom_hk_cfg = (custom_dir / "config.hk.json").resolve()
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rc_comb = cli_main.main(
        ["--runtime-root", str(inst_a), "incidents", "list", "--config-path", str(custom_hk_cfg), "--json"]
    )
    env_comb = json.loads(capsys.readouterr().out)
    assert rc_comb == 0
    by_code_acc = {(ev["error_code"], ev["account"]): ev["suggested_readback_cmd"] for ev in env_comb["data"]["incidents"]}
    hk_status_cmd = by_code_acc[("TICK_EXEC_FAILED", "qa")]
    hk_receipt_cmd = by_code_acc[("TRADE_RECEIPT_UNCONFIRMED", "qa")]
    us_status_cmd = by_code_acc[("TICK_EXEC_FAILED", "lx")]

    assert f"--runtime-root {inst_a.resolve()}" in hk_status_cmd
    assert f"--config-path {custom_hk_cfg}" in hk_status_cmd
    assert f"--runtime-root {inst_a.resolve()}" in hk_receipt_cmd
    assert f"--config-path {custom_hk_cfg}" in hk_receipt_cmd
    # Non-matching market (us) must NOT inherit config.hk.json!
    assert str(custom_hk_cfg) not in us_status_cmd

    # Executing hk_status_cmd directly while OM_RUNTIME_ROOT=inst_b reads qa config + inst_a state!
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rb_rc = cli_main.main(shlex.split(hk_status_cmd)[1:])
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_rc == 0 and rb_out["ok"] is True
    assert rb_out["data"]["config"]["accounts"] == ["qa"]
    assert rb_out["data"]["projection_verify"]["ok"] is True

    # P2-2 setup: --profile-path A/service.profile.json with RELATIVE config_paths.us = "cfg/config.us.json"
    prof_rt = tmp_path / "prof_rel_cfg"
    cfg_sub = prof_rt / "cfg"
    cfg_sub.mkdir(parents=True)
    init_yaml_config(
        account_label="relacct",
        repo_root=REPO,
        output_config_yaml_path=cfg_sub / "config.yaml",
        runtime_output_dir=cfg_sub,
        markets=["us"],
        futu_acc_id="13579",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    SQLiteOptionPositionsRepository(prof_rt / "output_shared" / "state" / "option_positions.sqlite3")
    _write_json(
        prof_rt / "output_shared" / "state" / "system_alerts.json",
        {
            "us_tick": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "relacct",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "us_receipt": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-trade-intake-relacct.service",
                "market": "us",
                "account": "relacct",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
                "rc": 1,
            },
        },
    )
    rel_profile = _write_json(
        prof_rt / "service.profile.json",
        {
            "runtime_root": str(prof_rt),
            "markets": ["us"],
            "config_paths": {"us": "cfg/config.us.json"},
        },
    )
    expected_abs_us_cfg = (prof_rt / "cfg" / "config.us.json").resolve()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rc_p2 = cli_main.main(["incidents", "list", "--profile-path", str(rel_profile), "--json"])
    env_p2 = json.loads(capsys.readouterr().out)
    assert rc_p2 == 0
    cmds_p2 = {ev["error_code"]: ev["suggested_readback_cmd"] for ev in env_p2["data"]["incidents"]}
    assert f"--config-path {expected_abs_us_cfg}" in cmds_p2["TICK_EXEC_FAILED"]
    assert f"--profile-path {rel_profile.resolve()}" in cmds_p2["TICK_EXEC_FAILED"]
    assert f"--config-path {expected_abs_us_cfg}" in cmds_p2["TRADE_RECEIPT_UNCONFIRMED"]

    # Execute status readback directly from repo CWD -> succeeds with relacct (no relative path mismatch!).
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst_b))
    rb_rc2 = cli_main.main(shlex.split(cmds_p2["TICK_EXEC_FAILED"])[1:])
    rb_out2 = json.loads(capsys.readouterr().out)
    assert rb_rc2 == 0 and rb_out2["ok"] is True
    assert rb_out2["data"]["config"]["accounts"] == ["relacct"]

    # Unsafe relative config_paths segment -> redacted placeholder + warning on BOTH status and receipts!
    bad_dir_seg = "AKIA" + "ZYXWVUTSRQPONMLK"
    unsafe_prof_rt = tmp_path / "unsafe_rel_prof"
    (unsafe_prof_rt / bad_dir_seg).mkdir(parents=True)
    _write_json(unsafe_prof_rt / bad_dir_seg / "config.us.json", {})
    _write_json(
        unsafe_prof_rt / "output_shared" / "state" / "system_alerts.json",
        {
            "us_tick": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "us_receipt": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-trade-intake-lx.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_RECEIPT_UNCONFIRMED",
                "stage": "receipt_delivery",
                "rc": 1,
            },
        },
    )
    unsafe_prof = _write_json(
        unsafe_prof_rt / "service.profile.json",
        {
            "runtime_root": str(unsafe_prof_rt),
            "markets": ["us"],
            "config_paths": {"us": f"{bad_dir_seg}/config.us.json"},
        },
    )
    rc_u, env_u = _run_cli(
        ["incidents", "list", "--profile-path", str(unsafe_prof), "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_u == 0
    serialized_u = json.dumps(env_u, ensure_ascii=False)
    assert bad_dir_seg not in serialized_u
    cmds_u = {ev["error_code"]: ev["suggested_readback_cmd"] for ev in env_u["data"]["incidents"]}
    assert "--config-path <config-path>" in cmds_u["TICK_EXEC_FAILED"]
    assert "--config-path <config-path>" in cmds_u["TRADE_RECEIPT_UNCONFIRMED"]
    assert any(w.startswith("readback_locator_redacted:") for w in env_u["warnings"])


def test_r4_p1_1_s1_and_quality_rt_checks_block_multi_segment_alnum_unit_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-segment spoofed unit name never leaks via S1 or RT-OM-001/003 error_reason."""
    spoofed_body = "_".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    spoofed_svc = f"options-monitor-{spoofed_body}.service"
    spoofed_tmr = f"options-monitor-{spoofed_body}.timer"

    rt = tmp_path / "r4_p1_1"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    _write_json(
        state_dir / "system_alerts.json",
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": spoofed_svc,
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_dir / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-26T01:05:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="Inactive service",
                    observed={"inactive_services": [spoofed_svc, "options-monitor-feishu-ws.service"]},
                ),
                check_result(
                    check_id="RT-OM-003",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="TIMER_INACTIVE",
                    message="Inactive timer",
                    observed={"inactive_timers": [spoofed_tmr, "options-monitor-tick-us.timer"]},
                ),
            ],
        ),
    )
    rc, env = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc == 0
    serialized = json.dumps(env, ensure_ascii=False)
    assert "kqwvz" not in serialized
    assert "tnfqp" not in serialized
    by_code = {ev["error_code"]: ev["error_reason"] for ev in env["data"]["incidents"]}
    assert by_code["OM_SERVICE_INACTIVE"] == "inactive_services=options-monitor-feishu-ws.service"
    assert by_code["TIMER_INACTIVE"] == "inactive_timers=options-monitor-tick-us.timer"
    assert by_code["SERVICE_TERMINAL_FAILURE"] == "stage=unit_failed; rc=1"


def test_r4_p1_2_multi_account_s2_deduped_against_per_account_s1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-account S2 is suppressed when all accounts are covered by active S1,
    and narrows to the uncovered single account when partially covered (no duplicate account=null)."""
    # Case 1: Full coverage (S1 active covers both lx and sy; S2 has ["lx", "sy"]) -> exactly 2 events!
    rt_full = tmp_path / "r4_p1_2_full"
    state_full = rt_full / "output_shared" / "state"
    _write_json(rt_full / "config.us.json", {})
    _write_json(
        state_full / "system_alerts.json",
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_sy": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:01:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "sy",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
        },
    )
    _write_json(
        state_full / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx", "sy"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:02:00Z",
        },
    )
    rc_f, env_f = _run_cli(
        ["--runtime-root", str(rt_full), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_f == 0
    assert env_f["data"]["count"] == 2
    assert {ev["account"] for ev in env_f["data"]["incidents"]} == {"lx", "sy"}

    # Case 2: Partial coverage (S1 covers lx only; S2 has ["lx", "sy"]) -> 2 events: lx (S1) + sy (S2), NO account=null!
    rt_part = tmp_path / "r4_p1_2_part"
    state_part = rt_part / "output_shared" / "state"
    _write_json(rt_part / "config.us.json", {})
    _write_json(
        state_part / "system_alerts.json",
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_part / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx", "sy"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:02:00Z",
        },
    )
    rc_p, env_p = _run_cli(
        ["--runtime-root", str(rt_part), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_p == 0
    assert env_p["data"]["count"] == 2
    by_acc_p = {ev["account"]: ev for ev in env_p["data"]["incidents"]}
    assert set(by_acc_p) == {"lx", "sy"}
    assert by_acc_p["lx"]["source"] == "system_alerts"
    assert by_acc_p["sy"]["source"] == "tick_cron"
    # Verify sy keeps the exact same v1 fingerprint as single-account S1/S2 for sy.
    from domain.domain.incidents import compute_incident_fingerprint

    assert by_acc_p["sy"]["fingerprint"] == compute_incident_fingerprint(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:sy:stage:child_exit",
    )

    # Case 3: Partial coverage with >=2 uncovered (S1 covers lx; S2 has ["lx", "sy", "qa"]) -> lx + account=None.
    rt_multi = tmp_path / "r4_p1_2_multi"
    state_multi = rt_multi / "output_shared" / "state"
    _write_json(rt_multi / "config.us.json", {})
    _write_json(
        state_multi / "system_alerts.json",
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_multi / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx", "sy", "qa"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:02:00Z",
        },
    )
    rc_m, env_m = _run_cli(
        ["--runtime-root", str(rt_multi), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_m == 0
    assert env_m["data"]["count"] == 2
    assert {ev["account"] for ev in env_m["data"]["incidents"]} == {"lx", None}


def test_r4_p1_3_case_sensitive_and_non_service_trade_intake_sub_key_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(a) Case-distinct redacted services never cancel each other;
    (b) Non-tick trade_intake units sharing one v1 fingerprint never cancel each other."""
    # (a) worker-lx123456.service failed @ 01:00 vs Worker-lx123456.service recovered @ 02:00
    rt_case = tmp_path / "r4_p1_3_case"
    _write_json(rt_case / "config.us.json", {})
    _write_json(
        rt_case / "output_shared" / "state" / "system_alerts.json",
        {
            "lower": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "worker-lx123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
            "upper": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "Worker-lx123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt_case), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 1
        assert env["data"]["incidents"][0]["state"] == "active"
        assert env["data"]["incidents"][0]["occurred_at"] == "2026-12-26T01:00:00.000000Z"
        assert "123456" not in json.dumps(env, ensure_ascii=False)

    # (b) trade_intake category: two distinct redacted listener units under same v1 fingerprint
    rt_ti = tmp_path / "r4_p1_3_trade_intake"
    _write_json(rt_ti / "config.us.json", {})
    _write_json(
        rt_ti / "output_shared" / "state" / "system_alerts.json",
        {
            "ti_a": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-trade-intake-lx123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_INTAKE_UNAVAILABLE",
                "stage": "heartbeat",
                "rc": -1,
            },
            "ti_b": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-trade-intake-sy123456.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TRADE_INTAKE_UNAVAILABLE",
                "stage": "heartbeat",
                "rc": -1,
            },
        },
    )
    for extra in ([], ["--include-resolved"]):
        rc, env = _run_cli(
            ["--runtime-root", str(rt_ti), "incidents", "list", *extra, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc == 0
        assert env["data"]["count"] == 1
        assert env["data"]["incidents"][0]["state"] == "active"
        assert env["data"]["incidents"][0]["occurred_at"] == "2026-12-26T01:00:00.000000Z"
        assert "123456" not in json.dumps(env, ensure_ascii=False)


def test_r4_p2_1_and_p2_2_tick_cron_legacy_snapshot_day_anchor_and_overflow_timestamp_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P2-1: Upgrading from legacy S2 snapshot (without episode_started_at) preserves utc_day_start on pure retry;
    P2-2: Overflowing ISO timestamps in previous snapshot or system_alerts never abort _record_failure."""
    import io
    from src.application import tick_cron as tick_cron_mod

    # P2-2 direct check on _parse_iso_utc
    overflow_ts = "9999-12-31T23:59:59.999999-01:00"
    assert tick_cron_mod._parse_iso_utc(overflow_ts) is None

    rt = tmp_path / "r4_p2_1_2"
    state_dir = rt / "output_shared" / "state"
    tick_path = state_dir / "current" / "tick_cron_last_result.us.current.json"
    alerts_path = state_dir / "system_alerts.json"
    _write_json(rt / "config.us.json", {})

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 1, 35, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)
    plan = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx"],
        config_path=str(rt / "config.us.json"),
        no_send=True,
    )

    # P2-1: Write legacy S2 snapshot (no episode_started_at) @ 01:30 -> consumer polls & saves day-anchored cursor.
    _write_json(
        tick_path,
        {
            "status": "failed",
            "run_id": "legacy-1",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:30:00+00:00",
            "incomplete": [],
        },
    )
    rc_pre, env_pre = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_pre == 0 and env_pre["data"]["count"] == 1
    assert env_pre["data"]["incidents"][0]["occurred_at"] == "2026-12-26T00:00:00.000000Z"
    pre_cursor = env_pre["data"]["next_cursor"]

    # Upgraded _record_failure runs pure retry @ 01:35 -> MUST preserve utc_day_start (00:00) so NO one-time replay!
    tick_cron_mod._record_failure(
        base=rt,
        run_id="upgraded-retry",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=1,
        message="retry after upgrade",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap_retry = json.loads(tick_path.read_text(encoding="utf-8"))
    assert snap_retry["episode_started_at"] == "2026-12-26T00:00:00+00:00"
    rc_after, env_after = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", pre_cursor, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_after == 0 and env_after["data"]["count"] == 0

    # P2-2: Overflowing timestamps in prev snapshot AND system_alerts must NOT raise OverflowError or break write!
    _write_json(
        tick_path,
        {
            "status": "failed",
            "run_id": "bad-ts",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": overflow_ts,
            "episode_started_at": overflow_ts,
            "incomplete": [],
        },
    )
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "recovered",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "recovered_at": overflow_ts,
            }
        },
    )
    _FakeDatetime.current = datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC)
    stderr_buf = io.StringIO()
    tick_cron_mod._record_failure(
        base=rt,
        run_id="after-overflow",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="survives overflow ts",
        stderr=stderr_buf,
        cwd=rt,
    )
    assert "FAILURE_RECORD_WRITE_FAILED" not in stderr_buf.getvalue()
    snap_ok = json.loads(tick_path.read_text(encoding="utf-8"))
    assert snap_ok["run_id"] == "after-overflow"
    assert snap_ok["status"] == "failed"
    assert snap_ok["episode_started_at"] == "2026-12-26T03:00:00+00:00"


def test_r5_p1_1_and_p2_2_cli_dot_token_units_and_mixed_rt_om_001_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P1-1: Dot-separated spoofed units are stripped in S1 and RT-OM-001/003;
    P2-2: RT-OM-001 comma list preserves both plain and whitelisted digit-suffixed units."""
    dot_body = ".".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    dot_svc = f"options-monitor-{dot_body}.service"
    dot_tmr = f"options-monitor-{dot_body}.timer"

    rt = tmp_path / "r5_p1_1"
    state_dir = rt / "output_shared" / "state"
    _write_json(rt / "config.us.json", {})
    _write_json(
        state_dir / "system_alerts.json",
        {
            "k1": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": dot_svc,
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            }
        },
    )
    _write_json(
        state_dir / "quality" / "status.v1.json",
        _build_quality_payload(
            observed_at_utc="2026-12-26T01:05:00Z",
            runtime_checks=[
                check_result(
                    check_id="RT-OM-001",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="OM_SERVICE_INACTIVE",
                    message="Inactive service",
                    observed={
                        "inactive_services": [
                            dot_svc,
                            "options-monitor-report-config-review.service",
                            "options-monitor-trade-intake-lx01.service",
                        ]
                    },
                ),
                check_result(
                    check_id="RT-OM-003",
                    status="fail",
                    scope={"source": "service-profile"},
                    observed_at_utc="2026-12-26T01:05:00Z",
                    reason_code="TIMER_INACTIVE",
                    message="Inactive timer",
                    observed={"inactive_timers": [dot_tmr, "options-monitor-tick-us.timer"]},
                ),
            ],
        ),
    )
    rc, env = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc == 0
    serialized = json.dumps(env, ensure_ascii=False)
    assert "kqwvz" not in serialized
    assert "tnfqp" not in serialized
    by_code = {ev["error_code"]: ev["error_reason"] for ev in env["data"]["incidents"]}
    assert by_code["SERVICE_TERMINAL_FAILURE"] == "stage=unit_failed; rc=1"
    assert by_code["OM_SERVICE_INACTIVE"] == (
        "inactive_services=options-monitor-report-config-review.service,options-monitor-trade-intake-lx01.service"
    )
    assert by_code["TIMER_INACTIVE"] == "inactive_timers=options-monitor-tick-us.timer"


def test_r5_p2_1_legacy_s2_multiple_retries_never_misjudge_prior_recovery_then_detect_new_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """01:00 S1 recovered + legacy S2 @ 01:30 -> consecutive retries 01:35/01:40/01:45 return 0,0,0 ->
    02:00 genuine new recovery -> 02:10 reopen returns 1."""
    import io
    from src.application import tick_cron as tick_cron_mod

    rt = tmp_path / "r5_p2_1"
    state_dir = rt / "output_shared" / "state"
    alerts_path = state_dir / "system_alerts.json"
    tick_path = state_dir / "current" / "tick_cron_last_result.us.current.json"
    _write_json(rt / "config.us.json", {})

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 1, 35, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)
    plan = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx"],
        config_path=str(rt / "config.us.json"),
        no_send=True,
    )

    # 01:00 S1 recovered + 01:30 legacy S2 failed (no episode_started_at).
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    _write_json(
        tick_path,
        {
            "status": "failed",
            "run_id": "legacy-0130",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:30:00+00:00",
            "incomplete": [],
        },
    )

    rc0_d, env0_d = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    rc0_r, env0_r = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc0_d == 0 and env0_d["data"]["count"] == 1
    assert rc0_r == 0 and env0_r["data"]["count"] == 1
    cur_d = env0_d["data"]["next_cursor"]
    cur_r = env0_r["data"]["next_cursor"]

    # Consecutive pure retries at 01:35, 01:40, 01:45 MUST keep episode_started_at at 00:00 and return 0, 0, 0!
    for minute in (35, 40, 45):
        _FakeDatetime.current = datetime(2026, 12, 26, 1, minute, 0, tzinfo=UTC)
        tick_cron_mod._record_failure(
            base=rt,
            run_id=f"retry-01{minute}",
            plan=plan,
            code="TICK_EXEC_FAILED",
            stage="child_exit",
            rc=1,
            message=f"retry {minute}",
            stderr=io.StringIO(),
            cwd=rt,
        )
        snap = json.loads(tick_path.read_text(encoding="utf-8"))
        assert snap["episode_started_at"] == "2026-12-26T00:00:00+00:00"
        rc_d, env_d = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", cur_d, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        rc_r, env_r = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", cur_r, "--include-resolved", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc_d == 0 and env_d["data"]["count"] == 0
        assert rc_r == 0 and env_r["data"]["count"] == 0

    # 02:00 genuine new recovery -> --include-resolved sees resolved @ 02:00.
    _write_json(
        alerts_path,
        {
            "k1": {
                "status": "recovered",
                "reserved_at": "2026-12-26T00:30:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        },
    )
    rc_rec, env_rec = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur_r, "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_rec == 0 and env_rec["data"]["count"] == 1
    assert env_rec["data"]["incidents"][0]["state"] == "resolved"
    cur_r = env_rec["data"]["next_cursor"]

    # 02:10 genuine reopen -> prev_event_dt (01:45) <= recovered_at (02:00) -> resets episode_started_at to 02:10 -> hits 1!
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="reopen-0210",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="reopened after 02:00 recovery",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap_reopen = json.loads(tick_path.read_text(encoding="utf-8"))
    assert snap_reopen["episode_started_at"] == "2026-12-26T02:10:00+00:00"
    rc_re_d, env_re_d = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur_d, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc_re_r, env_re_r = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur_r, "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_re_d == 0 and env_re_d["data"]["count"] == 1
    assert rc_re_r == 0 and env_re_r["data"]["count"] == 1
    assert env_re_d["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:10:00.000000Z"
    assert env_re_r["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:10:00.000000Z"


def test_r6_p1_multi_account_partial_coverage_and_case_normalized_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6 P1(a): 01:45 legacy multi-account S2 [lx, sy] -> 02:00 sy recovers (lx still failed) ->
    02:05 other item advances cursor -> 02:10 S2 fails again -> poll yields ONLY sy (1) -> 02:15 retry yields 0;
    R6 P1(b): single-account S2 ['LX'] matches S1 'lx' recovery via sanitize_account normalization."""
    import io
    from src.application import tick_cron as tick_cron_mod

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)

    # (a) Multi-account partial coverage reopen
    rt_a = tmp_path / "r6_p1_a"
    state_a = rt_a / "output_shared" / "state"
    alerts_a = state_a / "system_alerts.json"
    tick_a = state_a / "current" / "tick_cron_last_result.us.current.json"
    _write_json(rt_a / "config.us.json", {})
    _write_json(
        alerts_a,
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_sy": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "sy",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_other": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    _write_json(
        tick_a,
        {
            "status": "failed",
            "run_id": "legacy-multi-0145",
            "market": "us",
            "accounts": ["lx", "sy"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:45:00+00:00",
            "incomplete": [],
        },
    )
    # Initial poll advances cursor to 02:05 (from k_other).
    rc0_d, env0_d = _run_cli(["--runtime-root", str(rt_a), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    rc0_r, env0_r = _run_cli(["--runtime-root", str(rt_a), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc0_d == 0 and rc0_r == 0
    cur0_d = env0_d["data"]["next_cursor"]
    cur0_r = env0_r["data"]["next_cursor"]

    plan_a = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(rt_a / "config.us.json"),
        no_send=True,
    )
    # 02:10 multi-account failure again -> sy's 02:00 recovery triggers reopen @ 02:10!
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt_a,
        run_id="multi-reopen-0210",
        plan=plan_a,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="reopened multi",
        stderr=io.StringIO(),
        cwd=rt_a,
    )
    snap_a = json.loads(tick_a.read_text(encoding="utf-8"))
    assert snap_a["episode_started_at"] == "2026-12-26T02:10:00+00:00"

    rc1_d, env1_d = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--since", cur0_d, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc1_r, env1_r = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--since", cur0_r, "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc1_d == 0 and env1_d["data"]["count"] == 1
    assert rc1_r == 0 and env1_r["data"]["count"] == 1
    for env1 in (env1_d, env1_r):
        ev = env1["data"]["incidents"][0]
        assert ev["account"] == "sy"
        assert ev["state"] == "active"
        assert ev["occurred_at"] == "2026-12-26T02:10:00.000000Z"

    # 02:15 pure retry -> episode_started_at stays 02:10 -> incremental poll returns 0!
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 15, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt_a,
        run_id="multi-retry-0215",
        plan=plan_a,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="retry multi",
        stderr=io.StringIO(),
        cwd=rt_a,
    )
    rc2_d, env2_d = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--since", env1_d["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc2_r, env2_r = _run_cli(
        ["--runtime-root", str(rt_a), "incidents", "list", "--since", env1_r["data"]["next_cursor"], "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc2_d == 0 and env2_d["data"]["count"] == 0
    assert rc2_r == 0 and env2_r["data"]["count"] == 0

    # (b) Uppercase account 'LX' in S2 matches lowercase 'lx' S1 recovery!
    rt_b = tmp_path / "r6_p1_b"
    state_b = rt_b / "output_shared" / "state"
    alerts_b = state_b / "system_alerts.json"
    tick_b = state_b / "current" / "tick_cron_last_result.us.current.json"
    _write_json(rt_b / "config.us.json", {})
    _write_json(
        alerts_b,
        {
            "k_lx": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_other": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    _write_json(
        tick_b,
        {
            "status": "failed",
            "run_id": "legacy-upper-0145",
            "market": "us",
            "accounts": ["LX"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:45:00+00:00",
            "incomplete": [],
        },
    )
    rc_b0, env_b0 = _run_cli(["--runtime-root", str(rt_b), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc_b0 == 0
    cur_b0 = env_b0["data"]["next_cursor"]

    plan_b = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["LX"],
        config_path=str(rt_b / "config.us.json"),
        no_send=True,
    )
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt_b,
        run_id="upper-reopen-0210",
        plan=plan_b,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="reopen LX",
        stderr=io.StringIO(),
        cwd=rt_b,
    )
    snap_b = json.loads(tick_b.read_text(encoding="utf-8"))
    assert snap_b["episode_started_at"] == "2026-12-26T02:10:00+00:00"
    rc_b1, env_b1 = _run_cli(
        ["--runtime-root", str(rt_b), "incidents", "list", "--since", cur_b0, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_b1 == 0 and env_b1["data"]["count"] == 1
    assert env_b1["data"]["incidents"][0]["account"] == "lx"
    assert env_b1["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:10:00.000000Z"


def test_r7_p1_and_p2_multi_account_s2_recovery_filtering_and_lowercase_z_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R7 P1: Multi-account S2 excludes accounts superseded by strictly newer S1 recovery
    (covering all-recovered, partial-recovered, reopen, pure retry, and equal-timestamp tie);
    R7 P2: Lowercase 'z' in S1 recovered_at is parsed identically by write side & domain layer."""
    import io
    from src.application import tick_cron as tick_cron_mod

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)

    # Case 1: S2 @ 01:45 ["lx", "sy", "qa"], S1 lx active, sy & qa recovered @ 02:00 (with lowercase 'z'!)
    # -> NO bogus account=null active! Default: only lx; --include-resolved: lx(active), sy(resolved), qa(resolved).
    rt = tmp_path / "r7_p1_multi"
    state_dir = rt / "output_shared" / "state"
    alerts_path = state_dir / "system_alerts.json"
    tick_path = state_dir / "current" / "tick_cron_last_result.us.current.json"
    _write_json(rt / "config.us.json", {})
    _write_json(
        alerts_path,
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_sy": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "sy",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_qa": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "qa",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_other": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        },
    )
    _write_json(
        tick_path,
        {
            "status": "failed",
            "run_id": "legacy-3acc-0145",
            "market": "us",
            "accounts": ["lx", "sy", "qa"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:45:00+00:00",
            "incomplete": [],
        },
    )

    rc_d0, env_d0 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    rc_r0, env_r0 = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc_d0 == 0 and rc_r0 == 0
    # Default: ONLY lx tick + k_other (ZERO account=None!)
    tick_d0 = [ev for ev in env_d0["data"]["incidents"] if ev["error_code"] == "TICK_EXEC_FAILED"]
    assert [(ev["account"], ev["state"]) for ev in tick_d0] == [("lx", "active")]
    # --include-resolved: lx active + sy resolved + qa resolved (ZERO account=None!)
    tick_r0 = [ev for ev in env_r0["data"]["incidents"] if ev["error_code"] == "TICK_EXEC_FAILED"]
    assert {(ev["account"], ev["state"]) for ev in tick_r0} == {
        ("lx", "active"),
        ("sy", "resolved"),
        ("qa", "resolved"),
    }
    cur_d0 = env_d0["data"]["next_cursor"]
    cur_r0 = env_r0["data"]["next_cursor"]

    # Case 2 (R7 P1 + P2): 02:10 S2 fails again for ["lx", "sy", "qa"] -> write side parses lowercase 'z'
    # recovery at 02:00 > 01:45 -> sets episode_started_at = 02:10 -> poll from 02:05 cursor hits 1 (account=None)!
    plan = tick_cron_mod.build_tick_cron_plan(
        market="us",
        accounts=["lx", "sy", "qa"],
        config_path=str(rt / "config.us.json"),
        no_send=True,
    )
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="reopen-3acc-0210",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="reopened 3acc",
        stderr=io.StringIO(),
        cwd=rt,
    )
    snap_reopen = json.loads(tick_path.read_text(encoding="utf-8"))
    assert snap_reopen["episode_started_at"] == "2026-12-26T02:10:00+00:00"
    rc_d1, env_d1 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur_d0, "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc_r1, env_r1 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", cur_r0, "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_d1 == 0 and env_d1["data"]["count"] == 1
    assert rc_r1 == 0 and env_r1["data"]["count"] == 1
    assert env_d1["data"]["incidents"][0]["account"] is None
    assert env_d1["data"]["incidents"][0]["state"] == "active"
    assert env_d1["data"]["incidents"][0]["occurred_at"] == "2026-12-26T02:10:00.000000Z"

    # Case 3: 02:15 pure retry -> episode_started_at preserved at 02:10 -> incremental poll returns 0!
    _FakeDatetime.current = datetime(2026, 12, 26, 2, 15, 0, tzinfo=UTC)
    tick_cron_mod._record_failure(
        base=rt,
        run_id="retry-3acc-0215",
        plan=plan,
        code="TICK_EXEC_FAILED",
        stage="child_exit",
        rc=2,
        message="retry 3acc",
        stderr=io.StringIO(),
        cwd=rt,
    )
    rc_d2, env_d2 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env_d1["data"]["next_cursor"], "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    rc_r2, env_r2 = _run_cli(
        ["--runtime-root", str(rt), "incidents", "list", "--since", env_r1["data"]["next_cursor"], "--include-resolved", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_d2 == 0 and env_d2["data"]["count"] == 0
    assert rc_r2 == 0 and env_r2["data"]["count"] == 0

    # Case 4: Partial recovery (only sy recovered @ 02:00, qa unrecovered, lx active, S2 @ 01:45)
    # -> S2 narrows to single uncovered/unrecovered account qa (ZERO account=None)!
    rt_part = tmp_path / "r7_p1_part"
    _write_json(rt_part / "config.us.json", {})
    _write_json(
        rt_part / "output_shared" / "state" / "system_alerts.json",
        {
            "k_lx": {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_sy": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "sy",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
        },
    )
    _write_json(
        rt_part / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["lx", "sy", "qa"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 1,
            "event_at_utc": "2026-12-26T01:45:00Z",
        },
    )
    rc_pd, env_pd = _run_cli(["--runtime-root", str(rt_part), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    rc_pr, env_pr = _run_cli(["--runtime-root", str(rt_part), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc_pd == 0 and {(ev["account"], ev["state"]) for ev in env_pd["data"]["incidents"]} == {
        ("lx", "active"),
        ("qa", "active"),
    }
    assert rc_pr == 0 and {(ev["account"], ev["state"]) for ev in env_pr["data"]["incidents"]} == {
        ("lx", "active"),
        ("qa", "active"),
        ("sy", "resolved"),
    }

    # Case 5: Equal-timestamp tie (sy & qa recovered @ 02:00 AND S2 ["sy", "qa"] @ EXACT 02:00) -> active wins!
    rt_tie = tmp_path / "r7_p1_tie"
    _write_json(rt_tie / "config.us.json", {})
    _write_json(
        rt_tie / "output_shared" / "state" / "system_alerts.json",
        {
            "k_sy": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "sy",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_qa": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "qa",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
        },
    )
    _write_json(
        rt_tie / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "market": "us",
            "accounts": ["sy", "qa"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T02:00:00Z",
        },
    )
    rc_td, env_td = _run_cli(["--runtime-root", str(rt_tie), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
    assert rc_td == 0 and env_td["data"]["count"] == 1
    assert env_td["data"]["incidents"][0]["account"] is None
    assert env_td["data"]["incidents"][0]["state"] == "active"


def test_r8_p1_market_wide_s1_recovery_reopens_single_and_partially_covered_s2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Market-wide S1 recovery (account='-') triggers reopen for BOTH partially-covered [lx, sy]
    (leaving single uncovered sy) AND single-account [sy]: 02:10 hits 1, 02:15 retry hits 0."""
    import io
    from src.application import tick_cron as tick_cron_mod

    class _FakeDatetime(datetime):
        current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls.current if tz is None else cls.current.astimezone(tz)

    monkeypatch.setattr(tick_cron_mod, "datetime", _FakeDatetime)

    for label, s2_accounts, include_lx_active in (
        ("partial_lx_sy", ["lx", "sy"], True),
        ("single_sy", ["sy"], False),
    ):
        rt = tmp_path / f"r8_{label}"
        state_dir = rt / "output_shared" / "state"
        alerts_path = state_dir / "system_alerts.json"
        tick_path = state_dir / "current" / "tick_cron_last_result.us.current.json"
        _write_json(rt / "config.us.json", {})
        alerts_payload: dict[str, Any] = {
            "k_mkt_rec": {
                "status": "recovered",
                "reserved_at": "2026-12-26T01:00:00Z",
                "recovered_at": "2026-12-26T02:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "-",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            },
            "k_other": {
                "status": "failed",
                "reserved_at": "2026-12-26T02:05:00Z",
                "unit": "options-monitor-feishu-ws.service",
                "market": "us",
                "account": "lx",
                "failure_code": "SERVICE_TERMINAL_FAILURE",
                "stage": "unit_failed",
                "rc": 1,
            },
        }
        if include_lx_active:
            alerts_payload["k_lx"] = {
                "status": "failed",
                "reserved_at": "2026-12-26T01:00:00Z",
                "unit": "options-monitor-tick-us.service",
                "market": "us",
                "account": "lx",
                "failure_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
            }
        _write_json(alerts_path, alerts_payload)
        _write_json(
            tick_path,
            {
                "status": "failed",
                "run_id": f"legacy-{label}-0145",
                "market": "us",
                "accounts": s2_accounts,
                "error_code": "TICK_EXEC_FAILED",
                "stage": "child_exit",
                "rc": 1,
                "event_at_utc": "2026-12-26T01:45:00+00:00",
                "incomplete": [],
            },
        )
        # Initial poll advances cursor to 02:05 (from k_other) and verifies sy is suppressed by 02:00 market recovery.
        rc0_d, env0_d = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--json"], capsys=capsys, monkeypatch=monkeypatch)
        rc0_r, env0_r = _run_cli(["--runtime-root", str(rt), "incidents", "list", "--include-resolved", "--json"], capsys=capsys, monkeypatch=monkeypatch)
        assert rc0_d == 0 and rc0_r == 0
        assert all(ev["account"] != "sy" for ev in env0_d["data"]["incidents"])
        cur0_d = env0_d["data"]["next_cursor"]
        cur0_r = env0_r["data"]["next_cursor"]

        plan = tick_cron_mod.build_tick_cron_plan(
            market="us",
            accounts=s2_accounts,
            config_path=str(rt / "config.us.json"),
            no_send=True,
        )
        # 02:10 reopen -> market-wide 02:00 recovery > 01:45 resets episode_started_at to 02:10 -> poll hits 1 (sy)!
        _FakeDatetime.current = datetime(2026, 12, 26, 2, 10, 0, tzinfo=UTC)
        tick_cron_mod._record_failure(
            base=rt,
            run_id=f"reopen-{label}-0210",
            plan=plan,
            code="TICK_EXEC_FAILED",
            stage="child_exit",
            rc=2,
            message="reopen after market recovery",
            stderr=io.StringIO(),
            cwd=rt,
        )
        snap = json.loads(tick_path.read_text(encoding="utf-8"))
        assert snap["episode_started_at"] == "2026-12-26T02:10:00+00:00"
        rc1_d, env1_d = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", cur0_d, "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        rc1_r, env1_r = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", cur0_r, "--include-resolved", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc1_d == 0 and env1_d["data"]["count"] == 1
        assert rc1_r == 0 and env1_r["data"]["count"] == 1
        for env1 in (env1_d, env1_r):
            ev = env1["data"]["incidents"][0]
            assert ev["account"] == "sy"
            assert ev["state"] == "active"
            assert ev["occurred_at"] == "2026-12-26T02:10:00.000000Z"

        # 02:15 pure retry -> episode_started_at stays 02:10 -> incremental poll returns 0!
        _FakeDatetime.current = datetime(2026, 12, 26, 2, 15, 0, tzinfo=UTC)
        tick_cron_mod._record_failure(
            base=rt,
            run_id=f"retry-{label}-0215",
            plan=plan,
            code="TICK_EXEC_FAILED",
            stage="child_exit",
            rc=2,
            message="retry after market recovery",
            stderr=io.StringIO(),
            cwd=rt,
        )
        rc2_d, env2_d = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", env1_d["data"]["next_cursor"], "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        rc2_r, env2_r = _run_cli(
            ["--runtime-root", str(rt), "incidents", "list", "--since", env1_r["data"]["next_cursor"], "--include-resolved", "--json"],
            capsys=capsys,
            monkeypatch=monkeypatch,
        )
        assert rc2_d == 0 and env2_d["data"]["count"] == 0
        assert rc2_r == 0 and env2_r["data"]["count"] == 0


def test_r9_p1_external_runtime_root_status_readback_passes_shared_state_dir_and_reads_target_tick_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When external --runtime-root A has no service.profile.json (or profile lacks paths.shared_state_dir),
    suggested_readback_cmd passes --shared-state-dir so `om status` reads A's tick_health instead of repo default;
    unsafe paths degrade to --shared-state-dir <shared-state-dir> with readback_locator_redacted warning."""
    fake_repo = tmp_path / "fake_repo"
    ext_rt = tmp_path / "ext_rt_a"
    for d in (fake_repo, ext_rt):
        d.mkdir()

    # Fake repo default state says tick_cron is OK; external runtime root A says tick_cron FAILED!
    _write_json(
        fake_repo / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "ok",
            "run_id": "repo-ok-run",
            "market": "us",
            "accounts": ["lx"],
            "event_at_utc": "2026-12-26T02:00:00Z",
        },
    )
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=ext_rt / "config.yaml",
        runtime_output_dir=ext_rt,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    SQLiteOptionPositionsRepository(ext_rt / "output_shared" / "state" / "option_positions.sqlite3")
    _write_json(
        ext_rt / "output_shared" / "state" / "current" / "tick_cron_last_result.us.current.json",
        {
            "status": "failed",
            "run_id": "ext-a-fail-run",
            "market": "us",
            "accounts": ["lx"],
            "error_code": "TICK_EXEC_FAILED",
            "stage": "child_exit",
            "rc": 2,
            "event_at_utc": "2026-12-26T02:05:00Z",
        },
    )

    # Point `om status` repo_base() at fake_repo so without --shared-state-dir it would falsely read repo-ok-run!
    from src.application.agent_tools import diagnostics as diagnostics_mod
    from src.application.agent_tools import runtime_helpers as runtime_helpers_mod
    from src.application import incidents as incidents_mod

    monkeypatch.setattr(diagnostics_mod, "repo_base", lambda: fake_repo)
    monkeypatch.setattr(runtime_helpers_mod, "repo_base", lambda: fake_repo)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")

    # Control: calling `om status` WITHOUT --shared-state-dir falls back to fake_repo (status="ok").
    ctrl_rc = cli_main.main(["--runtime-root", str(ext_rt), "status", "--config-key", "us", "--json"])
    ctrl_out = json.loads(capsys.readouterr().out)
    assert ctrl_rc == 0 and ctrl_out["data"]["tick_health"]["status"] == "ok"
    assert ctrl_out["data"]["tick_health"]["observed_at_utc"] == "2026-12-26T02:00:00Z"

    # (a) External --runtime-root A with NO service.profile.json
    data_a, warnings_a, _meta_a = incidents_mod.list_incidents(repo_root=fake_repo, runtime_root=ext_rt)
    assert data_a["count"] == 1
    cmd_a = data_a["incidents"][0]["suggested_readback_cmd"]
    expected_ext_state = (ext_rt / "output_shared" / "state").resolve()
    assert f"--runtime-root {ext_rt.resolve()}" in cmd_a
    assert f"--shared-state-dir {expected_ext_state}" in cmd_a
    assert warnings_a == []

    rb_rc_a = cli_main.main(shlex.split(cmd_a)[1:])
    rb_a = json.loads(capsys.readouterr().out)
    assert rb_rc_a == 0 and rb_a["ok"] is True
    assert rb_a["data"]["tick_health"]["status"] == "failed"
    assert rb_a["data"]["tick_health"]["observed_at_utc"] == "2026-12-26T02:05:00Z"
    assert rb_a["data"]["tick_health"]["reason_code"] == "TICK_EXEC_FAILED"

    # (b) Explicit --profile-path WITHOUT paths.shared_state_dir -> STILL passes --shared-state-dir!
    prof_no_state = _write_json(
        ext_rt / "service.profile.json",
        {"runtime_root": str(ext_rt), "markets": ["us"]},
    )
    data_b, _w_b, _m_b = incidents_mod.list_incidents(repo_root=fake_repo, profile_path=prof_no_state)
    cmd_b = data_b["incidents"][0]["suggested_readback_cmd"]
    assert f"--profile-path {prof_no_state.resolve()}" in cmd_b
    assert f"--shared-state-dir {expected_ext_state}" in cmd_b

    rb_rc_b = cli_main.main(shlex.split(cmd_b)[1:])
    rb_b = json.loads(capsys.readouterr().out)
    assert rb_rc_b == 0 and rb_b["ok"] is True
    assert rb_b["data"]["tick_health"]["status"] == "failed"
    assert rb_b["data"]["tick_health"]["observed_at_utc"] == "2026-12-26T02:05:00Z"
    assert rb_b["data"]["tick_health"]["reason_code"] == "TICK_EXEC_FAILED"

    # (c) Unsafe external path -> degrades to --shared-state-dir <shared-state-dir> + readback_locator_redacted warning!
    bad_seg = "AKIA" + "QAZWSXEDCRFVTGBY"
    unsafe_rt = tmp_path / bad_seg / "rt"
    _write_json(unsafe_rt / "config.us.json", {})
    _write_json(
        unsafe_rt / "output_shared" / "state" / "opend_phone_verify_pending.json",
        {"pending": True, "detected_at_utc": "2026-12-26T02:00:00Z"},
    )
    rc_u, env_u = _run_cli(
        ["--runtime-root", str(unsafe_rt), "incidents", "list", "--json"],
        capsys=capsys,
        monkeypatch=monkeypatch,
    )
    assert rc_u == 0
    assert bad_seg not in json.dumps(env_u, ensure_ascii=False)
    cmd_u = env_u["data"]["incidents"][0]["suggested_readback_cmd"]
    assert "--runtime-root <runtime-root>" in cmd_u
    assert "--shared-state-dir <shared-state-dir>" in cmd_u
    assert any(w.startswith("readback_locator_redacted:") for w in env_u["warnings"])
