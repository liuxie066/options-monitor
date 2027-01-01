from datetime import date, datetime, timezone
import json
import os

import pandas as pd
import pytest

from src.adapters.futu import (
    earnings_calendar as futu_earnings_calendar,
    symbol_chain_fetching as opend_symbol_chain_fetching,
)
from src.application import earnings_calendar, required_data_blobs
from src.adapters.futu.expiration_cache import option_expiration_cache_path
from src.application.required_data_coverage import _validated_option_chain_scope_evidence


@pytest.mark.parametrize("expirations", [[], ["2026-08-21", "2026-08-14", "2026-08-21"]])
def test_expiration_disk_hit_skips_gateway(tmp_path, monkeypatch, expirations):
    asof_date = "2026-08-06"
    path = option_expiration_cache_path(tmp_path, "US.NVDA", asof_date)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "asof_date": asof_date, "status": "ok", "expirations": expirations,
    }))

    def unexpected_gateway(**_kwargs):
        pytest.fail("a disk-cache hit must not create a gateway")

    monkeypatch.setattr(opend_symbol_chain_fetching, "build_ready_futu_quote_gateway", unexpected_gateway)
    kwargs = {"base_dir": tmp_path, "asof_date": asof_date}
    assert opend_symbol_chain_fetching.list_option_expirations("NVDA", **kwargs) == sorted(set(expirations))
    with pytest.raises(TimeoutError, match="cancelled"):
        opend_symbol_chain_fetching.list_option_expirations("NVDA", **kwargs, cancelled=lambda: True)


@pytest.mark.parametrize(("rows", "reason"), [
    ([(" contract ", "OptionType.PUT", " 2026-08-21 ")], None),
    ([("contract", "put", "2026-08-21"), (" contract ", "put", "2026-08-21")], "invalid_row_identity"),
    ([("other", "put", "2026-08-21")], "invalid_row_identity"),
    ([("contract", None, "2026-08-21")], "scope_identity_mismatch"),
    ([("contract", "put", None)], "scope_identity_mismatch"),
    ([("contract", "put", float("nan"))], "scope_identity_mismatch"),
    ([("contract", "call", "2026-08-21")], "scope_identity_mismatch"),
])
def test_indexed_chain_scope_preserves_row_identity(rows, reason):
    expiry = "2026-08-21"
    scope = {"option_type": "put", "expiration": expiry, "chain_status": "cache",
             "filtered_contract_codes": ["contract"], "filtered_contract_count": 1}
    evidence = {
        "status": "ok", "source_outcome": "success_rows",
        "snapshot_requested_code_set": ["contract"], "snapshot_returned_code_set": ["contract"],
        "snapshot_missing_code_set": [], "snapshot_unexpected_code_set": [],
        "snapshot_requested_codes": 1, "snapshot_returned_codes": 1,
        "snapshot_missing_codes": 0, "snapshot_unexpected_codes": 0, "snapshot_complete": True,
        "option_chain_scope_coverage": {"schema_version": "option_chain_scope_coverage.v1", "scopes": [scope]},
    }
    result = _validated_option_chain_scope_evidence(
        df=pd.DataFrame(rows, columns=["contract_symbol", "option_type", "expiration"]),
        fetch_plan={"merged_requests": [{"option_types": ["put"], "explicit_expirations": [expiry]}]},
        evidence=evidence,
    )
    assert result.reason_code == reason
    assert result.resolved == ({(0, "put", expiry): frozenset({"contract"})} if reason is None else None)


@pytest.mark.parametrize(("entries", "bytes_limit"), [(2, 1024), (128, 8)])
def test_blob_projection_lru_respects_both_limits(monkeypatch, entries, bytes_limit):
    monkeypatch.setattr(required_data_blobs, "_MAX_VERIFIED_PROJECTION_ENTRIES", entries)
    monkeypatch.setattr(required_data_blobs, "_MAX_VERIFIED_PROJECTION_BYTES", bytes_limit)
    with required_data_blobs.scan_blob_read_scope():
        cache = required_data_blobs._VERIFIED_PROJECTIONS.get()
        assert cache is not None
        pair = (b"aa", b"bb")
        cache.store("a", *pair)
        cache.store("b", *pair)
        assert cache.get("a") == pair
        cache.store("c", *pair)
        assert cache.get("b") is None
        assert cache.get("a") == cache.get("c") == pair
        cache.store("oversized", b"x" * (bytes_limit + 1), b"")
        assert cache.get("oversized") is None
    assert required_data_blobs._VERIFIED_PROJECTIONS.get() is None


def test_earnings_cache_reuses_validation_and_rejects_same_size_rewrite(tmp_path, monkeypatch):
    now = datetime(2026, 8, 6, 16, tzinfo=timezone.utc)
    expiry = "2026-08-12"

    class Gateway:
        def get_earnings_calendar(self, **_kwargs):
            return [{"security": "US.NVDA", "earnings_date": expiry}]

    snapshot = futu_earnings_calendar.fetch_market_earnings_calendar(
        gateway=Gateway(), market="US", scan_date=date(2026, 8, 6), scan_at_utc=now,
        expirations_by_underlier={"US.NVDA": [expiry]}, now_fn=lambda: now,
    )
    path = tmp_path / "earnings_calendar" / "US.json"
    path.parent.mkdir()
    original = json.dumps(snapshot)
    path.write_text(original)
    initial_stat = path.stat()
    validate = earnings_calendar.validate_earnings_calendar_snapshot
    validations = []

    def count(snapshot, **kwargs):
        validations.append(kwargs["expected_market"])
        validate(snapshot, **kwargs)

    monkeypatch.setattr(earnings_calendar, "validate_earnings_calendar_snapshot", count)
    kwargs = {"input_root": tmp_path, "market": "US", "symbol": "NVDA", "expiration": expiry}
    result = earnings_calendar.load_earnings_evidence_for_candidate(**kwargs)
    assert result["earnings_evidence_status"] == "ready"
    result["earnings_events"][0]["security"] = "mutated"
    assert earnings_calendar.load_earnings_evidence_for_candidate(**kwargs)["earnings_events"][0]["security"] == "US.NVDA"
    assert validations == ["US"]

    snapshot["snapshot_hash"] = "0" * 64
    path.write_text(json.dumps(snapshot))
    os.utime(path, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
    assert path.stat().st_size == initial_stat.st_size
    assert path.stat().st_mtime_ns == initial_stat.st_mtime_ns
    assert earnings_calendar.load_earnings_evidence_for_candidate(**kwargs)["earnings_reason_code"] == (
        "earnings_calendar_snapshot_identity_invalid"
    )
    assert validations == ["US", "US"]
