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
    EVENT_LEGACY_REQUIRED_KEYS,
    INCIDENT_SCHEMA_VERSION,
    IncidentCandidate,
    IncidentCursorError,
    PRODUCT_NAME,
    STATE_VALUES,
    aggregate_and_slice_incidents,
    compute_incident_fingerprint,
    contains_sensitive_token,
    decode_cursor,
    encode_cursor,
    format_utc_microseconds,
    is_valid_event_keys,
    normalize_timestamp_to_utc,
    normalize_unit_category,
    sanitize_account,
    sanitize_app_version,
    sanitize_error_code,
    sanitize_error_reason,
    sanitize_instance_id,
    sanitize_market,
    sanitize_reason_token,
    sanitize_stage,
    sanitize_state,
    sanitize_trade_inbox_source,
    sanitize_unit_name,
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


def test_app_version_state_unit_and_error_reason_sanitizers() -> None:
    assert STATE_VALUES == ("active", "resolved")
    assert sanitize_state("active") == "active"
    assert sanitize_state("RESOLVED") == "resolved"
    assert sanitize_state("unknown", fallback="active") == "active"
    assert sanitize_state(None, fallback="resolved") == "resolved"

    assert sanitize_app_version("4.6.119") == "4.6.119"
    assert sanitize_app_version("4.6.120-rc.1") == "4.6.120-rc.1"
    assert sanitize_app_version("ghp_" + "DemoOnlyAbcdefgh") is None
    assert sanitize_app_version("bad/version") is None
    assert sanitize_app_version("12345678") is None
    assert sanitize_app_version("") is None
    assert sanitize_app_version(None) is None

    assert sanitize_unit_name("options-monitor-tick-us.service") == "options-monitor-tick-us.service"
    assert sanitize_unit_name("options-monitor@lx.service") == "options-monitor@lx.service"
    assert sanitize_unit_name("OpenD") == "OpenD"
    assert sanitize_unit_name("/etc/systemd/system/om.service") is None
    assert sanitize_unit_name("unit..bad") is None
    assert sanitize_unit_name("unit-12345678.service") is None
    assert sanitize_unit_name("sk-" + "proj-" + "0123456789abcdef") is None
    assert sanitize_unit_name(None) is None

    # Controlled reason token whitelist allows machine codes and rejects free text / JSON / URIs.
    assert sanitize_reason_token("TICK_EXEC_FAILED:child_exit") == "TICK_EXEC_FAILED:child_exit"
    assert sanitize_reason_token("notifications_disabled") == "notifications_disabled"
    assert sanitize_reason_token('{"password": "' + "demo" + '", "access_token": "' + "tok_xyz" + '"}') is None
    assert sanitize_reason_token("redis://" + "demo:" + "DEMO_pw" + "@localhost:6379") is None
    assert sanitize_reason_token("free text with spaces") is None

    # Error reason redacts secrets, JSON-quoted credentials, non-HTTP URIs, paths, emails, IPs,
    # broker IDs, and Feishu IDs while preserving valid systemd units + rc=-1 (P2-2).
    fake_sk = "sk-" + "proj-" + "0123456789abcdef0123456789"
    fake_pem = "-----BEGIN " + "PRIVATE KEY-----"
    fake_path = "/" + "Users" + "/" + "alice" + "/secret.env"
    fake_url = "https://" + "open.feishu.cn/open-apis/bot/v2/hook/abc123def456"
    fake_redis = "redis://" + "demo:DEMO_pw@localhost:6379"
    fake_json_secret = '{"password": "' + "DEMO_json_pw" + '", "access_token": "' + "DEMO_json_tok" + '"}'
    fake_email = "alice" + "@example.com"
    fake_open_id = "ou_" + "abcdef1234567890"
    fake_futu = "futu:" + "99887766"

    assert sanitize_error_reason(fake_pem) is None
    assert sanitize_error_reason(fake_sk) is None
    assert sanitize_error_reason(fake_path) is None
    assert sanitize_error_reason(fake_redis) is None
    assert sanitize_error_reason(fake_json_secret) is None
    assert sanitize_error_reason("   \n\t  ") is None
    assert sanitize_error_reason(None) is None

    # P2-2: valid long unit names (including numeric suffix lx01) followed by negative rc=-1
    # must NOT be corrupted by opaque token regex, while real 32+ char tokens ARE redacted.
    safe_unit_reason = "unit=options-monitor-trade-intake-lx.service; stage=heartbeat; rc=-1"
    assert sanitize_error_reason(safe_unit_reason) == safe_unit_reason
    safe_unit_num_reason = "unit=options-monitor-trade-intake-lx01.service; stage=heartbeat; rc=-1"
    assert sanitize_error_reason(safe_unit_num_reason) == safe_unit_num_reason
    fake_opaque_unit = "unit=" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789" + ".service"
    redacted_opaque_unit = sanitize_error_reason(fake_opaque_unit)
    assert redacted_opaque_unit is None or "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789" not in redacted_opaque_unit

    # P2-3: JSON secret fields containing escaped quotes (\") must be fully redacted with no residual tail.
    escaped_tail = "TAIL_SECRET_LEAK"
    escaped_json = '{"password": "foo\\"' + escaped_tail + '", "secret": "a\\"b\\"' + escaped_tail + '"}'
    redacted_escaped = sanitize_error_reason(escaped_json)
    assert redacted_escaped is None or escaped_tail not in redacted_escaped
    unclosed_escaped = 'err {"token": "abc\\"' + escaped_tail
    redacted_unclosed = sanitize_error_reason(unclosed_escaped)
    assert redacted_unclosed is not None and escaped_tail not in redacted_unclosed

    mixed = (
        f"unit=options-monitor@lx.service; failed reading {fake_path} "
        f"token={fake_sk} url={fake_url} cache={fake_redis} {fake_json_secret} "
        f"user={fake_email} id={fake_open_id} {fake_futu} 10.0.0.12"
    )
    redacted = sanitize_error_reason(mixed)
    assert redacted is not None
    assert "options-monitor@lx.service" in redacted
    for forbidden in (
        fake_sk,
        fake_path,
        fake_url,
        fake_redis,
        "DEMO_pw",
        "DEMO_json_pw",
        "DEMO_json_tok",
        fake_email,
        fake_open_id,
        fake_futu,
        "10.0.0.12",
    ):
        assert forbidden not in redacted


def test_aggregate_self_sufficient_fields_state_transitions_and_same_timestamp_pagination() -> None:
    t_same = datetime(2026, 12, 24, 0, 0, 0, tzinfo=UTC)
    t_later = t_same + timedelta(minutes=10)

    c_active = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="high",
        occurred_at_utc=t_same,
        first_seen_at_utc=t_same,
        source="system_alerts",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om status --config-key us --json",
        error_reason="unit=options-monitor-tick-us.service; stage=child_exit; rc=1",
        state="active",
    )
    c_resolved = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="high",
        occurred_at_utc=t_later,
        first_seen_at_utc=t_same,
        source="system_alerts",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om status --config-key us --json",
        error_reason="unit=options-monitor-tick-us.service; stage=child_exit; rc=1",
        state="resolved",
    )

    # Active -> resolved transition picks newer resolved state and preserves app_version + error_reason.
    merged = aggregate_and_slice_incidents([c_active, c_resolved], instance="om-prod", app_version="4.6.119")
    ev = merged["incidents"][0]
    assert is_valid_event_keys(ev)
    assert ev["app_version"] == "4.6.119"
    assert ev["state"] == "resolved"
    assert ev["error_reason"] == "unit=options-monitor-tick-us.service; stage=child_exit; rc=1"

    # Equal-timestamp tie between resolved (listed first with stale reason) and active fails safe to "active"
    # AND takes error_reason strictly from the winning active candidate (P2-2).
    c_resolved_same_ts = IncidentCandidate(
        category=c_active.category,
        error_code=c_active.error_code,
        scope_key=c_active.scope_key,
        severity=c_active.severity,
        occurred_at_utc=t_same,
        first_seen_at_utc=t_same,
        source="system_alerts",
        account="lx",
        summary=c_active.summary,
        suggested_readback_cmd=c_active.suggested_readback_cmd,
        error_reason="stale_resolved_reason",
        state="resolved",
    )
    tied = aggregate_and_slice_incidents([c_resolved_same_ts, c_active], instance="om-prod", app_version="4.6.119")
    assert tied["incidents"][0]["state"] == "active"
    assert tied["incidents"][0]["error_reason"] == c_active.error_reason
    assert tied["incidents"][0]["occurrence_count"] == 1

    # P2-3: Reader validator accepts legacy 12-key om.incidents.v1 events as well as full 15-key events.
    full_ev = tied["incidents"][0]
    assert is_valid_event_keys(full_ev)
    assert is_valid_event_keys(full_ev, require_extensions=True)
    legacy_ev = {k: full_ev[k] for k in EVENT_LEGACY_REQUIRED_KEYS}
    assert is_valid_event_keys(legacy_ev)
    assert not is_valid_event_keys(legacy_ev, require_extensions=True)
    assert not is_valid_event_keys({**legacy_ev, "unexpected_key": 1})
    missing_req = dict(legacy_ev)
    missing_req.pop("fingerprint")
    assert not is_valid_event_keys(missing_req)

    # Same-timestamp pagination (3 distinct fingerprints at exact same occurred_at) must not drop or duplicate.
    same_ts_candidates = [
        IncidentCandidate(
            category="quality",
            error_code=code,
            scope_key=f"check:{code.lower()}:market:all:account:all",
            severity="high",
            occurred_at_utc=t_same,
            first_seen_at_utc=t_same,
            source="quality_runtime",
            account=None,
            summary=f"Fault: {code}.",
            suggested_readback_cmd="./om quality status --json",
            error_reason=f"reason={code.lower()}",
            state="active",
        )
        for code in ("OM_SERVICE_INACTIVE", "TIMER_INACTIVE", "TICK_TIMEOUT")
    ]
    seen_fps: list[str] = []
    cursor: str | None = None
    for idx in range(3):
        page = aggregate_and_slice_incidents(
            same_ts_candidates,
            instance="om-prod",
            since_cursor=cursor,
            limit=1,
            app_version="4.6.119",
        )
        assert page["count"] == 1
        assert page["has_more"] is (idx < 2)
        seen_fps.append(page["incidents"][0]["fingerprint"])
        cursor = page["next_cursor"]
    assert len(set(seen_fps)) == 3
    assert seen_fps == sorted(seen_fps)

    # Exact-limit boundary: limit == remaining count -> has_more is False, subsequent poll returns empty.
    exact = aggregate_and_slice_incidents(same_ts_candidates, instance="om-prod", limit=3, app_version="4.6.119")
    assert exact["count"] == 3
    assert exact["has_more"] is False
    after_exact = aggregate_and_slice_incidents(
        same_ts_candidates, instance="om-prod", since_cursor=exact["next_cursor"], limit=3, app_version="4.6.119"
    )
    assert after_exact["count"] == 0
    assert after_exact["has_more"] is False
    assert after_exact["next_cursor"] == exact["next_cursor"]

    # Non-canonical cursor timestamp without microseconds still matches exact UTC instant.
    short_ts_cursor = (
        "v1:"
        + base64.urlsafe_b64encode(
            json.dumps({"fp": seen_fps[0], "ts": "2026-12-24T00:00:00Z"}).encode("utf-8")
        ).decode("ascii").rstrip("=")
    )
    after_short = aggregate_and_slice_incidents(
        same_ts_candidates, instance="om-prod", since_cursor=short_ts_cursor, limit=10, app_version="4.6.119"
    )
    assert [ev["fingerprint"] for ev in after_short["incidents"]] == seen_fps[1:]

    # Epoch-timestamp incident is still returned when polling with EMPTY_BASELINE_CURSOR (fp "" < "sha256:...").
    epoch_cand = IncidentCandidate(
        category="system_alerts",
        error_code="SYSTEM_ALERT_STATE_UNREADABLE",
        scope_key="state:system_alerts",
        severity="high",
        occurred_at_utc=datetime(1970, 1, 1, tzinfo=UTC),
        first_seen_at_utc=datetime(1970, 1, 1, tzinfo=UTC),
        source="system_alerts",
        account=None,
        summary="Unreadable.",
        suggested_readback_cmd="./om quality status --json",
    )
    from_baseline = aggregate_and_slice_incidents(
        [epoch_cand], instance="om-prod", since_cursor=EMPTY_BASELINE_CURSOR, limit=10
    )
    assert from_baseline["count"] == 1


def test_r3_p1_3_unit_token_bypass_with_separators_redacted() -> None:
    """Known OM units with short suffixes stay intact; 36+ char separator-split tokens are blocked."""
    # Positive: legitimate OM service unit with short alphanumeric suffix.
    legit_unit = "options-monitor-trade-intake-lx01.service"
    assert sanitize_unit_name(legit_unit) == legit_unit
    assert (
        sanitize_error_reason(f"unit={legit_unit}; stage=heartbeat; rc=-1")
        == f"unit={legit_unit}; stage=heartbeat; rc=-1"
    )

    # Negative: 36+ char random mixed token split by '_' or '-' (with or without OM prefix spoofing).
    left = "a1b2c3d4" + "e5f6g7h8i9"
    right = "A1B2C3D4" + "E5F6G7H8I9"
    for bad_unit in (
        f"{left}_{right}.service",
        f"{left}-{right}.service",
        f"options-monitor-{left}_{right}.service",
    ):
        assert sanitize_unit_name(bad_unit) is None
        redacted = sanitize_error_reason(f"unit={bad_unit}; stage=unit_failed")
        assert redacted is not None
        assert left not in redacted
        assert right not in redacted
        assert "<redacted>" in redacted


def test_r3_p2_3_reopen_anchor_clamps_at_datetime_max_without_overflow() -> None:
    """Reopen anchor fallback clamps at 9999-12-31T23:59:59.999999Z instead of raising OverflowError."""
    max_ts = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    day_ts = datetime(9999, 12, 31, 0, 0, 0, tzinfo=UTC)
    resolved = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="high",
        occurred_at_utc=max_ts,
        first_seen_at_utc=day_ts,
        source="system_alerts",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om status --config-key us --json",
        state="resolved",
        observed_at_utc=max_ts,
    )
    active_legacy = IncidentCandidate(
        category="tick",
        error_code="TICK_EXEC_FAILED",
        scope_key="unit:tick:market:us:account:lx:stage:child_exit",
        severity="high",
        occurred_at_utc=day_ts,
        first_seen_at_utc=day_ts,
        source="tick_cron",
        account="lx",
        summary="Scheduled tick failure: TICK_EXEC_FAILED (market US, account lx).",
        suggested_readback_cmd="./om status --config-key us --json",
        state="active",
        observed_at_utc=max_ts,
    )
    out = aggregate_and_slice_incidents([resolved, active_legacy], instance="om-prod", limit=10)
    assert out["count"] == 1
    assert out["incidents"][0]["state"] == "active"
    assert out["incidents"][0]["occurred_at"] == "9999-12-31T23:59:59.999999Z"


def test_r4_p1_1_multi_segment_alnum_spoofed_unit_blocked() -> None:
    """Multi-segment alphanumeric token under options-monitor- prefix is rejected, while known OM units stay intact."""
    spoofed_body = "_".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    spoofed_unit = f"options-monitor-{spoofed_body}.service"
    assert contains_sensitive_token(spoofed_unit) is True
    assert sanitize_unit_name(spoofed_unit) is None
    redacted = sanitize_error_reason(f"unit={spoofed_unit}; stage=unit_failed")
    assert redacted is not None
    assert "kqwvz" not in redacted
    assert "tnfqp" not in redacted
    assert "<redacted>" in redacted

    # Known OM units with at most one short suffix still pass cleanly.
    for valid_unit in (
        "options-monitor-trade-intake-lx01.service",
        "options-monitor-feishu-ws.service",
        "options-monitor-tick-us.timer",
    ):
        assert sanitize_unit_name(valid_unit) == valid_unit
        assert sanitize_error_reason(f"unit={valid_unit}; rc=-1") == f"unit={valid_unit}; rc=-1"


def test_r5_p1_1_and_p2_2_dot_separated_token_units_and_mixed_comma_unit_lists() -> None:
    """P1-1: Dot-separated long alphanumeric spoofed unit names are rejected and redacted;
    P2-2: Mixed comma-separated unit lists protect whitelisted items individually."""
    dot_body = ".".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    dot_svc = f"options-monitor-{dot_body}.service"
    dot_tmr = f"options-monitor-{dot_body}.timer"

    for bad in (dot_svc, dot_tmr):
        assert sanitize_unit_name(bad) is None
        redacted = sanitize_error_reason(f"unit={bad}; stage=unit_failed")
        assert redacted is not None
        assert "kqwvz" not in redacted
        assert "tnfqp" not in redacted
        assert "<redacted>" in redacted

    # P2-2: Non-whitelisted plain unit + whitelisted digit-suffixed unit in the same comma list
    # must BOTH be preserved intact (neither clobbered to <redacted>.service).
    mixed_ok = "inactive_services=options-monitor-report-config-review.service,options-monitor-trade-intake-lx01.service"
    assert sanitize_error_reason(mixed_ok) == mixed_ok

    # Mixed with a dot-separated spoofed token: spoofed item redacted, both legitimate units preserved.
    mixed_with_bad = (
        f"inactive_services=options-monitor-report-config-review.service,"
        f"{dot_svc},options-monitor-trade-intake-lx01.service"
    )
    assert sanitize_error_reason(mixed_with_bad) == (
        "inactive_services=options-monitor-report-config-review.service,"
        "<redacted>,options-monitor-trade-intake-lx01.service"
    )
