from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from candidate_evidence_helpers import earnings_evidence, delta_evidence
from domain.domain.engine import (
    CandidateCalculationError,
    build_candidate_rank_key,
    calculate_opening_candidate_metrics,
    evaluate_opening_candidate_policy,
    explain_candidate_rank,
    rank_candidate_rows,
    validate_opening_contract_evidence,
)
from domain.domain.engine.candidate_engine import validate_option_contract_evidence


def _earnings_evidence(*, event_date: str | None = None) -> dict:
    return earnings_evidence(expiration="2026-09-18", market_date="2026-08-06", event_date=event_date)


def _opening_row(*, mode: str = "put", currency: str = "USD", **overrides):  # type: ignore[no-untyped-def]
    market = "HK" if currency == "HKD" else "US"
    owner = "HK.00700" if market == "HK" else "US.NVDA"
    row = {
        "symbol": "0700.HK" if market == "HK" else "NVDA",
        "market": market,
        "option_type": mode,
        "expiration": "2026-09-18",
        "dte": 43,
        "contract_symbol": f"{owner}260918{mode[0].upper()}00100000",
        "currency": currency,
        "strike": 100.0,
        "spot": 110.0,
        "bid": 1.00,
        "ask": 1.01,
        "price_tick": 0.05,
        "implied_volatility": 0.30,
        "term_matched_rv": 0.20,
        "term_matched_rv_status": "ok",
        "term_matched_rv_reason": None,
        "underlier_observation_status": "ready",
        "underlier_observation_reason_code": None,
        "option_standard_type": "STANDARD",
        "stock_owner": owner,
        "stock_type": "DRVT",
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "multiplier": 100,
        "opening_contract_status": "ready",
        "opening_contract_reason_codes": "",
        "snapshot_received_at_utc": datetime.now(timezone.utc).isoformat(),
        "max_new_contracts": 1,
        "covered_contracts_available": 1,
    }
    row.update(delta_evidence(mode=mode, observed_at=row["snapshot_received_at_utc"]))
    row.update(overrides)
    row.setdefault("spot_observed_at_utc", row["snapshot_received_at_utc"])
    return row


# Pre-refactor characterization: exercise public callers, never the private
# validator or replacement helpers. Expected errors include every public field.
_CONTRACT_NOW = datetime(2026, 8, 6, 15, tzinfo=timezone.utc)


def _contract_row(**overrides):
    return _opening_row(**{
        "snapshot_received_at_utc": "2026-08-06T14:59:00+00:00",
        "spot_observed_at_utc": "2026-08-06T14:59:00+00:00",
        **overrides,
    })


def _assert_contract_error(exc, reason, message, metric_value=None, threshold=None):
    assert type(exc) is CandidateCalculationError
    assert exc.args == (message,)
    assert str(exc) == message
    assert vars(exc) == {
        "reason": reason, "message": message,
        "metric_value": metric_value, "threshold": threshold,
    }
    assert exc.to_payload() == {
        "rule": reason, "message": message,
        "metric_value": metric_value, "threshold": threshold,
    }


@pytest.fixture(params=["opening", "sell", "buy"])
def contract_entry(request):
    def validate(row, **options):
        kwargs = {"mode": "put", "now_utc": _CONTRACT_NOW, **options}
        if request.param == "opening":
            return validate_opening_contract_evidence(row, **kwargs)
        return validate_option_contract_evidence(row, quote_side=request.param, **kwargs)
    return validate


@pytest.mark.parametrize(
    "overrides,reason,message,metric_value,threshold",
    [
        pytest.param(
            {"opening_contract_status": None, "underlier_observation_status": None},
            "evidence_unavailable", "normalized OpenD opening contract is not ready",
            {"status": None, "reason_codes": ""}, "ready", id="opening-status-before-underlier"),
        pytest.param(
            {"opening_contract_status": " Ineligible ", "opening_contract_reason_codes": ["option_suspended"],
             "snapshot_received_at_utc": None},
            "contract_ineligible", "normalized OpenD opening contract is not ready",
            {"status": "ineligible", "reason_codes": ["option_suspended"]}, "ready",
            id="ordinary-ineligible-before-freshness"),
        pytest.param(
            {"opening_contract_status": "data_unavailable", "opening_contract_reason_codes": ["provider_gap"]},
            "evidence_unavailable", "normalized OpenD opening contract is not ready",
            {"status": "data_unavailable", "reason_codes": ["provider_gap"]}, "ready", id="unavailable-status"),
        pytest.param(
            {"opening_contract_status": "ineligible", "opening_contract_reason_codes": "option_no_current_bid",
             "snapshot_received_at_utc": None},
            "contract_ineligible", "normalized OpenD opening contract is not ready",
            {"status": "ineligible", "reason_codes": "option_no_current_bid"}, "ready",
            id="string-reasons-do-not-enable-zero-bid-exception"),
        pytest.param(
            {"underlier_observation_status": None, "underlier_observation_reason_code": "source_gap",
             "snapshot_received_at_utc": None},
            "evidence_unavailable", "normalized OpenD underlier observation status is missing",
            {"status": None, "reason_code": "source_gap"}, "ready", id="underlier-before-receipt"),
        pytest.param(
            {"underlier_observation_status": " INELIGIBLE ", "underlier_observation_reason_code": "suspended",
             "snapshot_received_at_utc": None},
            "opening_underlier_not_ready", "normalized OpenD underlier observation is not ready",
            {"status": "ineligible", "reason_code": "suspended"}, "ready", id="underlier-not-ready"),
        pytest.param(
            {"snapshot_received_at_utc": None, "spot_observed_at_utc": None, "option_type": None},
            "evidence_unavailable", "OpenD option snapshot receipt timestamp is missing or invalid",
            {"snapshot_received_at_utc": None, "reason_code": "option_snapshot_receipt_missing"},
            "present UTC receipt", id="receipt-before-source-and-identity"),
        pytest.param(
            {"snapshot_received_at_utc": "2026-08-06T14:59:00"},
            "evidence_unavailable", "OpenD option snapshot receipt timestamp is missing or invalid",
            {"snapshot_received_at_utc": "2026-08-06T14:59:00", "reason_code": "option_snapshot_receipt_missing"},
            "present UTC receipt", id="naive-receipt"),
        pytest.param(
            {"snapshot_received_at_utc": "2026-08-06T15:00:01+00:00", "spot_observed_at_utc": None},
            "evidence_unavailable", "OpenD option snapshot receipt is in the future",
            {"snapshot_age_seconds": -1.0, "reason_code": "option_snapshot_receipt_in_future"},
            ">= 0", id="future-receipt-before-source"),
        pytest.param(
            {"snapshot_received_at_utc": "2026-08-06T14:54:59+00:00", "spot_observed_at_utc": None},
            "evidence_unavailable", "OpenD option snapshot is stale relative to the decision moment",
            {"snapshot_age_seconds": 301.0, "reason_code": "option_snapshot_stale"},
            300, id="stale-receipt-before-source"),
        pytest.param(
            {"spot_observed_at_utc": None, "option_type": None},
            "evidence_unavailable", "OpenD underlier source timestamp is missing or invalid",
            {"spot_observed_at_utc": None, "reason_code": "underlier_update_time_missing_or_invalid"},
            "present timezone-aware source time", id="source-before-identity"),
        pytest.param(
            {"spot_observed_at_utc": "2026-08-06T14:59:00"},
            "evidence_unavailable", "OpenD underlier source timestamp is missing or invalid",
            {"spot_observed_at_utc": "2026-08-06T14:59:00",
             "reason_code": "underlier_update_time_missing_or_invalid"},
            "present timezone-aware source time", id="naive-source"),
        pytest.param(
            {"spot_observed_at_utc": "2026-08-06T15:00:01+00:00"},
            "evidence_unavailable", "OpenD underlier source timestamp is in the future",
            {"spot_age_seconds": -1.0, "reason_code": "underlier_update_time_in_future"},
            ">= 0", id="future-source"),
        pytest.param(
            {"spot_observed_at_utc": "2026-08-06T14:54:59+00:00", "option_type": None},
            "evidence_unavailable", "OpenD underlier quote is stale relative to the decision moment",
            {"spot_age_seconds": 301.0, "reason_code": "underlier_quote_stale"},
            300, id="stale-source-before-identity"),
        pytest.param(
            {"option_type": None, "option_standard_type": "NON_STANDARD"},
            "evidence_unavailable", "OpenD option type evidence is missing", None, "put",
            id="missing-type-before-standard"),
        pytest.param(
            {"option_type": " CALL ", "option_standard_type": None},
            "option_type_mismatch", "option type does not match strategy mode", "call", "put",
            id="wrong-type-before-missing-standard"),
        pytest.param(
            {"option_standard_type": None, "stock_owner": None},
            "evidence_unavailable", "OpenD option standard type evidence is missing", None, "STANDARD",
            id="standard-before-owner"),
        pytest.param(
            {"option_standard_type": " non_standard ", "stock_owner": None},
            "option_non_standard", "only OpenD STANDARD option contracts are eligible",
            " non_standard ", "STANDARD", id="nonstandard-preserves-raw-metric"),
        pytest.param(
            {"stock_owner": " ", "bid": -1},
            "evidence_unavailable", "OpenD stock_owner binding is required", None, "non-empty",
            id="owner-before-prices"),
        pytest.param(
            {"bid": -1, "ask": 0}, "bid_non_positive", "bid must be positive", -1.0, 0,
            id="bid-before-ask"),
        pytest.param(
            {"ask": 0, "price_tick": 0}, "ask_non_positive", "ask must be positive", 0.0, 0,
            id="ask-before-tick"),
        pytest.param(
            {"bid": 2, "ask": 1, "price_tick": None},
            "option_ask_below_bid", "ask must be greater than or equal to bid",
            {"bid": 2.0, "ask": 1.0}, "ask >= bid", id="spread-before-tick"),
        pytest.param(
            {"price_tick": None, "multiplier": None},
            "price_tick_missing_or_invalid", "price_tick must be a finite positive number", None, "> 0",
            id="tick-before-multiplier"),
        pytest.param(
            {"multiplier": None, "chain_multiplier": None, "snapshot_multiplier": None},
            "evidence_unavailable", "OpenD multiplier binding is missing", {"multiplier": None},
            "positive integer", id="first-missing-multiplier"),
        pytest.param(
            {"multiplier": -1, "chain_multiplier": None},
            "evidence_unavailable", "OpenD chain_multiplier binding is missing", {"chain_multiplier": None},
            "positive integer", id="all-bindings-presence-before-numeric-validity"),
        pytest.param(
            {"chain_multiplier": "bad", "snapshot_multiplier": None},
            "evidence_unavailable", "OpenD snapshot_multiplier binding is missing", {"snapshot_multiplier": None},
            "positive integer", id="snapshot-presence-before-chain-validity"),
        pytest.param(
            {"multiplier": 1.5, "chain_multiplier": -1},
            "multiplier_not_integer", "multiplier must be a positive integer", 1.5, "positive integer",
            id="multiplier-validity-before-chain-validity"),
        pytest.param(
            {"chain_multiplier": 1.5, "snapshot_multiplier": -1},
            "chain_multiplier_not_integer", "chain_multiplier must be a positive integer", 1.5, "positive integer",
            id="chain-validity-before-snapshot-validity"),
        pytest.param(
            {"snapshot_multiplier": -1, "dte": 0},
            "snapshot_multiplier_non_positive", "snapshot_multiplier must be positive", -1.0, 0,
            id="snapshot-validity-before-dte"),
        pytest.param(
            {"chain_multiplier": 50, "dte": 0},
            "option_multiplier_conflict", "chain and snapshot multiplier bindings disagree",
            {"multiplier": 100, "chain_multiplier": 50, "snapshot_multiplier": 100}, "all equal",
            id="multiplier-conflict-before-dte"),
        pytest.param(
            {"dte": 0, "strike": 0}, "dte_non_positive", "dte must be positive", 0.0, 0,
            id="dte-before-strike"),
        pytest.param(
            {"strike": 0, "spot": 0}, "strike_non_positive", "strike must be positive", 0.0, 0,
            id="strike-before-spot"),
        pytest.param(
            {"bid": 101, "ask": 102, "spot": 0}, "spot_non_positive", "spot must be positive", 0.0, 0,
            id="spot-before-integrity"),
    ],
)
def test_contract_characterization_error_payload_and_order(
    contract_entry, overrides, reason, message, metric_value, threshold,
):
    row = _contract_row(**overrides)
    before = deepcopy(row)
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(row)
    _assert_contract_error(caught.value, reason, message, metric_value, threshold)
    assert row == before


@pytest.mark.parametrize("field", [
    "bid", "ask", "price_tick", "multiplier", "chain_multiplier", "snapshot_multiplier", "dte", "strike", "spot",
])
@pytest.mark.parametrize("value", ["bad", 0, -1], ids=["invalid", "zero", "negative"])
@pytest.mark.parametrize("integrity_mode", ["v2", "legacy_v1"])
def test_contract_characterization_numeric_errors(field, value, integrity_mode):
    with pytest.raises(CandidateCalculationError) as caught:
        validate_opening_contract_evidence(
            _contract_row(**{field: value}), mode="put", now_utc=_CONTRACT_NOW,
            quote_integrity_mode=integrity_mode,
        )
    if value == "bad":
        _assert_contract_error(caught.value, f"{field}_missing_or_invalid",
            f"{field} must be a finite positive number", value, "> 0")
    else:
        _assert_contract_error(caught.value, f"{field}_non_positive",
            f"{field} must be positive", float(value), 0)


@pytest.mark.parametrize("field", ["multiplier", "chain_multiplier", "snapshot_multiplier", "dte"])
def test_contract_characterization_integer_errors(field, contract_entry):
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(_contract_row(**{field: 1.5}))
    _assert_contract_error(caught.value, f"{field}_not_integer",
        f"{field} must be a positive integer", 1.5, "positive integer")


@pytest.mark.parametrize("quote_side,mode,expected", [
    ("invalid", "invalid", "quote_side must be buy or sell"),
    ("sell", "invalid", "unsupported candidate strategy mode: invalid"),
    ("buy", None, "unsupported candidate strategy mode: None"),
])
def test_contract_characterization_argument_order(quote_side, mode, expected):
    with pytest.raises(ValueError) as caught:
        validate_option_contract_evidence([], mode=mode, quote_side=quote_side, now_utc=_CONTRACT_NOW)
    assert type(caught.value) is ValueError
    assert caught.value.args == (expected,)


@pytest.mark.parametrize("raw", [None, [], "row"])
def test_contract_characterization_non_object(raw, contract_entry):
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(raw)
    _assert_contract_error(caught.value, "candidate_input_invalid",
        "candidate input must be an object", type(raw).__name__, "object")


@pytest.mark.parametrize("overrides,options", [
    pytest.param({}, {}, id="ordinary"),
    pytest.param({"snapshot_received_at_utc": "2026-08-06T14:55:00Z",
                  "spot_observed_at_utc": "2026-08-06T14:55:00Z"}, {}, id="both-at-300s"),
    pytest.param({"snapshot_received_at_utc": "2026-08-06T23:00:00+08:00",
                  "spot_observed_at_utc": "2026-08-06T23:00:00+08:00"}, {}, id="aware-offset-at-zero-age"),
    pytest.param({"snapshot_received_at_utc": "2026-08-06T14:50:00Z"},
                 {"max_snapshot_age_seconds": 600}, id="custom-receipt-window-and-sync-limit"),
    pytest.param({"snapshot_received_at_utc": "2026-08-06T15:00:00Z",
                  "spot_observed_at_utc": "2026-08-06T14:55:00Z"}, {}, id="sync-at-300s-not-policy-120s"),
    pytest.param({"option_type": " PUT ", "option_standard_type": " standard ",
                  "opening_contract_status": " READY ", "underlier_observation_status": " READY ",
                  "bid": "1.0", "ask": "1.01", "multiplier": "100", "dte": "43"},
                 {"mode": " PUT "}, id="normalization"),
])
def test_contract_characterization_complete_return_and_no_mutation(contract_entry, overrides, options):
    row = _contract_row(**overrides)
    before = deepcopy(row)
    assert contract_entry(row, **options) == {
        "bid": 1.0, "ask": 1.01, "price_tick": 0.05, "multiplier": 100,
        "dte": 43, "strike": 100.0, "spot": 110.0,
    }
    assert row == before


def test_contract_characterization_custom_receipt_limit_does_not_relax_spot(contract_entry):
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(_contract_row(spot_observed_at_utc="2026-08-06T14:54:59Z"),
                       max_snapshot_age_seconds=600)
    _assert_contract_error(caught.value, "evidence_unavailable",
        "OpenD underlier quote is stale relative to the decision moment",
        {"spot_age_seconds": 301.0, "reason_code": "underlier_quote_stale"}, 300)


@pytest.mark.parametrize("quote_side", ["buy", "sell"])
@pytest.mark.parametrize("reason_codes", [
    ["option_no_current_bid"], ("option_no_current_bid", "option_no_current_bid"),
], ids=["list", "duplicate-tuple"])
def test_contract_characterization_zero_bid_side_difference(quote_side, reason_codes):
    row = _contract_row(bid=0, opening_contract_status="ineligible", opening_contract_reason_codes=reason_codes)
    before = deepcopy(row)
    if quote_side == "buy":
        assert validate_option_contract_evidence(row, mode="put", quote_side=quote_side, now_utc=_CONTRACT_NOW) == {
            "bid": 0.0, "ask": 1.01, "price_tick": 0.05, "multiplier": 100,
            "dte": 43, "strike": 100.0, "spot": 110.0,
        }
    else:
        with pytest.raises(CandidateCalculationError) as caught:
            validate_option_contract_evidence(row, mode="put", quote_side=quote_side, now_utc=_CONTRACT_NOW)
        _assert_contract_error(caught.value, "contract_ineligible", "normalized OpenD contract has no current bid",
            {"status": "ineligible", "reason_codes": reason_codes}, "ready")
    assert row == before


@pytest.mark.parametrize("quote_side", ["buy", "sell"])
@pytest.mark.parametrize("overrides,reason,message,metric_value,threshold", [
    pytest.param({"snapshot_received_at_utc": "2026-08-06T14:54:59Z", "option_type": None},
        "evidence_unavailable", "OpenD option snapshot is stale relative to the decision moment",
        {"snapshot_age_seconds": 301.0, "reason_code": "option_snapshot_stale"}, 300,
        id="receipt-before-no-bid"),
    pytest.param({"spot_observed_at_utc": "2026-08-06T14:54:59Z", "option_type": None},
        "evidence_unavailable", "OpenD underlier quote is stale relative to the decision moment",
        {"spot_age_seconds": 301.0, "reason_code": "underlier_quote_stale"}, 300,
        id="source-before-no-bid"),
    pytest.param({"underlier_observation_status": "market_closed", "underlier_observation_reason_code": "closed"},
        "opening_underlier_not_ready", "normalized OpenD underlier observation is not ready",
        {"status": "market_closed", "reason_code": "closed"}, "ready", id="underlier-before-no-bid"),
    pytest.param({"opening_contract_reason_codes": ["option_no_current_bid", "option_suspended"], "option_type": None},
        "contract_ineligible", "normalized OpenD contract has no current bid",
        {"status": "ineligible", "reason_codes": ["option_no_current_bid", "option_suspended"]}, "ready",
        id="mixed-reasons-never-buyback-before-identity"),
    pytest.param({"bid": 1, "option_type": None},
        "contract_ineligible", "normalized OpenD contract has no current bid",
        {"status": "ineligible", "reason_codes": ["option_no_current_bid"]}, "ready",
        id="nonzero-bid-does-not-enable-buyback"),
])
def test_contract_characterization_no_bid_order(quote_side, overrides, reason, message, metric_value, threshold):
    row = _contract_row(**{
        "bid": 0, "opening_contract_status": "ineligible",
        "opening_contract_reason_codes": ["option_no_current_bid"], **overrides,
    })
    with pytest.raises(CandidateCalculationError) as caught:
        validate_option_contract_evidence(row, mode="put", quote_side=quote_side, now_utc=_CONTRACT_NOW)
    _assert_contract_error(caught.value, reason, message, metric_value, threshold)


@pytest.mark.parametrize("overrides,reason,message,metric_value,threshold", [
    pytest.param({"option_type": None}, "evidence_unavailable", "OpenD option type evidence is missing",
                 None, "put", id="identity-still-required"),
    pytest.param({"ask": 0}, "ask_non_positive", "ask must be positive", 0.0, 0, id="zero-ask-not-buyable"),
    pytest.param({"ask": None}, "ask_missing_or_invalid", "ask must be a finite positive number",
                 None, "> 0", id="missing-ask-not-buyable"),
    pytest.param({"snapshot_multiplier": 50}, "option_multiplier_conflict",
        "chain and snapshot multiplier bindings disagree",
        {"multiplier": 100, "chain_multiplier": 100, "snapshot_multiplier": 50}, "all equal",
        id="multiplier-still-required"),
])
def test_contract_characterization_buyback_exception_is_narrow(overrides, reason, message, metric_value, threshold):
    with pytest.raises(CandidateCalculationError) as caught:
        validate_option_contract_evidence(_contract_row(
            bid=0, opening_contract_status="ineligible", opening_contract_reason_codes=["option_no_current_bid"],
            **overrides), mode="put", quote_side="buy", now_utc=_CONTRACT_NOW)
    _assert_contract_error(caught.value, reason, message, metric_value, threshold)


_REFERENCE_NOW = datetime(2026, 8, 9, 15, tzinfo=timezone.utc)


def _reference_contract_row(**overrides):
    # Static provider evidence: do not derive the expected reference with the
    # resolver under test. Sunday query DTE=40, Friday reference DTE=42.
    return _contract_row(**{
        "underlier_observation_status": "market_closed", "market_state": "CLOSED",
        "underlier_sec_status": "NORMAL", "underlier_suspension": False,
        "spot_observed_at_utc": "2026-08-07T20:00:00+00:00",
        "snapshot_received_at_utc": "2026-08-09T14:59:00+00:00", "dte": 40, "reference_dte": 42,
        "closed_market_reference": {
            "market": "US", "reference_date": "2026-08-07",
            "underlying_observed_at_utc": "2026-08-07T20:00:00+00:00",
            "valid_until_utc": "2026-08-10T13:30:00+00:00", "market_state": "CLOSED",
            "calendar": {"request_start": "2026-08-06", "request_end": "2026-08-10",
                "sessions": {"2026-08-07": "WHOLE", "2026-08-10": "WHOLE"},
                "coverage_complete": True, "pagination_complete": True},
        },
        **overrides,
    })


@pytest.mark.parametrize("integrity_mode", ["v2", "legacy_v1"])
@pytest.mark.parametrize("decision_time,receipt", [
    (_REFERENCE_NOW, "2026-08-09T14:59:00+00:00"),
    (datetime(2026, 8, 10, 0, 30, tzinfo=timezone.utc), "2026-08-10T00:29:00+00:00"),
], ids=["sunday", "utc-monday-still-sunday-in-us"])
def test_contract_characterization_reference_returns_reference_dte(contract_entry, integrity_mode, decision_time, receipt):
    row = _reference_contract_row(snapshot_received_at_utc=receipt)
    before = deepcopy(row)
    assert contract_entry(row, now_utc=decision_time, allow_closed_market_reference=True,
                          quote_integrity_mode=integrity_mode) == {
        "bid": 1.0, "ask": 1.01, "price_tick": 0.05, "multiplier": 100,
        "dte": 42, "strike": 100.0, "spot": 110.0,
    }
    assert row == before


@pytest.mark.parametrize("field", [
    "market", "reference_date", "underlying_observed_at_utc", "valid_until_utc", "market_state",
])
def test_contract_characterization_reference_rechecks_every_sealed_field(contract_entry, field):
    row = _reference_contract_row(snapshot_received_at_utc=None)
    row["closed_market_reference"][field] = "tampered"
    before = deepcopy(row)
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(row, now_utc=_REFERENCE_NOW, allow_closed_market_reference=True)
    _assert_contract_error(caught.value, "evidence_unavailable",
        "closed-market reference evidence is unavailable", "closed_market_reference_mismatch",
        "verified latest trading date")
    assert type(caught.value.__cause__) is ValueError
    assert row == before


@pytest.mark.parametrize("overrides,reason,message,metric_value,threshold", [
    pytest.param({"closed_market_reference": {}, "snapshot_received_at_utc": None}, "evidence_unavailable",
        "closed-market reference evidence is unavailable", "'calendar'", "verified latest trading date",
        id="missing-calendar-before-receipt"),
    pytest.param({"closed_market_reference": None, "snapshot_received_at_utc": None}, "evidence_unavailable",
        "closed-market reference evidence is unavailable", "'NoneType' object is not subscriptable",
        "verified latest trading date", id="invalid-reference-container"),
    pytest.param({"underlier_sec_status": "SUSPENDED"}, "evidence_unavailable",
        "closed-market reference evidence is unavailable", "security_not_normal", "verified latest trading date",
        id="reference-revalidates-observation"),
    pytest.param({"opening_contract_status": "market_closed"}, "evidence_unavailable",
        "normalized OpenD opening contract is not ready", {"status": "market_closed", "reason_codes": ""},
        "ready", id="reference-does-not-bypass-option-status"),
    pytest.param({"snapshot_received_at_utc": "2026-08-09T14:54:59Z"}, "evidence_unavailable",
        "OpenD option snapshot is stale relative to the decision moment",
        {"snapshot_age_seconds": 301.0, "reason_code": "option_snapshot_stale"}, 300,
        id="reference-does-not-exempt-receipt"),
    pytest.param({"dte": 39, "strike": 0}, "evidence_unavailable",
        "reference and query DTE evidence disagree", None, "expiry bound to both dates",
        id="query-dte-before-strike"),
    pytest.param({"reference_dte": 41}, "evidence_unavailable",
        "reference and query DTE evidence disagree", None, "expiry bound to both dates", id="wrong-reference-dte"),
    pytest.param({"reference_dte": None}, "evidence_unavailable",
        "reference and query DTE evidence disagree", None, "expiry bound to both dates", id="missing-reference-dte"),
    pytest.param({"expiration": "not-a-date"}, "evidence_unavailable",
        "reference and query DTE evidence disagree", None, "expiry bound to both dates", id="invalid-expiration"),
])
def test_contract_characterization_reference_error_order(
    contract_entry, overrides, reason, message, metric_value, threshold,
):
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(_reference_contract_row(**overrides), now_utc=_REFERENCE_NOW, allow_closed_market_reference=True)
    _assert_contract_error(caught.value, reason, message, metric_value, threshold)


def test_contract_characterization_reference_requires_opt_in(contract_entry):
    with pytest.raises(CandidateCalculationError) as caught:
        contract_entry(_reference_contract_row(), now_utc=_REFERENCE_NOW)
    _assert_contract_error(caught.value, "opening_underlier_not_ready",
        "normalized OpenD underlier observation is not ready", {"status": "market_closed", "reason_code": None},
        "ready")


def test_contract_characterization_ready_does_not_consume_reference(contract_entry):
    row = _contract_row(closed_market_reference={"invalid": True}, reference_dte=999)
    assert contract_entry(row, allow_closed_market_reference=True) == {
        "bid": 1.0, "ask": 1.01, "price_tick": 0.05, "multiplier": 100,
        "dte": 43, "strike": 100.0, "spot": 110.0,
    }


@pytest.mark.parametrize("quote_side", ["buy", "sell"])
def test_contract_characterization_ready_zero_bid_is_side_specific(quote_side):
    row = _contract_row(bid=0)
    if quote_side == "buy":
        assert validate_option_contract_evidence(row, mode="put", quote_side="buy", now_utc=_CONTRACT_NOW) == {
            "bid": 0.0, "ask": 1.01, "price_tick": 0.05, "multiplier": 100,
            "dte": 43, "strike": 100.0, "spot": 110.0,
        }
    else:
        with pytest.raises(CandidateCalculationError) as caught:
            validate_option_contract_evidence(row, mode="put", quote_side="sell", now_utc=_CONTRACT_NOW)
        _assert_contract_error(caught.value, "bid_non_positive", "bid must be positive", 0.0, 0)


@pytest.mark.parametrize("integrity_mode,allow_reference", [
    ("v2", False), ("v2", True), ("legacy_v1", False),
])
def test_contract_characterization_metrics_preserve_complete_output_and_diagnostics(integrity_mode, allow_reference):
    row = _contract_row(snapshot_received_at_utc="2026-08-06T13:45:00+00:00",
                        spot_observed_at_utc="2026-08-06T13:45:00+00:00")
    before = deepcopy(row)
    expected = {
        "raw_mid": 1.005, "mid": 1.005, "raw_spread": 0.01, "spread": 0.01,
        "spread_ratio": 0.0099502488, "half_spread_cost": 0.5, "price_tick": 0.05,
        "sell_limit": 1.05, "gross_premium": 105.0, "gross_income": 105.0,
        "estimated_full_sell_fees": 2.8233, "futu_fee": 2.8233,
        "fee_schedule_version": "futu_option_sell_fee.v1",
        "fee_basis": "futu_us_candidate_upper_bound_2026-08-06",
        "fee_schedule_url": "https://www.futuhk.com/en/support/topic2_283",
        "net_income": 102.1767, "implied_volatility": 0.3, "term_matched_rv": 0.2,
        "iv_rv_ratio": 1.5, "iv_minus_rv": 0.1, "assignment_notional": 10000.0,
        "put_cash_required": 10000.0, "net_cash_basis": 9897.8233, "cash_basis": 9897.8233,
        "period_net_return": 0.0103231485, "period_net_return_on_cash_basis": 0.0103231485,
        "annualized_net_return": 0.0876267259, "annualized_net_return_on_cash_basis": 0.0876267259,
        "max_profit_per_share": 1.021767, "max_profit_per_contract": 102.1767,
        "max_loss_per_share": 98.978233, "max_loss_per_contract": 9897.8233,
        "breakeven": 98.978233, "net_assignment_discount_pct": 0.1001978818, "otm_pct": 0.0909090909,
    }
    if integrity_mode == "v2":
        expected["quote_integrity_mode"] = "v2"
        if not allow_reference:
            expected["quote_diagnostic_flags"] = ["opening_session_first_30m"]
    assert calculate_opening_candidate_metrics(
        row, mode="put", now_utc=datetime(2026, 8, 6, 13, 46, tzinfo=timezone.utc),
        quote_integrity_mode=integrity_mode, allow_closed_market_reference=allow_reference,
    ) == expected
    assert row == before


def test_sell_put_uses_tick_rounded_wait_price_and_net_cash_period_return() -> None:
    metrics = calculate_opening_candidate_metrics(
        _opening_row(),
        mode="put",
        cny_per_currency_unit=7.2,
    )

    assert metrics["raw_mid"] == 1.005
    assert metrics["sell_limit"] == 1.05
    assert metrics["gross_premium"] == 105.0
    assert metrics["fee_schedule_version"] == "futu_option_sell_fee.v1"
    assert metrics["fee_basis"] == "futu_us_candidate_upper_bound_2026-08-06"
    assert metrics["assignment_notional"] == 10000.0
    assert metrics["net_cash_basis"] == metrics["assignment_notional"] - metrics["net_income"]
    assert metrics["period_net_return_on_cash_basis"] == round(
        metrics["net_income"] / metrics["net_cash_basis"],
        10,
    )
    assert metrics["net_income_cny"] == round(metrics["net_income"] * 7.2, 6)


def test_covered_call_uses_current_market_value_and_same_hk_formula_contract() -> None:
    metrics = calculate_opening_candidate_metrics(
        _opening_row(
            mode="call",
            currency="HKD",
            symbol="0700.HK",
            strike=120.0,
            spot=110.0,
        ),
        mode="call",
        avg_cost=90.0,
    )

    assert metrics["current_market_value"] == 11000.0
    assert metrics["period_net_premium_return"] == round(
        metrics["net_income"] / 11000.0,
        10,
    )
    assert metrics["fee_basis"].startswith("futu_hk_")
    assert metrics["if_exercised_total_return"] > 0


def test_candidate_calculation_never_defaults_multiplier_or_legacy_rv() -> None:
    row = _opening_row(multiplier=None, term_matched_rv=None, realized_volatility_estimate=0.20)
    with pytest.raises(CandidateCalculationError) as _caught:
        calculate_opening_candidate_metrics(row, mode="put")
    exc = _caught.value
    assert exc.reason == "evidence_unavailable"


def test_opening_contract_evidence_returns_only_validated_contract_values() -> None:
    decision_now = datetime(2026, 8, 6, 15, 0, 0, tzinfo=timezone.utc)

    evidence = validate_opening_contract_evidence(
        _opening_row(snapshot_received_at_utc="2026-08-06T14:59:00+00:00"),
        mode="put",
        now_utc=decision_now,
    )

    assert evidence == {
        "bid": 1.0,
        "ask": 1.01,
        "price_tick": 0.05,
        "multiplier": 100,
        "dte": 43,
        "strike": 100.0,
        "spot": 110.0,
    }


@pytest.mark.parametrize(
    "missing_field",
    [
        "opening_contract_status",
        "underlier_observation_status",
        "snapshot_received_at_utc",
        "option_type",
        "option_standard_type",
        "stock_owner",
        "multiplier",
        "chain_multiplier",
        "snapshot_multiplier",
    ],
)
def test_missing_opening_contract_identity_is_evidence_unavailable(
    missing_field: str,
) -> None:
    row = _opening_row()
    row.pop(missing_field)

    with pytest.raises(CandidateCalculationError) as exc_info:
        validate_opening_contract_evidence(row, mode="put")

    assert exc_info.value.reason == "evidence_unavailable"


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        (
            {
                "opening_contract_status": "ineligible",
                "opening_contract_reason_codes": ["option_suspended"],
            },
            "contract_ineligible",
        ),
        ({"option_standard_type": "NON_STANDARD"}, "option_non_standard"),
        ({"option_type": "call"}, "option_type_mismatch"),
        ({"snapshot_multiplier": 50}, "option_multiplier_conflict"),
    ],
)
def test_explicit_opening_contract_conflicts_remain_deterministic_rejects(
    overrides: dict,
    expected_reason: str,
) -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        validate_opening_contract_evidence(
            _opening_row(**overrides),
            mode="put",
        )

    assert exc_info.value.reason == expected_reason


def test_candidate_calculation_rejects_unavailable_term_matched_rv() -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                term_matched_rv=None,
                term_matched_rv_status="data_unavailable",
                term_matched_rv_reason="qfq_history_session_gap",
            ),
            mode="put",
        )

    assert exc_info.value.reason == "term_matched_rv_unavailable"
    assert exc_info.value.threshold == "ok"


def test_candidate_calculation_fails_only_the_contract_when_fee_schedule_is_unavailable() -> None:
    with pytest.raises(CandidateCalculationError) as _caught:
        calculate_opening_candidate_metrics(
            _opening_row(currency="CNY"),
            mode="put",
        )
    exc = _caught.value
    assert exc.reason == "option_fee_estimate_unavailable"
    assert exc.metric_value == "CNY"


def test_scan_adapters_use_the_same_canonical_calculation() -> None:
    import pandas as pd

    from src.application.scan_sell_call import compute_metrics as compute_call_metrics
    from src.application.scan_sell_put import compute_metrics as compute_put_metrics

    put_row = _opening_row(bid=1.0, ask=1.01, price_tick=0.05)
    put_domain = calculate_opening_candidate_metrics(put_row, mode="put")
    put_scan = compute_put_metrics(pd.Series(put_row))
    assert put_scan is not None

    call_row = _opening_row(
        mode="call",
        strike=120.0,
        bid=1.0,
        ask=1.01,
        price_tick=0.05,
    )
    call_domain = calculate_opening_candidate_metrics(
        call_row,
        mode="call",
        avg_cost=90.0,
    )
    call_scan = compute_call_metrics(pd.Series(call_row), avg_cost=90.0)
    assert call_scan is not None

    canonical_fields = {
        "raw_mid",
        "raw_spread",
        "sell_limit",
        "estimated_full_sell_fees",
        "net_income",
        "term_matched_rv",
        "iv_rv_ratio",
        "iv_minus_rv",
    }
    assert {key: put_scan[key] for key in canonical_fields} == {
        key: put_domain[key] for key in canonical_fields
    }
    assert {key: call_scan[key] for key in canonical_fields} == {
        key: call_domain[key] for key in canonical_fields
    }
    assert call_scan["period_net_premium_return"] == call_domain[
        "period_net_premium_return"
    ]


def test_common_policy_uses_cny_iv_rv_spread_and_opend_earnings_only() -> None:
    metrics = calculate_opening_candidate_metrics(
        _opening_row(bid=2.0, ask=2.2, price_tick=0.01),
        mode="put",
        cny_per_currency_unit=7.2,
    )
    row = {
        **_opening_row(bid=2.0, ask=2.2, price_tick=0.01),
        **metrics,
        **_earnings_evidence(),
    }
    assert evaluate_opening_candidate_policy(row, mode="put")["accepted"] is True

    rejected = evaluate_opening_candidate_policy(
        {**row, **_earnings_evidence(event_date="2026-09-12")},
        mode="put",
    )
    assert rejected["rejects"][0]["reason"] == "risk_earnings_event"


@pytest.mark.parametrize(
    ("market", "currency", "mode"),
    [
        ("US", "USD", "put"),
        ("US", "USD", "call"),
        ("HK", "HKD", "put"),
        ("HK", "HKD", "call"),
    ],
)
def test_opening_policy_matrix_accepts_us_hk_put_and_call(
    market: str,
    currency: str,
    mode: str,
) -> None:
    strike = 120.0 if mode == "call" else 100.0
    fx_to_cny = 7.2 if currency == "USD" else 0.92
    source = _opening_row(
        mode=mode,
        currency=currency,
        market=market,
        strike=strike,
        bid=2.0,
        ask=2.1,
        price_tick=0.05,
    )
    metrics = calculate_opening_candidate_metrics(
        source,
        mode=mode,
        avg_cost=90.0 if mode == "call" else None,
        cny_per_currency_unit=fx_to_cny,
    )

    decision = evaluate_opening_candidate_policy(
        {
            **source,
            **metrics,
            **_earnings_evidence(),
        },
        mode=mode,
    )

    assert decision["accepted"] is True
    assert decision["rejects"] == []


def test_market_closed_contract_fails_closed_before_candidate_calculation() -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                opening_contract_status="market_closed",
                underlier_observation_status="market_closed",
                underlier_observation_reason_code="market_closed",
            ),
            mode="put",
        )

    assert exc_info.value.reason == "evidence_unavailable"


def test_ineligible_contract_is_contract_ineligible_not_input_invalid() -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                opening_contract_status="ineligible",
                opening_contract_reason_codes=["option_non_standard"],
            ),
            mode="put",
        )

    assert exc_info.value.reason == "contract_ineligible"


def test_no_current_bid_ineligible_contract_is_contract_ineligible() -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                opening_contract_status="ineligible",
                opening_contract_reason_codes=["option_no_current_bid"],
            ),
            mode="put",
        )

    assert exc_info.value.reason == "contract_ineligible"
    assert exc_info.value.metric_value["reason_codes"] == [
        "option_no_current_bid"
    ]


def test_data_unavailable_contract_is_evidence_unavailable() -> None:
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                opening_contract_status="data_unavailable",
                opening_contract_reason_codes=["option_snapshot_stale"],
            ),
            mode="put",
        )

    assert exc_info.value.reason == "evidence_unavailable"


def test_snapshot_stale_at_decision_moment_fails_closed() -> None:
    """A snapshot fetched >300s before the decision moment must be rejected at
    decision time even though the fetch-time observation was ready."""
    stale_received = datetime(2026, 8, 6, 14, 50, 0, tzinfo=timezone.utc)
    decision_now = datetime(2026, 8, 6, 15, 0, 1, tzinfo=timezone.utc)  # 601s later
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(
                snapshot_received_at_utc=stale_received.isoformat(),
            ),
            mode="put",
            now_utc=decision_now,
        )

    assert exc_info.value.reason == "evidence_unavailable"


def test_snapshot_missing_receipt_fails_closed_at_decision_moment() -> None:
    row = _opening_row()
    row.pop("snapshot_received_at_utc", None)
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(row, mode="put")

    assert exc_info.value.reason == "evidence_unavailable"


def test_snapshot_future_receipt_fails_closed_at_decision_moment() -> None:
    decision_now = datetime(2026, 8, 6, 15, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(CandidateCalculationError) as exc_info:
        calculate_opening_candidate_metrics(
            _opening_row(snapshot_received_at_utc="2026-08-06T15:00:01+00:00"),
            mode="put",
            now_utc=decision_now,
        )

    assert exc_info.value.reason == "evidence_unavailable"


def test_fresh_snapshot_at_decision_moment_passes() -> None:
    received = datetime(2026, 8, 6, 14, 59, 0, tzinfo=timezone.utc)
    decision_now = datetime(2026, 8, 6, 15, 0, 0, tzinfo=timezone.utc)  # 60s later
    metrics = calculate_opening_candidate_metrics(
        _opening_row(snapshot_received_at_utc=received.isoformat()),
        mode="put",
        now_utc=decision_now,
    )

    assert metrics["raw_mid"] == pytest.approx(1.005)




def test_covered_call_rank_uses_anchored_period_band_then_higher_strike() -> None:
    rows = [
        {
            "symbol": "NVDA",
            "contract_symbol": "HIGH_RETURN_LOW_STRIKE",
            "period_net_premium_return": 0.0100,
            "strike": 110,
            "spread_ratio": 0.03,
            "open_interest": 100,
            "net_income": 100,
        },
        {
            "symbol": "NVDA",
            "contract_symbol": "NEAR_RETURN_HIGH_STRIKE",
            "period_net_premium_return": 0.0081,
            "strike": 120,
            "spread_ratio": 0.04,
            "open_interest": 0,
            "net_income": 90,
        },
        {
            "symbol": "NVDA",
            "contract_symbol": "NEXT_BAND",
            "period_net_premium_return": 0.0079,
            "strike": 130,
            "spread_ratio": 0.01,
            "open_interest": 1000,
            "net_income": 80,
        },
    ]

    ranked = rank_candidate_rows(rows, mode="call")
    assert [row["contract_symbol"] for row in ranked] == [
        "NEAR_RETURN_HIGH_STRIKE",
        "HIGH_RETURN_LOW_STRIKE",
        "NEXT_BAND",
    ]
    explanation = explain_candidate_rank(ranked[0], mode="call")
    assert explanation["primary_drivers"] == ["period_net_premium_return"]
    assert "持有期净权利金收益分带" in explanation["rank_reason"]


@pytest.mark.parametrize("mode", ["call", "put"])
@pytest.mark.parametrize("field", ["symbol_concentration_after", "spread_ratio"])
def test_public_rank_keys_keep_missing_last_and_are_json_finite(mode: str, field: str) -> None:
    from domain.domain.insurance_underwriting import underwriting_rank_key
    from domain.domain.wheel import build_wheel_call_rank_key, build_wheel_put_rank_key

    base = {"period_net_return": 0.01, "symbol_concentration_after": 0.2, "spread_ratio": 0.1}
    rows = [
        {**base, field: value, "contract_symbol": name, "open_interest": interest}
        for name, value, interest in (
            ("missing_low_oi", None, 1), ("positive", 0.4, 0),
            ("missing_high_oi", None, 2), ("zero", 0.0, 0),
        )
    ]
    expected = ["zero", "positive", "missing_high_oi", "missing_low_oi"]
    wheel_key = build_wheel_call_rank_key if mode == "call" else build_wheel_put_rank_key
    for key in (
        lambda row: build_candidate_rank_key(row, mode=mode)["sort_tuple"],
        lambda row: underwriting_rank_key(row, mode=mode),
        lambda row: wheel_key(row)["sort_tuple"],
    ):
        assert [r["contract_symbol"] for r in sorted(rows, key=key)] == expected
    for row in rows:
        json.dumps(build_candidate_rank_key(row, mode=mode), allow_nan=False)
        json.dumps(wheel_key(row), allow_nan=False)


@pytest.mark.parametrize("mode,profile,field", [
    ("call", "current_tie_break", "symbol_concentration_after"),
    ("put", "current_tie_break", "symbol_concentration_after"),
    ("put", "concentration_first", "symbol_concentration_after"),
    ("put", "option_market_concentration", "option_market_concentration_after"),
])
def test_formal_rank_profiles_keep_missing_concentration_last(mode: str, profile: str, field: str) -> None:
    rows = [
        {"symbol": symbol, "period_net_return": 0.01, field: concentration, "spread_ratio": spread}
        for symbol, concentration, spread in (
            ("MISSING_WIDE", None, 0.3), ("POSITIVE", 0.2, 0.1),
            ("MISSING_NARROW", None, 0.1), ("ZERO", 0.0, 0.1),
        )
    ]
    ranked = rank_candidate_rows(rows, mode=mode, sell_put_ranking_profile=profile)
    assert [r["symbol"] for r in ranked] == ["ZERO", "POSITIVE", "MISSING_NARROW", "MISSING_WIDE"]


@pytest.mark.parametrize("currency,multiplier,rate", [("USD", 100, 7.2), ("HKD", 500, 0.92)])
def test_put_zero_price_payoff_after_fees(currency, multiplier, rate):
    row = _opening_row(currency=currency, multiplier=multiplier, chain_multiplier=multiplier,
                       snapshot_multiplier=multiplier)
    metrics = calculate_opening_candidate_metrics(row, mode="put", cny_per_currency_unit=rate)
    profit = metrics["gross_income"] - metrics["estimated_full_sell_fees"]
    loss = row["strike"] * multiplier - profit
    assert metrics["max_profit_per_share"] == round(profit / multiplier, 6)
    assert metrics["max_profit_per_contract"] == round(profit, 6)
    assert metrics["max_loss_per_share"] == round(loss / multiplier, 6)
    assert metrics["max_loss_per_contract"] == round(loss, 6)
    assert metrics["max_loss_per_contract_cny"] == round(loss * rate, 6)
