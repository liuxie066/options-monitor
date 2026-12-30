from datetime import datetime
from decimal import Decimal
import json

import pytest
from cash_evidence_helpers import cash_portfolio

from domain.domain.performance.cash_conversion import validate_observed_cash_conversion
from domain.domain.performance.models import EvidenceEnvelope
from src.application.cash_conversion import build_cash_conversion, cash_fx_observation_facts
from src.application.ledger.api import backfill_cash_conversions
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance.evidence_collection import collect_current_performance_evidence
from src.application.runtime_paths import runtime_root_scope
from src.application.wheel.capacity import revalidate_selected_wheel_put_candidate
from src.infrastructure import exchange_rates as fx
from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository
from test_cash_fx_daily import event


def at(text):
    return datetime.fromisoformat(text + "+08:00")


def ms(text):
    return int(at(text).timestamp() * 1000)


def quote():
    return {"pairs": {pair: {
        "rate": rate, "source": "tencent_quote",
        "quote_at_utc": at("2026-09-30T14:00:00").isoformat(),
        "observed_at_utc": at("2026-09-30T14:00:01").isoformat(),
    } for pair, rate in (("USDCNY", 7.2), ("HKDCNY", 0.92))}}


@pytest.mark.parametrize("instant,quality", [
    ("2026-09-30T15:00:00", "fresh"),
    ("2026-10-07T20:00:00", "holiday_carried"),
    ("2026-10-08T09:29:00", "holiday_carried"),
    ("2026-10-08T09:30:00", None),
    ("2026-10-09T10:00:00", None),
    ("2028-01-01T10:00:00", None),
    ("2026-09-30T13:59:00", None),
])
def test_current_and_historical_consumers_share_quote_eligibility(instant, quality):
    facts = cash_fx_observation_facts(quote(), observed_at_ms=ms("2028-01-02T10:00:00"))
    current = fx.rates_for_purpose(quote(), purpose="capacity", now=at(instant))
    conversion = build_cash_conversion(
        cash_fact_id="gross:1", amount="100", currency="HKD",
        fx_payload={"fx_rate_facts": facts}, effective_at_ms=ms(instant),
        observed_at_ms=ms("2028-01-02T10:00:00"),
    )
    assert bool(current) == bool(quality)
    assert conversion["status"] == ("observed" if quality else "pending")
    if quality:
        assert conversion["rate_quote_quality"] == quality
        assert conversion["amount_cny"] == "92"
        assert conversion["rate_timestamp"] == "2026-09-30T06:00:00+00:00"
        assert validate_observed_cash_conversion(
            conversion, cash_fact_id="gross:1", native_amount="100", native_currency="HKD", effective_at_ms=ms(instant),
        ) == (Decimal("92"), None)
        tampered = {**conversion, "rate_observed_at_ms": ms("2028-01-03T10:00:00")}
        assert validate_observed_cash_conversion(
            tampered, cash_fact_id="gross:1", native_amount="100", native_currency="HKD", effective_at_ms=ms(instant),
        )[1] == "fx_provenance_invalid"


@pytest.mark.parametrize(
    "quoted_text,instant,quality",
    [
        ("2026-12-31T15:00:00", "2027-01-01T10:00:00", "holiday_carried"),
        ("2026-12-31T15:00:00", "2027-01-04T09:29:00", "holiday_carried"),
        ("2026-12-31T15:00:00", "2027-01-04T09:30:00", None),
        ("2027-01-04T09:45:00", "2027-01-04T10:00:00", "fresh"),
        ("2027-12-31T15:00:00", "2028-01-01T10:00:00", None),
    ],
)
def test_cross_year_2026_to_2027_and_2028_unknown_calendar_consumers_share_eligibility(quoted_text, instant, quality):
    payload = {"pairs": {pair: {
        "rate": rate, "source": "tencent_quote",
        "quote_at_utc": at(quoted_text).isoformat(),
        "observed_at_utc": at(quoted_text).isoformat(),
    } for pair, rate in (("USDCNY", 7.2), ("HKDCNY", 0.92))}}
    captured = ms("2028-01-02T10:00:00")
    facts = cash_fx_observation_facts(payload, observed_at_ms=captured)
    current = fx.rates_for_purpose(payload, purpose="capacity", now=at(instant))
    conversion = build_cash_conversion(
        cash_fact_id="gross:cross-year", amount="100", currency="HKD",
        fx_payload={"fx_rate_facts": facts}, effective_at_ms=ms(instant),
        observed_at_ms=captured,
    )
    assert bool(current) == bool(quality)
    assert conversion["status"] == ("observed" if quality else "pending")
    if quality:
        assert conversion["rate_quote_quality"] == quality
        roundtripped = json.loads(json.dumps(conversion))
        assert validate_observed_cash_conversion(
            roundtripped,
            cash_fact_id="gross:cross-year",
            native_amount="100",
            native_currency="HKD",
            effective_at_ms=ms(instant),
        ) == (Decimal("92"), None)


def test_legacy_2026_calendar_evidence_remains_valid_for_2026_and_rejected_for_2027():
    from domain.domain.fx_quote_policy import HOLIDAY_SOURCE_2026, MARKET_HOURS_SOURCE
    from src.application.ledger.order_fee_migration import _conversion_for_amount

    legacy_2026_calendar = {
        "year": 2026,
        "market_hours_source": MARKET_HOURS_SOURCE,
        "holiday_source": HOLIDAY_SOURCE_2026,
    }
    instant_2026 = ms("2026-10-07T12:00:00")
    persisted_2026 = build_cash_conversion(
        cash_fact_id="option_fee_cash:legacy-2026", amount="-1", currency="USD",
        fx_payload={"fx_rate_facts": cash_fx_observation_facts(quote(), observed_at_ms=instant_2026)},
        effective_at_ms=instant_2026, observed_at_ms=instant_2026,
    )
    persisted_2026["fx_calendar"] = dict(legacy_2026_calendar)
    persisted_2026 = json.loads(json.dumps(persisted_2026))
    assert validate_observed_cash_conversion(
        persisted_2026,
        cash_fact_id="option_fee_cash:legacy-2026",
        native_amount="-1",
        native_currency="USD",
        effective_at_ms=instant_2026,
    ) == (Decimal("-7.2"), None)

    revised = _conversion_for_amount(
        fact_id="option_fee_cash:legacy-2026",
        amount=Decimal("-2"),
        currency="USD",
        effective_at_ms=instant_2026,
        previous=persisted_2026,
        previous_amount=Decimal("-1"),
        applied_at_ms=ms("2027-01-05T12:00:00"),
    )
    assert revised["fx_calendar"] == legacy_2026_calendar
    assert validate_observed_cash_conversion(
        revised,
        cash_fact_id="option_fee_cash:legacy-2026",
        native_amount="-2",
        native_currency="USD",
        effective_at_ms=instant_2026,
    ) == (Decimal("-14.4"), None)

    # A 2027 or cross-year conversion must not accept legacy 2026-only calendar evidence.
    for quoted_text, event_text in (
        ("2026-12-31T15:00:00", "2027-01-01T10:00:00"),
        ("2027-01-04T09:45:00", "2027-01-04T10:00:00"),
    ):
        payload = {"pairs": {pair: {
            "rate": rate, "source": "tencent_quote",
            "quote_at_utc": at(quoted_text).isoformat(),
            "observed_at_utc": at(quoted_text).isoformat(),
        } for pair, rate in (("USDCNY", 7.2), ("HKDCNY", 0.92))}}
        event_ms = ms(event_text)
        conversion = build_cash_conversion(
            cash_fact_id="gross:2027-legacy-reject", amount="100", currency="HKD",
            fx_payload={"fx_rate_facts": cash_fx_observation_facts(payload, observed_at_ms=event_ms)},
            effective_at_ms=event_ms, observed_at_ms=event_ms,
        )
        conversion["fx_calendar"] = dict(legacy_2026_calendar)
        assert validate_observed_cash_conversion(
            conversion,
            cash_fact_id="gross:2027-legacy-reject",
            native_amount="100",
            native_currency="HKD",
            effective_at_ms=event_ms,
        ) == (None, "fx_provenance_invalid")


def test_read_only_cached_projection_uses_calendar_instead_of_age_cutoff(tmp_path, monkeypatch):
    cache = tmp_path / "rate_cache.json"
    cache.write_text(json.dumps(quote()))
    monkeypatch.setattr(fx, "_utc_now", lambda: at("2026-10-07T12:00:00"))
    cached = fx.get_cached_exchange_rates(cache_path=cache)
    assert fx.project_exchange_rate_snapshot(cached, purpose="display")["rates"]["HKDCNY"] == 0.92
    monkeypatch.setattr(fx, "_utc_now", lambda: at("2026-10-08T09:30:00"))
    cached = fx.get_cached_exchange_rates(cache_path=cache)
    assert fx.project_exchange_rate_snapshot(cached, purpose="display")["rates"] == {}


def test_holiday_backfill_preview_apply_replay_and_later_quote_preserve_snapshot(tmp_path):
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    repo.upsert_trade_event(event("holiday", ms("2026-10-07T12:00:00")))
    evidence = PerformanceEvidenceSQLiteRepository(repo.db_path)
    now = ms("2026-10-08T12:00:00")
    facts = cash_fx_observation_facts(quote(), observed_at_ms=now)
    evidence.import_envelope(EvidenceEnvelope(fx_rates=facts), apply=True, migrated_at_ms=now)
    before = repo.list_trade_events()
    preview = backfill_cash_conversions(repo, evidence, apply=False, migrated_at_ms=now)
    assert preview.preview_conversion_count == 1
    assert repo.list_trade_events() == before
    applied = backfill_cash_conversions(repo, evidence, apply=True, migrated_at_ms=now)
    assert applied.migrated_conversion_count == 1
    stored = repo.list_trade_events()
    assert stored[0]["raw_payload"]["cash_conversions"]["option_trade_cash_gross"]["rate_quote_quality"] == "holiday_carried"
    later = quote()
    for row in later["pairs"].values():
        row.update(rate=8, quote_at_utc=at("2026-10-08T10:00:00").isoformat(), observed_at_utc=at("2026-10-08T10:00:01").isoformat())
    evidence.import_envelope(EvidenceEnvelope(fx_rates=cash_fx_observation_facts(later, observed_at_ms=now)), apply=True, migrated_at_ms=now)
    assert backfill_cash_conversions(repo, evidence, apply=True, migrated_at_ms=now).migrated_conversion_count == 0
    assert repo.list_trade_events() == stored


def test_manual_capture_and_scheduled_capture_produce_identical_booking_evidence(tmp_path):
    from test_performance_evidence_collection import _position
    now = ms("2026-10-07T12:00:00")
    result = collect_current_performance_evidence(
        period_status="partial_current", refresh_quotes=True, option_positions=[_position()], now_ms=now,
        option_snapshot_rows_fetcher=lambda _: [], fx_payload_fetcher=quote,
    )
    scheduled = cash_fx_observation_facts(quote(), observed_at_ms=now)
    assert result.fx_rates == tuple(fact for fact in scheduled if fact.base_currency == "USD")
    evidence = PerformanceEvidenceSQLiteRepository(tmp_path / "evidence.sqlite3")
    evidence.import_envelope(result.envelope, apply=True, migrated_at_ms=now)
    evidence.persist_cash_fx_observations(scheduled, migrated_at_ms=now)
    assert len(evidence.read_all().fx_rates) == 2
    assert evidence.import_envelope(result.envelope, apply=True, migrated_at_ms=now).inserted_count == 0


def test_missing_source_observation_time_cannot_be_invented():
    payload = quote()
    for row in payload["pairs"].values():
        row.pop("observed_at_utc")
    with pytest.raises(ValueError, match="verified"):
        cash_fx_observation_facts(payload, observed_at_ms=ms("2026-10-07T12:00:00"))


def test_holiday_fee_revision_preserves_quote_evidence():
    from src.application.ledger.order_fee_migration import _conversion_for_amount
    instant = ms("2026-10-07T12:00:00")
    prior = build_cash_conversion(
        cash_fact_id="option_fee_cash:fee", amount="-1", currency="USD",
        fx_payload={"fx_rate_facts": cash_fx_observation_facts(quote(), observed_at_ms=instant)},
        effective_at_ms=instant, observed_at_ms=instant,
    )
    revised = _conversion_for_amount(
        fact_id="option_fee_cash:fee", amount=Decimal("-2"), currency="USD", effective_at_ms=instant,
        previous=prior, previous_amount=Decimal("-1"), applied_at_ms=ms("2026-10-09T12:00:00"),
    )
    assert validate_observed_cash_conversion(
        revised, cash_fact_id="option_fee_cash:fee", native_amount="-2", native_currency="USD", effective_at_ms=instant,
    ) == (Decimal("-14.4"), None)
    for field in ("rate_timestamp", "rate_source_id", "rate_evidence_fact_id", "fx_calendar", "rate_quote_quality", "rate_observed_at_ms"):
        assert revised[field] == prior[field]


def test_conflicting_quote_capture_rolls_back_without_replacing_existing_fact(tmp_path):
    from dataclasses import replace
    now = ms("2026-10-07T12:00:00")
    evidence = PerformanceEvidenceSQLiteRepository(tmp_path / "evidence.sqlite3")
    facts = cash_fx_observation_facts(quote(), observed_at_ms=now)
    evidence.persist_cash_fx_observations(facts, migrated_at_ms=now)
    before = evidence.read_all().fx_rates
    with pytest.raises(ValueError, match="conflict"):
        evidence.persist_cash_fx_observations((replace(facts[0], rate=Decimal("8")),), migrated_at_ms=now)
    assert evidence.read_all().fx_rates == before


def test_wheel_rechecks_sealed_fx_at_reopening_and_keeps_native_capacity(monkeypatch):
    clock = [at("2026-10-08T09:29:00")]
    monkeypatch.setattr(fx, "_utc_now", lambda: clock[0])
    fact = cash_portfolio({
        "account": "lx", "status": "available", "cash_by_currency": {"CNY": 100000},
        "cash_authority": {"status": "available", "logical_account": "lx"}, "cash_authority_hash": "authority",
        "cash_secured_by_currency": {}, "wheel_intent_reservations": [],
        "fx_snapshot": fx.project_exchange_rate_snapshot(quote(), purpose="capacity"),
    })
    candidate = {"claim_id": "wheel:put:branch", "wheel_branch_id": "branch", "symbol": "0700.HK",
                 "currency": "HKD", "strike": 420, "multiplier": 100, "granted_contracts": 1}
    assert revalidate_selected_wheel_put_candidate(cash_capacity_fact=fact, final_candidate=candidate)["granted_contracts"] == 1
    clock[0] = at("2026-10-08T09:30:00")
    with pytest.raises(ValueError, match="no longer has cash capacity"):
        revalidate_selected_wheel_put_candidate(cash_capacity_fact=fact, final_candidate=candidate, exchange_rate_converter=lambda *_: 100000)
    fact["cash_by_currency"] = {"HKD": 100000}
    assert revalidate_selected_wheel_put_candidate(cash_capacity_fact=fact, final_candidate=candidate)["granted_contracts"] == 1


def test_tool_cash_query_uses_runtime_shared_cache_with_custom_output(tmp_path, monkeypatch):
    from src.application import cash_headroom_query as query
    from src.application.agent_tools.materialization_impl import query_cash_headroom_tool
    runtime = tmp_path / "runtime"
    cache = fx.shared_exchange_rate_cache_path(runtime)
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(quote()))
    before = cache.read_bytes()
    monkeypatch.setattr(fx, "_utc_now", lambda: at("2026-10-07T12:00:00"))
    monkeypatch.setattr(fx, "fetch_market_exchange_rates", lambda: None)
    captured = []
    def portfolio(**kwargs):
        captured.append(kwargs)
        return cash_portfolio({"cash_by_currency": {"HKD": 100}, "cash_balance_reliable": True})
    monkeypatch.setattr(query, "load_account_portfolio_context", portfolio)
    monkeypatch.setattr(query, "_load_option_position_records", lambda *a, **kw: ([], None))
    monkeypatch.setattr(query, "build_option_positions_context", lambda *a, **kw: {"decision_snapshot_status": "trusted", "cash_secured_total_by_ccy": {}, "cash_secured_total_cny": 0})
    monkeypatch.setattr(query, "resolve_data_config_path", lambda **kw: tmp_path / "data.json")
    with runtime_root_scope(runtime):
        result, _, _ = query_cash_headroom_tool(
            {"account": "lx", "output_dir": str(tmp_path / "custom")},
            load_runtime_config=lambda **kw: (runtime / "config.hk.json", {}),
            resolve_public_data_config_path=lambda *a: tmp_path / "data.json", normalize_broker=lambda _: "富途",
            resolve_output_root=lambda _: tmp_path / "custom", query_sell_put_cash=query.query_sell_put_cash,
            repo_base=lambda: tmp_path / "code", mask_path=str,
        )
    assert captured[0]["exchange_rate_cache_path"] == cache
    assert captured[0]["exchange_rate_observation"]["rates"]["HKDCNY"] == 0.92
    assert result["cash_available_total_cny"] == 92
    assert cache.read_bytes() == before
    assert not (tmp_path / "custom").exists()


def _market_validation_case(instant="2026-09-30T15:00:00", source="tencent_quote"):
    """Use the real evidence and conversion producers, with local fixed inputs."""
    payload = quote()
    for row in payload["pairs"].values():
        row["source"] = source
    captured = ms("2027-01-02T10:00:00")
    conversion = build_cash_conversion(
        cash_fact_id="cash:market-characterization",
        amount="100",
        currency="HKD",
        fx_payload={"fx_rate_facts": cash_fx_observation_facts(payload, observed_at_ms=captured)},
        effective_at_ms=ms(instant),
        observed_at_ms=captured,
    )
    assert conversion["status"] == "observed"
    assert conversion["method"] == "event_time_market_fx"
    return conversion, dict(
        cash_fact_id="cash:market-characterization",
        native_amount="100",
        native_currency="HKD",
        effective_at_ms=ms(instant),
    )


class TestMarketCashConversionCharacterization:
    @pytest.mark.parametrize("source", ["tencent_quote", "sina_quote"])
    @pytest.mark.parametrize(
        "instant,quality",
        [
            ("2026-09-30T15:00:00", "fresh"),
            ("2026-10-07T20:00:00", "holiday_carried"),
            ("2026-10-08T09:29:59.999", "holiday_carried"),
        ],
    )
    def test_complete_result_uses_calendar_and_exempts_ordinary_window(self, instant, quality, source):
        conversion, request = _market_validation_case(instant, source)
        before = json.dumps(conversion, sort_keys=True)
        assert conversion["rate_quote_quality"] == quality

        result = validate_observed_cash_conversion(conversion, **request)

        assert result == (Decimal("92.000000"), None)
        assert type(result[0]) is Decimal
        assert result[0].as_tuple() == Decimal("92.000000").as_tuple()
        assert json.dumps(conversion, sort_keys=True) == before

    @pytest.mark.parametrize(
        "field,value,reason",
        [
            pytest.param("rate_source", "rate_cache", "fx_provenance_invalid", id="cache-source"),
            pytest.param("rate_source", "realtime_snapshot", "fx_provenance_invalid", id="unprojected-source"),
            pytest.param("rate_source", "manual_correction", "fx_provenance_invalid", id="official-source"),
            pytest.param("rate_evidence_fact_id", None, "fx_provenance_invalid", id="no-evidence"),
            pytest.param("rate_evidence_fact_id", "  ", "fx_provenance_invalid", id="blank-evidence"),
            pytest.param("source_timestamp_verified", False, "fx_provenance_invalid", id="unverified-time"),
            pytest.param("source_timestamp_verified", 1, "fx_provenance_invalid", id="verification-requires-bool"),
            pytest.param("source_timestamp_verified", "true", "fx_provenance_invalid", id="string-verification"),
            pytest.param("fx_calendar", {}, "fx_provenance_invalid", id="wrong-calendar"),
            pytest.param("fx_calendar", None, "fx_provenance_invalid", id="no-calendar"),
            pytest.param(
                "rate_quote_quality", "holiday_carried", "fx_provenance_invalid", id="quality-disagrees-with-policy"
            ),
            pytest.param("rate_quote_quality", "unavailable", "fx_provenance_invalid", id="unavailable-quality"),
            pytest.param(
                "rate_observed_at_ms",
                ms("2026-09-30T13:59:59.999"),
                "fx_provenance_invalid",
                id="observed-before-quote",
            ),
            pytest.param(
                "rate_observed_at_ms",
                ms("2027-01-02T10:00:00.001"),
                "fx_provenance_invalid",
                id="observed-after-capture",
            ),
            pytest.param("rate_observed_at_ms", None, "fx_provenance_invalid", id="no-observed-time"),
            pytest.param("rate_observed_at_ms", "bad", "invalid_numeric_contract", id="observed-time-value-error"),
            pytest.param("rate_observed_at_ms", {}, "fx_provenance_invalid", id="empty-observed-time"),
            pytest.param("rate_observed_at_ms", [1], "invalid_numeric_contract", id="observed-time-type-error"),
            pytest.param("rate_observed_at_ms", float("inf"), "invalid_numeric_contract", id="observed-time-overflow"),
            pytest.param("rate_timestamp", "bad", "rate_timestamp_invalid", id="invalid-quote-time"),
            pytest.param("conversion_id", "cashfx_forged", "conversion_id_mismatch", id="final-id-check"),
        ],
    )
    def test_market_provenance_and_numeric_guards(self, field, value, reason):
        conversion, request = _market_validation_case()
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    @pytest.mark.parametrize(
        "field",
        [
            "rate_evidence_fact_id",
            "source_timestamp_verified",
            "fx_calendar",
            "rate_quote_quality",
            "rate_observed_at_ms",
        ],
    )
    def test_market_required_evidence_fields(self, field):
        conversion, request = _market_validation_case()
        conversion.pop(field)
        assert validate_observed_cash_conversion(conversion, **request) == (None, "fx_provenance_invalid")

    @pytest.mark.parametrize("position", ["quote", "capture"])
    def test_market_observation_interval_endpoints_are_inclusive(self, position):
        conversion, request = _market_validation_case()
        conversion["rate_observed_at_ms"] = (
            ms("2026-09-30T14:00:00") if position == "quote" else conversion["observed_at_ms"]
        )
        assert validate_observed_cash_conversion(conversion, **request) == (Decimal("92.000000"), None)

    @pytest.mark.parametrize("rate,reason", [("999.999999", None), ("1000", "fx_provenance_invalid")])
    def test_market_rate_ceiling_after_arithmetic_validation(self, rate, reason):
        # Construct the above-ceiling persisted row using the public builder;
        # the observation producer intentionally rejects such new evidence.
        conversion = build_cash_conversion(
            cash_fact_id="cash:market-characterization",
            amount="100",
            currency="HKD",
            fx_payload={"rates": {"HKDCNY": rate}, "timestamp": "2026-09-30T06:00:00+00:00"},
            effective_at_ms=ms("2026-09-30T15:00:00"),
            observed_at_ms=ms("2027-01-02T10:00:00"),
            method="event_time_market_fx",
            rate_source="tencent_quote",
            rate_source_id="market:ceiling",
            rate_evidence_fact_id="market:ceiling",
        )
        evidence, request = _market_validation_case()
        for field in ("source_timestamp_verified", "fx_calendar", "rate_quote_quality", "rate_observed_at_ms"):
            conversion[field] = evidence[field]
        assert validate_observed_cash_conversion(conversion, **request) == (
            (None, reason) if reason else (Decimal("99999.999900"), None)
        )

    @pytest.mark.parametrize(
        "instant",
        [
            "2026-10-08T09:30:00",
            "2026-10-09T10:00:00",
            "2028-01-01T10:00:00",
            "2026-09-30T13:59:59.999",
        ],
        ids=["reopening", "session-gap", "unknown-calendar", "future-quote"],
    )
    def test_market_policy_rejection_precedes_window_and_id(self, instant):
        conversion, request = _market_validation_case()
        conversion["effective_at_ms"] = request["effective_at_ms"] = ms(instant)
        conversion["conversion_id"] = "cashfx_forged"
        assert validate_observed_cash_conversion(conversion, **request) == (None, "fx_provenance_invalid")

    @pytest.mark.parametrize(
        "changes,reason",
        [
            ({"amount_cny": "93", "rate_timestamp": "bad"}, "fx_arithmetic_mismatch"),
            ({"rate_timestamp": "bad", "fx_calendar": {}}, "rate_timestamp_invalid"),
            ({"rate_source": "rate_cache", "rate_observed_at_ms": "bad"}, "fx_provenance_invalid"),
            ({"fx_calendar": {}, "rate_observed_at_ms": "bad"}, "fx_provenance_invalid"),
            ({"rate_observed_at_ms": "bad", "conversion_id": "forged"}, "invalid_numeric_contract"),
            ({"rate_observed_at_ms": None, "conversion_id": "forged"}, "fx_provenance_invalid"),
        ],
        ids=[
            "arithmetic-before-time",
            "time-before-policy",
            "source-short-circuits-numeric",
            "calendar-short-circuits-numeric",
            "late-numeric-before-id",
            "provenance-before-id",
        ],
    )
    def test_market_first_error_precedence(self, changes, reason):
        conversion, request = _market_validation_case()
        conversion.update(changes)
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    def test_holiday_quality_label_must_match_actual_policy(self):
        conversion, request = _market_validation_case("2026-10-07T20:00:00")
        conversion["rate_quote_quality"] = "fresh"
        assert validate_observed_cash_conversion(conversion, **request) == (None, "fx_provenance_invalid")
