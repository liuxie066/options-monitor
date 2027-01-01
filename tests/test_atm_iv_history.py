from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import stat

import pytest

from domain.domain.engine.candidate_engine import (
    EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
    EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
    calculate_opening_candidate_metrics,
    evaluate_opening_candidate_policy,
)
from domain.domain.vol_estimators import evaluate_rv_jump_contamination
from src.application.atm_iv_history import (
    ATM_IV_HISTORY_SCHEMA,
    atm_iv_history_path,
    load_atm_iv_observations,
    record_atm_iv_from_payload,
    record_atm_iv_observation,
)
from src.application.candidate_models import CandidateContractInput
from src.application.daily_decision_brief_service import (
    _candidate_event_risk,
    _candidate_view,
    _enrich_candidate_families_vol_status_readonly,
)
from src.application.ledger.projector_implementation import (
    EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT,
    compute_projector_implementation_fingerprint,
    validate_projector_implementation_manifest,
)
from src.application.opend_symbol_outputs import REQUIRED_DATA_COLUMNS
from src.application.required_data_blobs import (
    REQUIRED_DATA_SCAN_BLOB_REF_SCHEMA,
    REQUIRED_DATA_SCAN_BLOB_SCHEMA,
)
from src.application.short_vol_metrics import (
    TermMatchedRVObservation,
    _compute_term_matched_observations,
    compute_realized_volatility_snapshot,
)


def _sample_live_payload(
    *,
    symbol: str = "US.NVDA",
    market: str = "US",
    trading_date: str = "2026-12-23",
    atm_iv: float = 0.45,
    status: str = "ok",
    source_outcome: str = "success_rows",
    closed_market_reference: dict | None = None,
    underlier_status: str = "ready",
) -> dict:
    meta: dict = {
        "status": status,
        "source_outcome": source_outcome,
        "trading_date": trading_date,
        "underlier_observation": {"status": underlier_status},
    }
    if closed_market_reference is not None:
        meta["closed_market_reference"] = closed_market_reference
    return {
        "symbol": symbol,
        "underlier_code": symbol,
        "spot": 100.0,
        "rows": [
            {
                "symbol": symbol,
                "market": market,
                "option_type": "put",
                "expiration": "2027-01-22",
                "dte": 30,
                "contract_symbol": f"{symbol}270122P100000",
                "strike": 100.0,
                "spot": 100.0,
                "bid": 4.2,
                "ask": 4.4,
                "implied_volatility": atm_iv,
                "delta": -0.50,
                "opening_contract_status": "ready",
            }
        ],
        "meta": meta,
    }


def test_atm_iv_history_canonical_key_unification_permissions_dedupe_and_retention(tmp_path: Path) -> None:
    # US.NVDA and NVDA map to the exact same path
    assert atm_iv_history_path(tmp_path, symbol="US.NVDA") == atm_iv_history_path(tmp_path, symbol="NVDA")
    # HK.00700, 00700.HK, and 0700.HK map to the exact same path
    p_hk1 = atm_iv_history_path(tmp_path, symbol="HK.00700")
    p_hk2 = atm_iv_history_path(tmp_path, symbol="00700.HK")
    p_hk3 = atm_iv_history_path(tmp_path, symbol="0700.HK")
    assert p_hk1 == p_hk2 == p_hk3
    assert p_hk1.parent.name == "HK"
    assert p_hk1.name == "0700_HK.json"

    # Write 35 trading days plus a same-day update -> deduped & capped at 30 sessions
    start = date(2026, 10, 1)
    for idx in range(35):
        day = (start + timedelta(days=idx)).isoformat()
        res = record_atm_iv_observation(
            base_dir=tmp_path,
            symbol="HK.00700",
            trading_date=day,
            observation={"atm_iv": 0.30 + idx * 0.002, "selection_method": "delta_nearest_0.50"},
        )
        assert res is not None
    # Overwrite latest day
    last_day = (start + timedelta(days=34)).isoformat()
    record_atm_iv_observation(
        base_dir=tmp_path,
        symbol="0700.HK",
        trading_date=last_day,
        observation={"atm_iv": 0.4123, "selection_method": "delta_atm_pair_mean"},
    )

    # Verify private permissions (0o600 file, 0o700 dirs)
    assert stat.S_IMODE(p_hk1.stat().st_mode) == 0o600
    assert stat.S_IMODE(p_hk1.parent.stat().st_mode) == 0o700

    loaded = load_atm_iv_observations(base_dir=tmp_path, symbol="0700.HK", market="HK")
    assert len(loaded) == 30
    assert loaded[-1]["trading_date"] == last_day
    assert loaded[-1]["atm_iv"] == pytest.approx(0.4123, abs=1e-6)
    assert loaded[0]["trading_date"] == (start + timedelta(days=5)).isoformat()

    # Historical as_of_date cutoff removes future observations
    cutoff = (start + timedelta(days=10)).isoformat()
    historical = load_atm_iv_observations(base_dir=tmp_path, symbol="00700.HK", as_of_date=cutoff)
    assert len(historical) == 6
    assert historical[-1]["trading_date"] == cutoff


def test_atm_iv_history_write_guards_readonly_symlink_and_permission_degradation(tmp_path: Path) -> None:
    # Closed-market reference / market_closed / allow_write=False / read_only=True -> ZERO disk writes
    for kwargs in (
        {"payload": _sample_live_payload(), "allow_write": False},
        {"payload": _sample_live_payload(), "allow_closed_market_reference": True},
        {"payload": _sample_live_payload(closed_market_reference={"reference_date": "2026-12-22"})},
        {"payload": _sample_live_payload(underlier_status="market_closed")},
        {"payload": _sample_live_payload(source_outcome="success_empty")},
        {"payload": _sample_live_payload(status="error")},
    ):
        assert record_atm_iv_from_payload(base_dir=tmp_path, **kwargs) is None
    assert not (tmp_path / "output_shared").exists()

    assert (
        record_atm_iv_observation(
            base_dir=tmp_path,
            symbol="NVDA",
            trading_date="2026-12-23",
            observation={"atm_iv": 0.45},
            read_only=True,
        )
        is None
    )
    assert not (tmp_path / "output_shared").exists()

    # Read-only load on missing dir creates nothing and degrades cleanly to []
    assert load_atm_iv_observations(base_dir=tmp_path, symbol="NVDA", market="US") == []
    assert not (tmp_path / "output_shared").exists()

    # Valid live payload persists atomically
    saved = record_atm_iv_from_payload(base_dir=tmp_path, payload=_sample_live_payload())
    assert saved is not None
    assert saved["atm_iv"] == pytest.approx(0.45, abs=1e-6)

    # Symlink rejection on target file (both write and read fail safe)
    target = atm_iv_history_path(tmp_path, symbol="AAPL")
    target.parent.mkdir(parents=True, exist_ok=True)
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    os.symlink(decoy, target)
    assert (
        record_atm_iv_observation(
            base_dir=tmp_path,
            symbol="AAPL",
            trading_date="2026-12-23",
            observation={"atm_iv": 0.30},
        )
        is None
    )
    assert load_atm_iv_observations(base_dir=tmp_path, symbol="AAPL") == []

    # Corrupt JSON degrades safely to []
    bad = atm_iv_history_path(tmp_path, symbol="MSFT")
    bad.write_text("{corrupt", encoding="utf-8")
    assert load_atm_iv_observations(base_dir=tmp_path, symbol="MSFT") == []

    # Unwritable directory degrades safely without raising
    ro_base = tmp_path / "readonly_root"
    state_dir = ro_base / "output_shared" / "state"
    state_dir.mkdir(parents=True)
    state_dir.chmod(0o500)
    try:
        assert (
            record_atm_iv_observation(
                base_dir=ro_base,
                symbol="NVDA",
                trading_date="2026-12-23",
                observation={"atm_iv": 0.45},
            )
            is None
        )
        assert load_atm_iv_observations(base_dir=ro_base, symbol="NVDA") == []
    finally:
        state_dir.chmod(0o700)


def test_brief_service_readonly_enrichment_from_scan_blob_no_lookahead_and_zero_writes(tmp_path: Path) -> None:
    run_id = "run-20261223"
    # 1. Write canonical scan blob (simulating post-shadow-retirement production state)
    blob_payload = {
        "schema_version": REQUIRED_DATA_SCAN_BLOB_SCHEMA,
        "provider_payload": {
            "meta": {
                "trading_date": "2026-12-23",
                "realized_volatility": {
                    "realized_volatility_60": 0.30,
                    "rv_direction_status": "expanding",
                    "rv_20_60_ratio": 1.32,
                    "rv_20_5d_delta": 0.08,
                    "rv_20_5d_rel_change": 0.22,
                    "rv_20_5d_slope": 0.016,
                    "term_matched": {
                        "2027-01-22": {
                            "term_matched_rv": 0.44,
                            "rv_jump_contaminated": True,
                            "rv_jump_max_var_share": 0.52,
                            "rv_jump_cleaned_rv": 0.28,
                            "rv_jump_inflation_ratio": 1.57,
                            "rv_jump_peak_date": "2026-12-10",
                            "rv_jump_peak_return": -0.14,
                        }
                    },
                },
            }
        },
    }
    canonical_bytes = json.dumps(blob_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical_bytes).hexdigest()
    blob_path = tmp_path / "output_shared" / "blobs" / "sha256" / digest[:2] / f"{digest}.json.gz"
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    compressed = gzip.compress(canonical_bytes)
    blob_path.write_bytes(compressed)

    manifest_path = tmp_path / "output_runs" / run_id / "state" / "required_data_snapshot_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "required_data_snapshot_manifest.v1",
        "run_id": run_id,
        "status": "complete",
        "required_data_root_relpath": "../../../output_shared/required_data",
        "symbols": {
            "00700.HK": {
                "status": "ready",
                "raw_json_relpath": "raw/00700.HK_required_data.json",
                "scan_blob_ref": {
                    "schema_version": REQUIRED_DATA_SCAN_BLOB_REF_SCHEMA,
                    "blob_schema_version": REQUIRED_DATA_SCAN_BLOB_SCHEMA,
                    "logical_roles": ["raw_json", "required_data_csv"],
                    "codec": "gzip",
                    "codec_version": 1,
                    "blob_sha256": digest,
                    "compressed_size_bytes": len(compressed),
                    "uncompressed_size_bytes": len(canonical_bytes),
                    "blob_relpath": f"output_shared/blobs/sha256/{digest[:2]}/{digest}.json.gz",
                    "published_at_utc": "2026-12-23T15:00:00Z",
                },
            }
        },
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # 2. Seed local ATM IV history including a FUTURE observation (2026-12-24) to verify zero lookahead
    for day, iv in (
        ("2026-12-19", 0.36),
        ("2026-12-20", 0.42),
        ("2026-12-21", 0.50),
        ("2026-12-22", 0.46),
        ("2026-12-23", 0.42),
        ("2026-12-24", 0.85),  # Future day: must be ignored when market_date=2026-12-23
    ):
        record_atm_iv_observation(
            base_dir=tmp_path,
            symbol="HK.00700",
            trading_date=day,
            observation={"atm_iv": iv},
        )

    # Snapshot atm_iv_history mtime before enrichment to prove ZERO writes during read/replay
    iv_file = atm_iv_history_path(tmp_path, symbol="0700.HK")
    before_stat = iv_file.stat()

    put_rows = [{"symbol": "0700.HK", "expiration": "2027-01-22", "strike": 380.0, "dte": 30}]
    e_puts, e_calls, e_wheel = _enrich_candidate_families_vol_status_readonly(
        base_path=tmp_path,
        run_id=run_id,
        market="HK",
        market_date="2026-12-23",
        put_rows=put_rows,
        call_rows=[],
        wheel_rows=[],
    )
    assert e_calls == [] and e_wheel == []
    # Original input dict not mutated in place
    assert "vol_direction_status" not in put_rows[0]
    row = e_puts[0]
    assert row["iv_direction_status"] == "falling_from_high"
    assert row["vol_direction_status"] == "falling_from_high"
    assert row["atm_iv_latest"] == pytest.approx(0.42, abs=1e-6)
    assert row["rv_jump_contaminated"] is True
    assert row["rv_jump_cleaned_rv"] == pytest.approx(0.28, abs=1e-6)

    # Candidate view carries all read-only fields into metrics
    view = _candidate_view(row, family="sell_put", rank=1)
    assert view["metrics"]["vol_direction_status"] == "falling_from_high"
    assert view["metrics"]["rv_jump_contaminated"] is True
    assert view["metrics"]["rv_jump_cleaned_rv"] == pytest.approx(0.28, abs=1e-6)

    # Zero writes to atm_iv_history
    after_stat = iv_file.stat()
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert after_stat.st_size == before_stat.st_size

    # When manifest exists but symbol is NOT in manifest, must NOT fall back to mutable shared raw
    shared_raw = tmp_path / "output_shared" / "required_data" / "raw" / "NVDA_required_data.json"
    shared_raw.parent.mkdir(parents=True, exist_ok=True)
    shared_raw.write_text(
        json.dumps(
            {
                "meta": {
                    "trading_date": "2026-12-23",
                    "realized_volatility": {"rv_direction_status": "expanding", "rv_20_60_ratio": 1.5},
                }
            }
        ),
        encoding="utf-8",
    )
    other_puts, _, _ = _enrich_candidate_families_vol_status_readonly(
        base_path=tmp_path,
        run_id=run_id,
        market="US",
        market_date="2026-12-23",
        put_rows=[{"symbol": "NVDA", "expiration": "2027-01-22"}],
        call_rows=[],
        wheel_rows=[],
    )
    assert "rv_direction_status" not in other_puts[0]


def test_candidate_event_risk_fail_closed_and_nonblocking_dates_passthrough() -> None:
    # Non-ready evidence with stale CSV nonblocking string -> strictly fail-closed, no nonblocking leak
    unknown = _candidate_event_risk(
        {
            "symbol": "NVDA",
            "expiration": "2027-01-22",
            "earnings_evidence_status": "unavailable",
            "earnings_nonblocking_event_dates": "2026-12-30",
            "earnings_nonblocking_events": '[{"earnings_date": "2026-12-30"}]',
        },
        family="sell_put",
        market_date="2026-12-23",
    )
    assert unknown["user_state"] == "unknown"
    assert "nonblocking_events" not in unknown
    assert "earnings_nonblocking_event_dates" not in unknown

    # Ready distant nonblocking earnings -> passes exact dates cleanly
    ready = _candidate_event_risk(
        {
            "symbol": "NVDA",
            "expiration": "2027-01-22",
            "earnings_evidence_status": "ready",
            "earnings_policy_version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
            "earnings_window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
            "earnings_hard_coverage_status": "complete",
            "earnings_soft_coverage_status": "complete",
            "earnings_has_event": True,
            "earnings_blocking_has_event": False,
            "earnings_events": [{"earnings_date": "2027-01-05"}],
            "earnings_nonblocking_events": '[{"earnings_date": "2027-01-05"}]',
            "earnings_nonblocking_event_dates": "2027-01-05",
        },
        family="sell_put",
        market_date="2026-12-23",
    )
    assert ready["user_state"] == "confirmed_event"
    assert ready["in_attention_window"] is False
    assert ready["earnings_nonblocking_event_dates"] == "2027-01-05"
    assert len(ready["nonblocking_events"]) == 1

    # Ready confirmed_none with JSON "[]" -> no nonblocking fields added
    none_ev = _candidate_event_risk(
        {
            "symbol": "NVDA",
            "expiration": "2027-01-22",
            "earnings_evidence_status": "ready",
            "earnings_policy_version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
            "earnings_window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
            "earnings_hard_coverage_status": "complete",
            "earnings_soft_coverage_status": "complete",
            "earnings_has_event": False,
            "earnings_blocking_has_event": False,
            "earnings_events": "[]",
            "earnings_nonblocking_events": "[]",
            "earnings_nonblocking_event_dates": "",
        },
        family="sell_put",
        market_date="2026-12-23",
    )
    assert none_ev["user_state"] == "confirmed_none"
    assert "nonblocking_events" not in none_ev
    assert "earnings_nonblocking_event_dates" not in none_ev


def test_hard_gates_term_matched_rv_hash_and_projector_fingerprint_unchanged() -> None:
    # 1. term_matched_rv raw value and input_hash stay identical even when jump_contaminated is True
    start = date(2026, 9, 1)
    calendar_dates = [start + timedelta(days=i) for i in range(140) if (start + timedelta(days=i)).weekday() < 5]
    trading_day = calendar_dates[70]
    exp_day = calendar_dates[90]
    returns = [0.008 if i % 2 == 0 else -0.008 for i in range(69)]
    returns[60] = -0.16  # Large historical jump inside the 20-session lookback
    history_rows = [{"date": calendar_dates[0].isoformat(), "close": 100.0}]
    px = 100.0
    for idx, r in enumerate(returns, start=1):
        px = px * math.exp(r)
        history_rows.append({"date": calendar_dates[idx].isoformat(), "close": round(px, 6)})

    diag = compute_realized_volatility_snapshot(history_rows)
    obs_map = _compute_term_matched_observations(
        expiration_dates={exp_day.isoformat(): exp_day},
        trading_day=trading_day,
        calendar_dates=calendar_dates,
        calendar_coverage_end=calendar_dates[-1],
        history_rows=history_rows,
        diagnostic=diag,
    )
    obs = obs_map[exp_day.isoformat()]
    assert isinstance(obs, TermMatchedRVObservation)
    assert obs.status == "ok"
    assert obs.rv_jump_contaminated is True
    assert obs.rv_jump_cleaned_rv is not None and obs.term_matched_rv is not None
    # term_matched_rv is NOT replaced by jump_cleaned_rv
    assert obs.term_matched_rv > obs.rv_jump_cleaned_rv * 1.5

    # 2. Candidate engine hard-gate outcome is 100% invariant to read-only vol status fields
    base_contract = {
        "symbol": "NVDA",
        "market": "US",
        "option_type": "put",
        "expiration": exp_day.isoformat(),
        "contract_symbol": "US.NVDA261218P100000",
        "currency": "USD",
        "dte": 28,
        "strike": 100.0,
        "spot": 115.0,
        "spot_update_time": "2026-12-23 10:00:00",
        "spot_observed_at_utc": "2026-12-23T15:00:00+00:00",
        "spot_age_seconds": 5.0,
        "market_state": "MORNING",
        "underlier_observation_status": "ready",
        "underlier_observation_reason_code": "",
        "bid": 2.40,
        "ask": 2.60,
        "last_price": 2.50,
        "mid": 2.50,
        "last_price_update_time": "2026-12-23 10:00:00",
        "last_price_observed_at_utc": "2026-12-23T15:00:00+00:00",
        "last_price_age_seconds": 5.0,
        "last_price_activity_status": "active",
        "snapshot_requested_at_utc": "2026-12-23T15:00:00+00:00",
        "snapshot_received_at_utc": "2026-12-23T15:00:00+00:00",
        "snapshot_age_seconds": 5.0,
        "price_tick": 0.01,
        "open_interest": 500.0,
        "volume": 120.0,
        "implied_volatility": 0.55,
        "term_matched_rv": 0.40,
        "term_matched_rv_status": "ok",
        "term_matched_rv_reason": "",
        "term_matched_rv_input_hash": obs.input_hash,
        "delta": -0.25,
        "delta_source": "opend",
        "delta_unit": "decimal",
        "delta_reason_code": None,
        "option_standard_type": "STANDARD",
        "stock_owner": "US.NVDA",
        "stock_type": "STOCK",
        "option_sec_status": "NORMAL",
        "option_suspension": False,
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "multiplier": 100,
        "opening_contract_status": "ready",
        "opening_contract_reason_codes": [],
    }
    annotated_contract = {
        **base_contract,
        "vol_direction_status": "expanding",
        "rv_jump_contaminated": True,
        "rv_jump_cleaned_rv": 0.18,
    }
    # CandidateContractInput.to_gate_payload() strips read-only vol fields so normalized_input & hashes stay identical
    gate_base = CandidateContractInput.from_row(base_contract, mode="put").to_gate_payload()
    gate_annotated = CandidateContractInput.from_row(annotated_contract, mode="put").to_gate_payload()
    assert gate_base == gate_annotated

    decision_now = datetime(2026, 12, 23, 15, 0, 10, tzinfo=timezone.utc)
    metrics_base = calculate_opening_candidate_metrics(
        gate_base, mode="put", cny_per_currency_unit=7.2, now_utc=decision_now
    )
    metrics_annotated = calculate_opening_candidate_metrics(
        gate_annotated, mode="put", cny_per_currency_unit=7.2, now_utc=decision_now
    )
    assert metrics_base == metrics_annotated
    pol_base = evaluate_opening_candidate_policy(
        {**gate_base, **metrics_base},
        mode="put",
        min_dte=14,
        max_dte=60,
        min_annualized_return=0.10,
        min_iv_rv_ratio=1.20,
        max_spread_ratio=0.25,
        max_abs_delta=None,
        require_earnings_evidence=False,
        check_capacity=False,
    )
    pol_annotated = evaluate_opening_candidate_policy(
        {**gate_annotated, **metrics_annotated},
        mode="put",
        min_dte=14,
        max_dte=60,
        min_annualized_return=0.10,
        min_iv_rv_ratio=1.20,
        max_spread_ratio=0.25,
        max_abs_delta=None,
        require_earnings_evidence=False,
        check_capacity=False,
    )
    assert pol_base == pol_annotated
    assert pol_base["accepted"] is True

    # Even if read-only fields are passed directly into policy dict, accepted & rejects stay identical
    pol_direct = evaluate_opening_candidate_policy(
        {**annotated_contract, **metrics_base},
        mode="put",
        min_dte=14,
        max_dte=60,
        min_annualized_return=0.10,
        min_iv_rv_ratio=1.20,
        max_spread_ratio=0.25,
        max_abs_delta=None,
        require_earnings_evidence=False,
        check_capacity=False,
    )
    assert pol_direct["accepted"] == pol_base["accepted"]
    assert pol_direct["rejects"] == pol_base["rejects"]

    # 3. REQUIRED_DATA_COLUMNS unchanged (none of the new read-only diagnostic keys added)
    assert "vol_direction_status" not in REQUIRED_DATA_COLUMNS
    assert "rv_jump_contaminated" not in REQUIRED_DATA_COLUMNS

    # 4. projector_implementation semantic fingerprint zero drift
    repo_root = Path(__file__).resolve().parents[1]
    validate_projector_implementation_manifest(repo_root)
    assert compute_projector_implementation_fingerprint(repo_root) == EXPECTED_PROJECTOR_IMPLEMENTATION_FINGERPRINT
    assert ATM_IV_HISTORY_SCHEMA == "atm_iv_history.v1"


def test_legacy_shared_raw_fallback_enforces_exact_market_date_no_lookahead(tmp_path: Path) -> None:
    # No manifest exists -> fallback to output_shared/required_data/raw only if trading_date == market_date
    raw_dir = tmp_path / "output_shared" / "required_data" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "NVDA_required_data.json").write_text(
        json.dumps(
            {
                "meta": {
                    "trading_date": "2026-12-24",
                    "realized_volatility": {
                        "rv_direction_status": "expanding",
                        "rv_20_60_ratio": 1.4,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    # Replaying 2026-12-23 must NOT absorb 2026-12-24 shared raw RV
    replay_puts, _, _ = _enrich_candidate_families_vol_status_readonly(
        base_path=tmp_path,
        run_id="run-past",
        market="US",
        market_date="2026-12-23",
        put_rows=[{"symbol": "NVDA", "expiration": "2027-01-22"}],
        call_rows=[],
        wheel_rows=[],
    )
    assert "rv_direction_status" not in replay_puts[0]

    # Exact matching date 2026-12-24 DOES enrich (and surfaces cold-start insufficient_history for IV)
    same_day_puts, _, _ = _enrich_candidate_families_vol_status_readonly(
        base_path=tmp_path,
        run_id="run-today",
        market="US",
        market_date="2026-12-24",
        put_rows=[{"symbol": "NVDA", "expiration": "2027-01-22"}],
        call_rows=[],
        wheel_rows=[],
    )
    assert same_day_puts[0]["rv_direction_status"] == "expanding"
    assert same_day_puts[0]["iv_direction_status"] == "insufficient_history"
    assert same_day_puts[0]["vol_direction_status"] == "expanding"
    assert same_day_puts[0]["vol_direction_basis"] == "rv_only_iv_cold_start"


def test_evaluate_rv_jump_contamination_matches_short_vol_metrics_boundary() -> None:
    out = evaluate_rv_jump_contamination([0.01, -0.01, 0.01])
    assert out["rv_jump_contaminated"] is False
    assert out["rv_jump_max_var_share"] is None


def test_prefetch_inprocess_respects_allow_atm_iv_history_write_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.multi_tick import required_data_prefetch as prefetch_mod
    from src.application.required_data_fetching import RequiredDataFetchRequest

    live_payload = _sample_live_payload(symbol="US.NVDA", trading_date="2026-12-23", atm_iv=0.46)

    from types import SimpleNamespace
    class _FakeQuotePort:
        provider_name = "opend"

        def open_session(self, *_a, **_kw):
            return SimpleNamespace(raw_session=object(), close=lambda: None)

    monkeypatch.setattr(prefetch_mod, "resolve_market_quote_port", lambda *_a, **_kw: _FakeQuotePort())
    monkeypatch.setattr(prefetch_mod, "_prefetch_fetch_kwargs_from_plan", lambda _plan: {})
    monkeypatch.setattr(prefetch_mod, "_fetch_symbol_for_required_data_request", lambda **_kw: live_payload)
    monkeypatch.setattr(prefetch_mod, "validate_required_data_payload_candidate", lambda **_kw: None)
    monkeypatch.setattr(prefetch_mod, "finalize_required_data_quote_candidate", lambda **_kw: {})
    monkeypatch.setattr(prefetch_mod, "adapt_opend_tool_payload", lambda payload, **_kw: {"ok": True})
    monkeypatch.setattr(prefetch_mod.state_repo, "append_source_snapshot_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        prefetch_mod,
        "build_fetch_request_from_spec",
        lambda **_kw: RequiredDataFetchRequest(symbol="NVDA", limit_expirations=1),
    )

    class _FakeSpec:
        include_realized_volatility = False

        def to_debug_dict(self) -> dict:
            return {}

    class _FakePlan:
        merged_specs = [_FakeSpec()]
        spot_reference = 100.0
        underlier_observation = None
        spot_observation_complete = True
        require_realized_volatility = False
        projection_outcome = "success_rows"

    shared_required = tmp_path / "output_shared" / "required_data"
    shared_required.mkdir(parents=True, exist_ok=True)
    opend_fetch_cfg = {
        "option_chain": {"max_wait_sec": 30, "window_sec": 30, "max_calls": 10},
        "market_snapshot": {"max_wait_sec": 30, "window_sec": 30, "max_calls": 60},
        "option_expiration": {"max_wait_sec": 30, "window_sec": 30, "max_calls": 60},
        "history_kline": {"max_wait_sec": 30, "window_sec": 30, "max_calls": 60},
    }
    common_kwargs = {
        "symbol_cfg": {"symbol": "NVDA", "fetch_options": {}},
        "base": tmp_path,
        "shared_required": shared_required,
        "opend_fetch_cfg": opend_fetch_cfg,
        "batch_cfg": object(),
        "fetch_plan": _FakePlan(),
        "expected_fetch_contract": {"schema_version": "test"},
        "producer_run_id": "run-1",
    }

    # Dry-run / experience / smoke -> allow_atm_iv_history_write=False -> ZERO writes
    dry_res = prefetch_mod._fetch_one_inprocess(**common_kwargs, allow_atm_iv_history_write=False)
    assert dry_res["ok"] is True
    assert load_atm_iv_observations(base_dir=tmp_path, symbol="NVDA") == []
    assert not (tmp_path / "output_shared" / "state" / "atm_iv_history").exists()

    # Normal live scan -> allow_atm_iv_history_write=True -> persists 1 observation
    live_res = prefetch_mod._fetch_one_inprocess(**common_kwargs, allow_atm_iv_history_write=True)
    assert live_res["ok"] is True
    obs = load_atm_iv_observations(base_dir=tmp_path, symbol="NVDA")
    assert len(obs) == 1
    assert obs[0]["trading_date"] == "2026-12-23"
    assert obs[0]["atm_iv"] == pytest.approx(0.46, abs=1e-6)
