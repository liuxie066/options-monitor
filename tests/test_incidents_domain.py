"""Unit tests for pure OM incidents domain contract, cursor codec, deduplication, and redaction."""
from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import json

import pytest

from domain.domain.incidents import (
    DEFAULT_INSTANCE_ID,
    EMPTY_BASELINE_CURSOR,
    EVENT_ALLOWED_KEYS,
    INCIDENT_SCHEMA_VERSION,
    IncidentCandidate,
    IncidentCursorError,
    PRODUCT_NAME,
    aggregate_and_slice_incidents,
    compute_incident_fingerprint,
    decode_cursor,
    encode_cursor,
    format_utc_microseconds,
    is_valid_event_keys,
    normalize_timestamp_to_utc,
    normalize_unit_category,
    sanitize_account,
    sanitize_error_code,
    sanitize_instance_id,
    sanitize_market,
    sanitize_stage,
    sanitize_trade_inbox_source,
    timestamp_ms_to_utc,
    utc_day_start,
)


def test_empty_baseline_cursor_matches_cross_repo_v1_wire_format() -> None:
    expected = "v1:eyJmcCI6IiIsInRzIjoiMTk3MC0wMS0wMVQwMDowMDowMC4wMDAwMDBaIn0"
    assert EMPTY_BASELINE_CURSOR == expected
    ts, fp = decode_cursor(EMPTY_BASELINE_CURSOR)
    assert ts == datetime(1970, 1, 1, tzinfo=UTC)
    assert fp == ""


def test_cursor_roundtrip_and_canonical_encoding() -> None:
    ts = datetime(2026, 12, 24, 10, 20, 30, 123456, tzinfo=UTC)
    fp = compute_incident_fingerprint("tick", "TICK_EXEC_FAILED", "unit:tick:market:us:account:lx:stage:child_exit")
    assert fp.startswith("sha256:") and len(fp) == len("sha256:") + 32

    cursor = encode_cursor(ts, fp)
    assert cursor.startswith("v1:")
    assert "=" not in cursor

    decoded_ts, decoded_fp = decode_cursor(cursor)
    assert decoded_ts == ts
    assert decoded_fp == fp


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "   ",
        f" {EMPTY_BASELINE_CURSOR}",
        f"{EMPTY_BASELINE_CURSOR} ",
        "v2:eyJmcCI6IiIsInRzIjoiMTk3MC0wMS0wMVQwMDowMDowMC4wMDAwMDBaIn0",
        "v1:",
        "v1:not-valid-base64!!!",
        "v1:" + base64.urlsafe_b64encode(b"not-json").decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(b"[]").decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00Z"}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00Z", "fp": "", "extra": 1}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": 123, "fp": ""}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00Z", "fp": 123}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00Z", "fp": "a" * 129}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00Z", "fp": "bad\nfp"}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-12-24T00:00:00+08:00", "fp": ""}).encode()).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "2026-02-30T00:00:00Z", "fp": ""}).encode()).decode("ascii").rstrip("="),
        # Non-ASCII Unicode digits (Arabic-Indic / fullwidth) must fail closed.
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "\u0662\u0660\u0662\u0666-12-24T00:00:00Z", "fp": ""}).encode("utf-8")).decode("ascii").rstrip("="),
        "v1:" + base64.urlsafe_b64encode(json.dumps({"ts": "\uff12\uff10\uff12\uff16-12-24T00:00:00Z", "fp": ""}).encode("utf-8")).decode("ascii").rstrip("="),
    ],
)
def test_decode_cursor_fails_closed_on_malformed_inputs(bad_cursor: str) -> None:
    with pytest.raises(IncidentCursorError):
        decode_cursor(bad_cursor)


def test_decode_cursor_rejects_non_string() -> None:
    with pytest.raises(IncidentCursorError):
        decode_cursor(None)  # type: ignore[arg-type]


def test_timestamp_normalization_defaults_naive_to_utc() -> None:
    naive = normalize_timestamp_to_utc("2026-12-24T12:30:00")
    assert naive == datetime(2026, 12, 24, 12, 30, 0, tzinfo=UTC)

    offset = normalize_timestamp_to_utc("2026-12-24T20:30:00+08:00")
    assert offset == datetime(2026, 12, 24, 12, 30, 0, tzinfo=UTC)
    assert format_utc_microseconds(offset) == "2026-12-24T12:30:00.000000Z"
    assert utc_day_start(offset) == datetime(2026, 12, 24, 0, 0, 0, tzinfo=UTC)

    assert timestamp_ms_to_utc(1766579400000) == datetime(2025, 12, 24, 12, 30, 0, tzinfo=UTC)
    assert timestamp_ms_to_utc(0) is None
    assert timestamp_ms_to_utc(-10) is None
    assert timestamp_ms_to_utc(True) is None
    assert timestamp_ms_to_utc(None) is None


def test_normalize_timestamp_handles_utc_overflow() -> None:
    assert normalize_timestamp_to_utc("9999-12-31T23:59:59-08:00") is None
    assert normalize_timestamp_to_utc("0001-01-01T00:00:00+08:00") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("lx", "lx"),
        ("  SY_1 ", "sy_1"),
        ("acct-2", "acct-2"),
        ("u12345", "u12345"),
        # Rejected: pure digits, leading digit, colons/dots, 6+ consecutive digits, sentinels.
        ("281756455988247915", None),
        ("123456", None),
        ("1acct", None),
        ("futu:12345678", None),
        ("a.b", None),
        ("acc_12345678", None),
        ("lx123456", None),
        ("all", None),
        ("-", None),
        ("system", None),
        ("unknown", None),
        ("none", None),
        ("null", None),
        ("/etc/passwd", None),
        ("", None),
        (None, None),
    ],
)
def test_sanitize_account_strict_redaction_whitelist(raw: object, expected: str | None) -> None:
    assert sanitize_account(raw) == expected


def test_other_sanitizers() -> None:
    assert sanitize_trade_inbox_source("PUSH") == "push"
    assert sanitize_trade_inbox_source("backfill") == "backfill"
    assert sanitize_trade_inbox_source("file") == "file"
    assert sanitize_trade_inbox_source("lookup") == "lookup"
    assert sanitize_trade_inbox_source("futu:99887766") == "other"
    assert sanitize_trade_inbox_source("/var/tmp/bad") == "other"

    assert normalize_unit_category("OpenD") == "opend"
    assert normalize_unit_category("options-monitor-tick-us.service") == "tick"
    assert normalize_unit_category("options-monitor-trade-intake.service") == "trade_intake"
    assert normalize_unit_category("/tmp/evil-unit.service") == "service"

    assert sanitize_error_code("tick_exec_failed") == "TICK_EXEC_FAILED"
    assert sanitize_error_code("bad error!", fallback="RUNTIME_FAULT") == "RUNTIME_FAULT"
    assert sanitize_instance_id("om-prod-01") == "om-prod-01"
    assert sanitize_instance_id("bad/path") is None
    assert sanitize_market("US") == "us"
    assert sanitize_market("cn") is None
    assert sanitize_stage("child_exit") == "child_exit"
    assert sanitize_stage("../evil") == "unknown"


def test_aggregate_dedup_specificity_pagination_and_whitelist() -> None:
    t1 = datetime(2026, 12, 24, 1, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)
    t3 = t1 + timedelta(minutes=10)

    c1 = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="medium",
        occurred_at_utc=t1,
        first_seen_at_utc=t1,
        source="tick_cron",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om quality status --json",
        occurrence_count=1,
    )
    c2 = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="high",
        occurred_at_utc=t2,
        first_seen_at_utc=t2,
        source="system_alerts",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om status --config-key us --json",
        occurrence_count=2,
    )
    c3 = IncidentCandidate(
        category="ledger",
        error_code="bad code!",
        scope_key="ledger:bad",
        severity="critical",
        occurred_at_utc=t3,
        first_seen_at_utc=t3,
        source="projection_verify",
        account="281756455988247915",
        summary="Ledger projection verification failed.",
        suggested_readback_cmd="./om status --config-key us --json",
        occurrence_count=1,
    )

    page1 = aggregate_and_slice_incidents([c1, c2, c3], instance="om-test", limit=1)
    assert page1["schema_version"] == INCIDENT_SCHEMA_VERSION
    assert page1["product"] == PRODUCT_NAME
    assert page1["instance"] == "om-test"
    assert page1["read_only"] is True
    assert page1["since"] is None
    assert page1["has_more"] is True
    assert page1["count"] == 1

    ev1 = page1["incidents"][0]
    assert is_valid_event_keys(ev1)
    assert tuple(ev1.keys()) == EVENT_ALLOWED_KEYS
    assert ev1["severity"] == "high"
    assert ev1["occurrence_count"] == 3
    assert ev1["first_seen_at"] == format_utc_microseconds(t1)
    assert ev1["occurred_at"] == format_utc_microseconds(t2)
    assert ev1["summary"].endswith("(3 occurrences).")
    assert ev1["suggested_readback_cmd"] == "./om status --config-key us --json"

    page2 = aggregate_and_slice_incidents([c1, c2, c3], instance="om-test", since_cursor=page1["next_cursor"], limit=10)
    assert page2["has_more"] is False
    assert page2["count"] == 1
    ev2 = page2["incidents"][0]
    assert is_valid_event_keys(ev2)
    assert ev2["error_code"] == "RUNTIME_FAULT"
    assert ev2["account"] is None

    page3 = aggregate_and_slice_incidents([c1, c2, c3], instance="om-test", since_cursor=page2["next_cursor"], limit=10)
    assert page3["incidents"] == []
    assert page3["count"] == 0
    assert page3["has_more"] is False
    assert page3["next_cursor"] == page2["next_cursor"]
    assert page3["since"] == page2["next_cursor"]


def test_aggregate_empty_and_limit_bounds() -> None:
    empty = aggregate_and_slice_incidents([], instance="bad/id", limit=500)
    assert empty["instance"] == DEFAULT_INSTANCE_ID
    assert empty["incidents"] == []
    assert empty["next_cursor"] == EMPTY_BASELINE_CURSOR
    assert empty["since"] is None

    for bad_limit in (0, -1, 501, True, False):
        with pytest.raises(ValueError):
            aggregate_and_slice_incidents([], instance="om-local", limit=bad_limit)  # type: ignore[arg-type]
