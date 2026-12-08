from __future__ import annotations

from datetime import datetime, timezone

import pytest

from domain.domain.engine.candidate_engine import (
    CandidateCalculationError,
    REJECT_EVIDENCE_UNAVAILABLE,
    calculate_opening_candidate_metrics,
    validate_option_contract_evidence,
)
from domain.domain.lifecycle_timing import (
    INSTRUMENT_POLICY_REGISTRY,
    instrument_policy_matches,
)
from domain.domain.opening_quote_policy import evaluate_option_quote_integrity
from src.application.opening_candidate_snapshot import build_scan_evidence_stats
from src.application.quality.scan_quality_checks import (
    SCAN_QUALITY_CHECK_ID,
    build_scan_quality_check,
)


def _valid_opening_row(**overrides):
    row = {
        "symbol": "NVDA",
        "market": "US",
        "currency": "USD",
        "option_type": "put",
        "contract_symbol": "US.NVDA261218P100000",
        "expiration": "2026-12-18",
        "dte": 20,
        "strike": 100.0,
        "spot": 120.0,
        "bid": 2.0,
        "ask": 2.2,
        "price_tick": 0.01,
        "multiplier": 100,
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "implied_volatility": 0.45,
        "term_matched_rv_status": "ok",
        "term_matched_rv": 0.35,
        "option_standard_type": "STANDARD",
        "stock_owner": "US.NVDA",
        "opening_contract_status": "ready",
        "opening_contract_reason_codes": [],
        "underlier_observation_status": "ready",
        "spot_observed_at_utc": "2026-12-02T15:30:00+00:00",
        "snapshot_received_at_utc": "2026-12-02T15:30:30+00:00",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("quote_side", ["buy", "sell"])
@pytest.mark.parametrize("mode,upper_bound", [("put", 100.0), ("call", 120.0)])
@pytest.mark.parametrize("integrity_mode", ["v2", "legacy_v1"])
def test_contract_characterization_integrity_upper_bound(quote_side, mode, upper_bound, integrity_mode):
    now = datetime(2026, 12, 2, 15, 31, tzinfo=timezone.utc)
    # Exactly one tick over the executable upper bound remains accepted;
    # the wide ask is deliberately much higher and must not set the bound.
    row = _valid_opening_row(option_type=mode, bid=upper_bound + 0.01, ask=200.0)
    assert validate_option_contract_evidence(
        row, mode=mode, quote_side=quote_side, now_utc=now, quote_integrity_mode=integrity_mode,
    ) == {
        "bid": upper_bound + 0.01, "ask": 200.0, "price_tick": 0.01,
        "multiplier": 100, "dte": 20, "strike": 100.0, "spot": 120.0,
    }

    row["bid"] = upper_bound + 0.02
    if integrity_mode == "legacy_v1":
        assert validate_option_contract_evidence(
            row, mode=mode, quote_side=quote_side, now_utc=now, quote_integrity_mode=integrity_mode,
        ) == {
            "bid": upper_bound + 0.02, "ask": 200.0, "price_tick": 0.01,
            "multiplier": 100, "dte": 20, "strike": 100.0, "spot": 120.0,
        }
    else:
        with pytest.raises(CandidateCalculationError) as caught:
            validate_option_contract_evidence(row, mode=mode, quote_side=quote_side, now_utc=now)
        message = "option quote failed integrity gate: option_quote_arbitrage_violation"
        metric = {"reason_code": "option_quote_arbitrage_violation",
                  "reason_codes": ["option_quote_arbitrage_violation"], "sync_drift_seconds": 30.0}
        assert type(caught.value) is CandidateCalculationError
        assert caught.value.args == (message,)
        assert vars(caught.value) == {
            "reason": "evidence_unavailable", "message": message,
            "metric_value": metric, "threshold": "executable_quote_bounds",
        }
        assert caught.value.to_payload() == {
            "rule": "evidence_unavailable", "message": message,
            "metric_value": metric, "threshold": "executable_quote_bounds",
        }


@pytest.mark.parametrize("quote_side", ["buy", "sell"])
@pytest.mark.parametrize("integrity_mode", ["v2", "legacy_v1"])
def test_contract_characterization_integrity_does_not_admit_iv_or_intrinsic_policy(quote_side, integrity_mode):
    # Evidence validation disables intrinsic lower bounds and only diagnoses IV.
    # The separate opening-metrics caller owns IV admission.
    row = _valid_opening_row(spot=80.0, implied_volatility=3.5)
    assert validate_option_contract_evidence(
        row, mode="put", quote_side=quote_side,
        now_utc=datetime(2026, 12, 2, 15, 31, tzinfo=timezone.utc), quote_integrity_mode=integrity_mode,
    ) == {
        "bid": 2.0, "ask": 2.2, "price_tick": 0.01, "multiplier": 100,
        "dte": 20, "strike": 100.0, "spot": 80.0,
    }


def test_executable_upper_bound_checks_bid_not_wide_ask() -> None:
    # Wide deep-ITM put offer (K=1.00, bid=0.90, ask=1.02) is NOT an arbitrage violation.
    res = evaluate_option_quote_integrity(
        option_type="put",
        bid=0.90,
        ask=1.02,
        strike=1.00,
        spot=0.10,
        price_tick=0.01,
        market="US",
        spot_observed_at_utc="2026-12-02T15:30:00+00:00",
        snapshot_received_at_utc="2026-12-02T15:30:20+00:00",
    )
    assert res.unavailable_reasons == ()

    # Executable bid > strike + tick IS an arbitrage violation.
    bad = evaluate_option_quote_integrity(
        option_type="put",
        bid=1.05,
        ask=1.10,
        strike=1.00,
        spot=0.10,
        price_tick=0.01,
    )
    assert "option_quote_arbitrage_violation" in bad.unavailable_reasons


def test_american_lower_bound_tolerance_and_hard_reject() -> None:
    # Intrinsic = 20.0; ask = 19.90 is within 1% + 1 tick -> flagged diagnostically, not rejected.
    mild = evaluate_option_quote_integrity(
        option_type="put",
        bid=19.80,
        ask=19.90,
        strike=120.0,
        spot=100.0,
        price_tick=0.01,
    )
    assert mild.unavailable_reasons == ()
    assert "quote_minor_american_bound_flag" in mild.diagnostic_flags

    # Ask severely below intrinsic * 0.99 - tick -> rejected.
    severe = evaluate_option_quote_integrity(
        option_type="put",
        bid=19.00,
        ask=19.50,
        strike=120.0,
        spot=100.0,
        price_tick=0.01,
    )
    assert "option_quote_arbitrage_violation" in severe.unavailable_reasons


def test_sync_drift_iv_bounds_first_30m_and_legacy_replay() -> None:
    now = datetime(2026, 12, 2, 15, 31, 0, tzinfo=timezone.utc)
    # 180s sync drift is rejected at ingest/policy gate (120s) and exempt for closed-market reference
    live_drift = evaluate_option_quote_integrity(
        option_type="put",
        bid=2.0,
        ask=2.2,
        strike=100.0,
        spot=120.0,
        price_tick=0.01,
        market="US",
        spot_observed_at_utc="2026-12-02T15:27:30+00:00",
        snapshot_received_at_utc="2026-12-02T15:30:30+00:00",
        is_closed_market_reference=False,
    )
    assert "option_spot_sync_drift_exceeded" in live_drift.unavailable_reasons

    closed_drift = evaluate_option_quote_integrity(
        option_type="put",
        bid=2.0,
        ask=2.2,
        strike=100.0,
        spot=120.0,
        price_tick=0.01,
        market="US",
        spot_observed_at_utc="2026-12-02T15:27:30+00:00",
        snapshot_received_at_utc="2026-12-02T15:30:30+00:00",
        is_closed_market_reference=True,
    )
    assert closed_drift.unavailable_reasons == ()

    # Downstream opening metrics preserves OM's independent 300s freshness contract
    row_drift = _valid_opening_row(
        spot_observed_at_utc="2026-12-02T15:27:30+00:00",
        snapshot_received_at_utc="2026-12-02T15:30:30+00:00",
    )
    ok_metrics = calculate_opening_candidate_metrics(row_drift, mode="put", now_utc=now)
    assert ok_metrics["sell_limit"] == 2.1

    # Anomalous IV rejected on v2 opening metrics, accepted on legacy_v1 replay, NOT rejected on buyback validation
    row_bad_iv = _valid_opening_row(implied_volatility=3.50)
    with pytest.raises(CandidateCalculationError) as iv_exc:
        calculate_opening_candidate_metrics(row_bad_iv, mode="put", now_utc=now)
    assert iv_exc.value.metric_value["reason_code"] == "iv_evidence_anomalous"

    legacy_metrics = calculate_opening_candidate_metrics(
        row_bad_iv, mode="put", now_utc=now, quote_integrity_mode="legacy_v1"
    )
    assert legacy_metrics["sell_limit"] == 2.1

    buy_row = _valid_opening_row(
        bid=0.0,
        ask=0.05,
        implied_volatility=3.50,
        opening_contract_status="ineligible",
        opening_contract_reason_codes=["option_no_current_bid"],
    )
    ev = validate_option_contract_evidence(buy_row, mode="put", quote_side="buy", now_utc=now)
    assert ev["bid"] == 0.0 and ev["ask"] == 0.05

    # First 30 minutes after US open (09:45 ET = 14:45 UTC in EST) -> diagnostic only
    early = evaluate_option_quote_integrity(
        option_type="put",
        bid=2.0,
        ask=2.2,
        strike=100.0,
        spot=120.0,
        price_tick=0.01,
        market="US",
        spot_observed_at_utc="2026-12-02T14:45:00+00:00",
        snapshot_received_at_utc="2026-12-02T14:45:10+00:00",
    )
    assert early.unavailable_reasons == ()
    assert "opening_session_first_30m" in early.diagnostic_flags


def test_instrument_policy_matches_current_legacy_and_rejects_drift() -> None:
    current_us = INSTRUMENT_POLICY_REGISTRY["US:standard_equity_option"]
    assert current_us["exercise_style"] == "american"
    assert instrument_policy_matches(dict(current_us), current_us) is True

    # Static hardcoded legacy v1 dictionary without exercise_style
    static_legacy_us = {
        "schema_version": "lifecycle_instrument_policy.v1",
        "policy_id": "us_standard_equity_option.v1",
        "market": "US",
        "contract_class": "standard_equity_option",
        "underlying_security_type": "equity",
        "settlement_style": "physical",
        "timezone": "America/New_York",
        "last_trade_session_close": "16:00:00",
        "half_trade_session_close": "13:00:00",
        "settlement_deadline_open_offset_minutes": 120,
    }
    assert instrument_policy_matches(static_legacy_us, current_us) is True
    assert instrument_policy_matches({**static_legacy_us, "exercise_style": "european"}, current_us) is False
    assert instrument_policy_matches({**static_legacy_us, "extra": 1}, current_us) is False
    assert instrument_policy_matches({**current_us, "settlement_style": "cash"}, current_us) is False


def test_scan_evidence_stats_and_observational_quality_check() -> None:
    decisions = [
        {"opening_decision": {"accepted": True, "rejects": []}} for _ in range(6)
    ] + [
        {
            "opening_decision": {
                "accepted": False,
                "rejects": [
                    {
                        "reason": REJECT_EVIDENCE_UNAVAILABLE,
                        "metric_value": {"reason_code": "iv_evidence_anomalous"},
                    }
                ],
            }
        }
        for _ in range(4)
    ]
    stats = build_scan_evidence_stats(
        decisions=decisions,
        run_id="run-1",
        account="lx",
        market="US",
        account_config_sha256="a" * 64,
    )
    assert stats["evaluated_contract_count"] == 10
    assert stats["evidence_unavailable_count"] == 4
    assert stats["eligibility_unresolved_ratio"] == 0.4

    warn_check = build_scan_quality_check(
        snapshot={"run_id": "run-1", "opening_status": "partial_data", "scan_evidence_stats": stats},
        account="lx",
        market="US",
        observed_at_utc="2026-12-02T15:35:00Z",
    )
    assert warn_check["check_id"] == SCAN_QUALITY_CHECK_ID
    assert warn_check["status"] == "warn"
    assert warn_check["extensions"]["observational_only"] is True

    # Missing stats on legacy snapshot -> unknown (never fake 0%)
    legacy_check = build_scan_quality_check(
        snapshot={"run_id": "run-old", "opening_status": "candidates_found"},
        account="lx",
        market="US",
        observed_at_utc="2026-12-02T15:35:00Z",
    )
    assert legacy_check["status"] == "unknown"
