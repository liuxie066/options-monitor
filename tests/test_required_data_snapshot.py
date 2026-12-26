from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal

import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
import src.application.required_data_blobs as scan_blobs
import src.application.required_data_snapshot as required_data_snapshot_module
from src.application.opend_symbol_outputs import (
    _csv_roundtrip_frame,
    _validate_consumer_csv_projection,
    publish_required_data_quote_snapshot,
    save_outputs,
)
from src.application.required_data_snapshot import (
    FrozenRequiredDataUnavailable,
    RequiredDataSnapshotError,
    _validate_complete_required_data_bundle,
    _validate_physical_binding,
    load_required_data_snapshot_manifest_snapshot,
    resolve_frozen_required_data,
    resolve_frozen_required_data_csv_bytes_batch,
    retire_required_data_snapshot_shadows,
    seal_required_data_snapshot,
)
from src.application.required_data_blobs import (
    RequiredDataBlobError,
    fsync_required_data_bound_file,
    load_required_data_scan_blob,
    publish_required_data_scan_blob,
    required_data_shadow_file_matches,
    retire_required_data_shadow_file,
)
from src.application.required_data_plan_identity import (
    build_required_data_expected_fetch_contract,
    required_data_plan_id,
)
from src.application.source_receipts import (
    SourceReceiptError,
    sha256_bytes,
    source_snapshot_id,
    validate_source_receipt,
)


_OBSERVED_AT = ""


@pytest.fixture(autouse=True)
def _fresh_quote_time() -> None:
    # Keep plan identity stable within a test, independent of collection duration.
    global _OBSERVED_AT
    _OBSERVED_AT = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def test_consumer_csv_projection_equal_frame_skips_cell_fallback(
    monkeypatch,
) -> None:
    rows = [{"symbol": "NVDA"}]
    frame = _csv_roundtrip_frame(rows)
    monkeypatch.setattr(
        "src.application.opend_symbol_outputs._canonical_csv_value",
        lambda _value: pytest.fail("equal frame entered cell fallback"),
    )

    _validate_consumer_csv_projection(
        rows=rows,
        frame=frame,
        csv=None,
        symbol="NVDA",
        raw_meta={},
    )


def test_consumer_csv_projection_preserves_mixed_dtype_row_canonicalization() -> None:
    rows = [{"symbol": "NVDA", "in_the_money": True}]
    frame = _csv_roundtrip_frame(rows)
    frame["in_the_money"] = frame["in_the_money"].astype("string")

    _validate_consumer_csv_projection(
        rows=rows,
        frame=frame,
        csv=None,
        symbol="NVDA",
        raw_meta={},
    )


def test_consumer_csv_projection_shortcuts_multiplier_only_enrichment(
    monkeypatch,
) -> None:
    rows = [{"symbol": "NVDA", "multiplier": None}]
    frame = _csv_roundtrip_frame(rows)
    frame.loc[0, "multiplier"] = 100.0
    seen: list[object] = []

    def canonical(value: object) -> tuple[str, object]:
        seen.append(value)
        return ("null", None) if value is None or value != value else ("number", float(value))

    monkeypatch.setattr(
        "src.application.opend_symbol_outputs._canonical_csv_value",
        canonical,
    )

    _validate_consumer_csv_projection(
        rows=rows,
        frame=frame,
        csv=None,
        symbol="NVDA",
        raw_meta={},
    )

    assert len(seen) == 2


def test_consumer_csv_projection_keeps_multiplier_evidence_columns_exact() -> None:
    rows = [
        {
            "symbol": "NVDA",
            "multiplier": None,
            "chain_multiplier": 100,
            "snapshot_multiplier": 100,
        }
    ]
    frame = _csv_roundtrip_frame(rows)
    frame.loc[0, "multiplier"] = 100.0
    frame.loc[0, "chain_multiplier"] = 200.0

    with pytest.raises(SourceReceiptError, match="canonical projections differ"):
        _validate_consumer_csv_projection(
            rows=rows,
            frame=frame,
            csv=None,
            symbol="NVDA",
            raw_meta={},
        )


def _workspace(tmp_path: Path, run_id: str = "run-1") -> tuple[Path, Path]:
    run_dir = tmp_path / "output_runs" / run_id
    root = run_dir / "required_data"
    (root / "raw").mkdir(parents=True)
    (root / "parsed").mkdir(parents=True)
    state = run_dir / "state"
    state.mkdir()
    return root, state / "required_data_snapshot_manifest.json"


def _underlier_code(symbol: str) -> str:
    symbol_norm = str(symbol).strip().upper()
    if symbol_norm.endswith(".HK"):
        return f"HK.{int(symbol_norm[:-3]):05d}"
    return f"US.{symbol_norm}"


def _fetch_plan(
    symbol: str,
    *,
    outcome: str = "success_rows",
    observed_at: str | None = None,
) -> dict:
    if observed_at is None:
        observed_at = _OBSERVED_AT
    success_rows = outcome == "success_rows"
    expirations = ["2026-08-28"] if success_rows else []
    side_plan = {
        "option_type": "put",
        "min_dte": 20,
        "max_dte": 40,
        "explicit_expirations": expirations,
        "strike_window": {
            "min_strike": 100,
            "max_strike": 100,
            "source": "position_exact",
            "buffer_applied": False,
            "buffer_pct": 0.0,
            "base_min_strike": 100,
            "base_max_strike": 100,
        },
        "planning_reason": "fixture exact position contract",
        "source_fields": ["position.strike"],
        "spot_reference": None,
        "min_strike": 100,
        "max_strike": 100,
        "expiration_count": len(expirations),
        "required_exact_strikes_by_expiration": (
            {expiration: [100.0] for expiration in expirations}
        ),
    }
    request = {
        "symbol": symbol,
        "limit_expirations": 0,
        "host": "127.0.0.1",
        "port": 11111,
        "option_types": ["put"],
        "explicit_expirations": expirations,
        "min_dte": 20,
        "max_dte": 40,
        "side_strike_windows": {
            "put": {
                "min_strike": 100,
                "max_strike": 100,
            }
        },
        "include_realized_volatility": True,
        "side_plans": [side_plan],
        "planning_reason": "fixture exact position request",
        "trading_date": "2026-08-04",
    }
    return {
        "symbol": symbol,
        "spot_reference": None,
        "side_plans": [side_plan],
        "merged_requests": ([request] if success_rows else []),
        "expiration_discovery_complete": True,
        "expiration_discovery_error": None,
        "expiration_discovery": {
            "outcome": outcome,
            "reason_code": (None if success_rows else "no_expirations"),
            "expirations": expirations,
            "observed_at_utc": observed_at,
            "completed_at_utc": observed_at,
            "request_identity": {
                "symbol": symbol,
                "underlier": _underlier_code(symbol),
                "source": "opend",
                "host": "127.0.0.1",
                "port": 11111,
                "trading_date": "2026-08-04",
            },
            "error": None,
        },
        "projection_outcome": outcome,
        "projected_expirations": expirations,
        "require_realized_volatility": True,
    }


def _expected_contract(
    symbol: str,
    *,
    outcome: str = "success_rows",
    fetch_plan: dict | None = None,
) -> dict:
    return build_required_data_expected_fetch_contract(
        symbol=symbol,
        fetch_plan=fetch_plan or _fetch_plan(symbol, outcome=outcome),
        source="opend",
        host="127.0.0.1",
        port=11111,
    )


@pytest.mark.parametrize(
    ("observed_port", "expected_port"),
    [
        (True, 11111),
        (11111.0, 11111),
        (11111, True),
        (11111, 11111.0),
    ],
)
def test_snapshot_physical_binding_rejects_non_integer_ports(
    observed_port: object,
    expected_port: object,
) -> None:
    with pytest.raises(
        SourceReceiptError,
        match="required-data manifest physical binding is invalid",
    ):
        _validate_physical_binding(
            observed={
                "source": "opend",
                "host": "127.0.0.1",
                "port": observed_port,
            },
            expected={
                "source": "opend",
                "host": "127.0.0.1",
                "port": expected_port,
            },
            subject="manifest",
        )


def _publish_quote(
    root: Path,
    *,
    run_id: str,
    symbol: str = "3690.HK",
    canonical_blob: bool = False,
) -> None:
    observed_at = _OBSERVED_AT
    fetch_plan = _fetch_plan(symbol, observed_at=observed_at)
    contract = _expected_contract(symbol, fetch_plan=fetch_plan)
    term_hash = hashlib.sha256(
        f"fixture:{symbol}:2026-08-28".encode()
    ).hexdigest()
    term = {
        "schema_version": "term_matched_rv.v1",
        "expiration": "2026-08-28",
        "status": "ok",
        "reason": None,
        "term_matched_rv": 0.2,
        "remaining_sessions": 24,
        "lookback_sessions": 24,
        "input_start": "2026-07-01",
        "input_end": "2026-08-03",
        "input_close_session_count": 25,
        "input_return_count": 24,
        "input_hash": term_hash,
        "missing_sessions": [],
        "legacy_weighted_rv": 0.2,
        "shadow_difference": 0.0,
    }
    payload = {
        "symbol": symbol,
        "underlier_code": _underlier_code(symbol),
        "expiration_count": 1,
        "expirations": ["2026-08-28"],
        "meta": {
            "status": "ok",
            "source_outcome": "success_rows",
            "source": "opend",
            "host": "127.0.0.1",
            "port": 11111,
            "trading_date": "2026-08-04",
            "snapshot_complete": True,
            "snapshot_requested_code_set": [f"{symbol}-P"],
            "snapshot_returned_code_set": [f"{symbol}-P"],
            "snapshot_missing_code_set": [],
            "snapshot_unexpected_code_set": [],
            "snapshot_requested_codes": 1,
            "snapshot_returned_codes": 1,
            "snapshot_missing_codes": 0,
            "snapshot_unexpected_codes": 0,
            "realized_volatility": {
                "status": "ok",
                "realized_volatility_20": 0.2,
                "realized_volatility_60": 0.2,
                "realized_volatility_120": 0.2,
                "realized_volatility_estimate": 0.2,
                "reason": None,
                "sample_count": 120,
                "estimation_policy": "term_matched_sessions_v1",
                "term_matched": {"2026-08-28": term},
                "qfq_history": {
                    "status": "ok",
                    "market": ("HK" if symbol.endswith(".HK") else "US"),
                    "underlier_code": _underlier_code(symbol),
                    "autype": "QFQ",
                    "cache_identity": (
                        f"{'HK' if symbol.endswith('.HK') else 'US'}:"
                        f"{_underlier_code(symbol)}:QFQ"
                    ),
                    "completed_before": "2026-08-04",
                    "session_count": 120,
                    "input_hash": hashlib.sha256(
                        f"fixture:qfq:{symbol}".encode()
                    ).hexdigest(),
                },
                "trading_calendar": {
                    "status": "ok",
                    "market": ("HK" if symbol.endswith(".HK") else "US"),
                    "start": "2026-07-01",
                    "end": "2026-08-28",
                    "session_count": 42,
                },
            },
            "source_observed_at": observed_at,
            "completed_at_utc": observed_at,
        },
        "rows": [
            {
                "symbol": symbol,
                "option_type": "put",
                "expiration": "2026-08-28",
                "dte": 24,
                "contract_symbol": f"{symbol}-P",
                "strike": 100,
                "spot": 110,
                "bid": 2.0,
                "ask": 2.2,
                "implied_volatility": 0.3,
                "realized_volatility_20": 0.2,
                "realized_volatility_60": 0.2,
                "realized_volatility_120": 0.2,
                "realized_volatility_estimate": 0.2,
                "term_matched_rv": 0.2,
                "term_matched_rv_status": "ok",
                "term_matched_rv_reason": None,
                "term_matched_rv_remaining_sessions": 24,
                "term_matched_rv_lookback_sessions": 24,
                "term_matched_rv_input_start": "2026-07-01",
                "term_matched_rv_input_end": "2026-08-03",
                "term_matched_rv_input_session_count": 25,
                "term_matched_rv_input_hash": term_hash,
                "term_matched_rv_legacy_shadow": 0.2,
                "term_matched_rv_shadow_difference": 0.0,
                "multiplier": 100,
            }
        ],
    }
    raw_path, csv_path = save_outputs(root.parent.parent.parent, symbol, payload, output_root=root)
    receipt_path, _receipt = publish_required_data_quote_snapshot(
        runtime_root=root.parents[2],
        producer_root=root,
        producer_run_id=run_id,
        symbol=symbol,
        raw_path=raw_path,
        csv_path=csv_path,
        fetch_plan=fetch_plan,
        fetch_policy={
            "source": "opend",
            "host": "127.0.0.1",
            "port": 11111,
        },
        expected_fetch_contract=contract,
        source_observed_at=observed_at,
        completed_at=observed_at,
    )
    if not canonical_blob:
        def make_historical_inline_bundle(bundle: dict) -> None:
            bundle.pop("scan_blob_ref", None)
            bundle.update(
                {
                    "raw_json_base64": base64.b64encode(
                        raw_path.read_bytes()
                    ).decode(),
                    "required_data_csv_base64": base64.b64encode(
                        csv_path.read_bytes()
                    ).decode(),
                }
            )

        _rewrite_quote_bundle(
            root,
            make_historical_inline_bundle,
            receipt_path=receipt_path,
        )


def _publish_empty_quote(
    root: Path,
    *,
    run_id: str,
    symbol: str = "3690.HK",
) -> str:
    source_observed_at = _OBSERVED_AT
    fetch_plan = _fetch_plan(
        symbol,
        outcome="success_empty",
        observed_at=source_observed_at,
    )
    contract = _expected_contract(
        symbol,
        outcome="success_empty",
        fetch_plan=fetch_plan,
    )
    payload = {
        "symbol": symbol,
        "underlier_code": _underlier_code(symbol),
        "expiration_count": 0,
        "expirations": [],
        "meta": {
            "status": "ok",
            "source_outcome": "success_empty",
            "reason_code": "no_expirations",
            "source": "opend",
            "host": "127.0.0.1",
            "port": 11111,
            "trading_date": "2026-08-04",
            "snapshot_complete": True,
            "snapshot_requested_code_set": [],
            "snapshot_returned_code_set": [],
            "snapshot_missing_code_set": [],
            "snapshot_unexpected_code_set": [],
            "snapshot_requested_codes": 0,
            "snapshot_returned_codes": 0,
            "snapshot_missing_codes": 0,
            "snapshot_unexpected_codes": 0,
            "realized_volatility": {
                "status": "not_applicable_no_contracts"
            },
            "source_observed_at": source_observed_at,
            "completed_at_utc": source_observed_at,
        },
        "rows": [],
    }
    raw_path, csv_path = save_outputs(
        root.parent.parent.parent,
        symbol,
        payload,
        output_root=root,
    )
    publish_required_data_quote_snapshot(
        runtime_root=root.parents[2],
        producer_root=root,
        producer_run_id=run_id,
        symbol=symbol,
        raw_path=raw_path,
        csv_path=csv_path,
        fetch_plan=fetch_plan,
        fetch_policy={
            "source": "opend",
            "host": "127.0.0.1",
            "port": 11111,
        },
        expected_fetch_contract=contract,
        source_observed_at=source_observed_at,
        completed_at=source_observed_at,
    )
    return source_observed_at


def _summary(
    *symbols: str,
    outcomes: dict[str, str] | None = None,
    fetch_plans: dict[str, dict] | None = None,
) -> dict:
    plan_items = []
    for symbol in symbols:
        outcome = (outcomes or {}).get(symbol, "success_rows")
        fetch_plan = (fetch_plans or {}).get(symbol) or _fetch_plan(
            symbol,
            outcome=outcome,
        )
        contract = _expected_contract(
            symbol,
            outcome=outcome,
            fetch_plan=fetch_plan,
        )
        plan_items.append(
            {
                "symbol": symbol,
                "source": "opend",
                "fetch_binding": dict(contract["fetch_binding"]),
                "fetch_plan": fetch_plan,
                "expected_fetch_contract": contract,
                "projection_outcome": outcome,
                "discovery_status": "complete",
            }
        )
    plan_id = required_data_plan_id(plan_items)
    return {
        "schema_version": "1.0",
        "errors": 0,
        "global_required_data_plan": {
            "plan_id": plan_id,
            "symbols": plan_items,
            "symbols_count": len(plan_items),
            "discovery_complete": True,
        },
        "symbols": [],
        "results": [],
    }


def _rewrite_quote_bundle(
    root: Path,
    update,
    *,
    receipt_path: Path | None = None,
) -> None:
    receipt_path = receipt_path or next(
        root.glob("source_receipts/quotes/*/*/*/receipt.json")
    )
    receipt = json.loads(receipt_path.read_bytes())
    payload_path = root / receipt["payload_relpath"]
    bundle = json.loads(payload_path.read_bytes())
    update(bundle)
    payload_bytes = (
        json.dumps(
            bundle,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    payload_path.write_bytes(payload_bytes)
    receipt["payload_sha256"] = sha256_bytes(payload_bytes)
    receipt["snapshot_id"] = source_snapshot_id(
        source_kind=receipt["source_kind"],
        source_native_id=receipt["source_native_id"],
        source_observed_at=receipt["source_observed_at"],
        payload_sha256=receipt["payload_sha256"],
        producer_policy_hash=receipt["producer_policy_hash"],
    )
    receipt_path.write_bytes(
        (
            json.dumps(
                receipt,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
    )


def _seal(root: Path, manifest_path: Path, summary: dict) -> dict:
    return seal_required_data_snapshot(
        manifest_path=manifest_path,
        required_data_root=root,
        run_id="run-1",
        prefetch_summary=summary,
    )


def _resolve(
    root: Path,
    manifest_path: Path,
    symbol: str = "3690.HK",
    **overrides,
) -> dict:
    kwargs = {
        "manifest_path": manifest_path,
        "expected_run_id": "run-1",
        "symbol": symbol,
        "required_data_root": root,
    }
    kwargs.update(overrides)
    return resolve_frozen_required_data(**kwargs)


def _retire(
    root: Path,
    manifest_path: Path,
    manifest: dict,
    manifest_bytes: bytes,
) -> dict:
    return retire_required_data_snapshot_shadows(
        manifest_path=manifest_path,
        required_data_root=root,
        manifest=manifest,
        manifest_bytes=manifest_bytes,
    )


def _batch(root: Path, manifest_path: Path):
    return resolve_frozen_required_data_csv_bytes_batch(
        manifest_path=manifest_path,
        expected_run_id="run-1",
        required_data_root=root,
    )


def _sealed_canonical_snapshot(
    tmp_path: Path,
    *,
    include_failed_symbol: bool = False,
) -> tuple[Path, Path, dict, bytes]:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    symbols = ("3690.HK", "9898.HK") if include_failed_symbol else ("3690.HK",)
    manifest = _seal(root, manifest_path, _summary(*symbols))
    return root, manifest_path, manifest, manifest_path.read_bytes()


def test_scoped_blob_reads_reuse_verified_bytes_and_detect_replacement(tmp_path, monkeypatch):
    _, _, manifest, _ = _sealed_canonical_snapshot(tmp_path)
    ref = manifest["symbols"]["3690.HK"]["scan_blob_ref"]
    path = tmp_path / ref["blob_relpath"]
    original = path.read_bytes()
    materialize = scan_blobs._validate_required_data_scan_blob_payload
    calls = []

    def count(payload):
        calls.append(payload["symbol"])
        return materialize(payload)

    monkeypatch.setattr(scan_blobs, "_validate_required_data_scan_blob_payload", count)
    with scan_blobs.scan_blob_read_scope():
        first = load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=ref)
        first["payload"]["provider_payload"].clear()
        second = load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=ref)
        assert second["payload"]["provider_payload"]["symbol"] == "3690.HK"
        assert first["required_data_csv_bytes"] == second["required_data_csv_bytes"]
        assert calls == ["3690.HK"]
        # Damage the gzip CRC without changing the file size or reference.
        path.write_bytes(original[:-8] + bytes([original[-8] ^ 1]) + original[-7:])
        with pytest.raises(RequiredDataBlobError, match="unreadable"):
            load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=ref)

    path.write_bytes(original)
    load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=ref)
    assert calls == ["3690.HK", "3690.HK"]


def test_sealed_snapshot_resolves_exact_current_run_bytes(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")

    manifest = _seal(root, manifest_path, _summary("3690.HK"))

    assert manifest["status"] == "complete"
    assert manifest["summary"] == {"symbols_total": 1, "ready": 1, "failed": 0}
    entry = manifest["symbols"]["3690.HK"]
    tracked_paths = [
        root / entry["raw_json_relpath"],
        root / entry["required_data_csv_relpath"],
        root / entry["receipt_relpath"],
    ]
    before = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in tracked_paths
    }
    evidence = None
    for _account in ("lx", "sy"):
        evidence = _resolve(root, manifest_path)
    assert evidence is not None
    assert evidence["snapshot_id"] == manifest["symbols"]["3690.HK"]["snapshot_id"]
    assert evidence["plan_id"] == _summary("3690.HK")[
        "global_required_data_plan"
    ]["plan_id"]
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in tracked_paths
    } == before


def test_compact_snapshot_cleanup_retires_shadows_and_reenters(
    tmp_path: Path,
) -> None:
    root, manifest_path, manifest, manifest_bytes = _sealed_canonical_snapshot(
        tmp_path
    )
    entry = manifest["symbols"]["3690.HK"]
    raw = root / entry["raw_json_relpath"]
    csv = root / entry["required_data_csv_relpath"]
    expected_bytes = raw.stat().st_size + csv.stat().st_size

    first = _retire(root, manifest_path, manifest, manifest_bytes)
    second = _retire(root, manifest_path, manifest, manifest_bytes)

    assert first == {
        "removed_files": 2,
        "removed_bytes": expected_bytes,
        "absent_files": 0,
        "failed_files": 0,
    }
    assert second == {
        "removed_files": 0,
        "removed_bytes": 0,
        "absent_files": 2,
        "failed_files": 0,
    }
    assert not raw.exists()
    assert not csv.exists()
    assert _resolve(root, manifest_path)["read_source"] == "canonical_blob"


def test_cleanup_durability_failure_preserves_every_shadow(
    monkeypatch,
    tmp_path: Path,
) -> None:
    root, manifest_path, manifest, manifest_bytes = _sealed_canonical_snapshot(
        tmp_path
    )
    entry = manifest["symbols"]["3690.HK"]
    raw = root / entry["raw_json_relpath"]
    csv = root / entry["required_data_csv_relpath"]
    original = required_data_snapshot_module.fsync_required_data_bound_file

    def fail_manifest_flush(*, root: Path, relpath: str, expected_bytes: bytes) -> None:
        if relpath.endswith(f"/state/{manifest_path.name}"):
            raise required_data_snapshot_module.RequiredDataBlobError(
                "injected durability failure"
            )
        original(root=root, relpath=relpath, expected_bytes=expected_bytes)

    monkeypatch.setattr(
        "src.application.required_data_snapshot.fsync_required_data_bound_file",
        fail_manifest_flush,
    )

    result = _retire(root, manifest_path, manifest, manifest_bytes)

    assert result["failed_files"] == 2
    assert raw.is_file()
    assert csv.is_file()
    assert manifest_path.is_file()


def test_cleanup_processes_one_blob_payload_at_a_time(
    monkeypatch,
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    for symbol in ("3690.HK", "0700.HK"):
        _publish_quote(
            root,
            run_id="run-1",
            symbol=symbol,
            canonical_blob=True,
        )
    manifest = _seal(root, manifest_path, _summary("3690.HK", "0700.HK"))
    events: list[str] = []
    original_load = required_data_snapshot_module.load_required_data_scan_blob
    original_retire = required_data_snapshot_module.retire_required_data_shadow_file

    import weakref

    class TrackedBlob(dict):
        pass

    previous = None

    def load_one(**kwargs):
        nonlocal previous
        assert previous is None or previous() is None
        loaded = TrackedBlob(original_load(**kwargs))
        previous = weakref.ref(loaded)
        events.append("load")
        return loaded

    def retire_one(**kwargs):
        events.append("retire")
        return original_retire(**kwargs)

    monkeypatch.setattr(
        required_data_snapshot_module,
        "load_required_data_scan_blob",
        load_one,
    )
    monkeypatch.setattr(
        required_data_snapshot_module,
        "retire_required_data_shadow_file",
        retire_one,
    )

    result = _retire(root, manifest_path, manifest, manifest_path.read_bytes())

    assert result["removed_files"] == 4
    assert result["failed_files"] == 0
    assert events == ["load", "retire", "retire", "load", "retire", "retire"]


@pytest.mark.parametrize(
    "unsafe_kind",
    ("mismatch", "hardlink", "leaf_symlink", "parent_symlink", "directory", "fifo"),
)
def test_cleanup_preserves_each_unsafe_shadow(
    unsafe_kind: str,
    tmp_path: Path,
) -> None:
    root, manifest_path, manifest, manifest_bytes = _sealed_canonical_snapshot(
        tmp_path
    )
    entry = manifest["symbols"]["3690.HK"]
    raw = root / entry["raw_json_relpath"]
    csv = root / entry["required_data_csv_relpath"]
    if unsafe_kind == "mismatch":
        raw.write_bytes(raw.read_bytes() + b"\n")
    elif unsafe_kind == "hardlink":
        os.link(raw, raw.with_name("hardlink.json"))
    elif unsafe_kind == "leaf_symlink":
        outside = root / "outside.json"
        outside.write_bytes(raw.read_bytes())
        raw.unlink()
        raw.symlink_to(outside)
    elif unsafe_kind in {"directory", "fifo"}:
        raw.rename(raw.with_suffix(".regular"))
        if unsafe_kind == "directory":
            raw.mkdir()
        else:
            os.mkfifo(raw)
    else:
        real_raw = root / "raw-real"
        raw.parent.rename(real_raw)
        raw.parent.symlink_to(real_raw, target_is_directory=True)

    with _fifo_deadline("shadow cleanup"):
        result = _retire(root, manifest_path, manifest, manifest_bytes)

    assert result["removed_files"] == 1
    assert result["failed_files"] == 1
    assert not csv.exists()
    assert raw.exists()
    assert manifest_path.read_bytes() == manifest_bytes
    with pytest.raises(FrozenRequiredDataUnavailable, match="receipt_or_payload_mismatch"):
        _resolve(root, manifest_path)
    if unsafe_kind == "fifo":
        assert raw.is_fifo()


def test_cleanup_handles_partial_manifest_and_skips_legacy_receipt(
    tmp_path: Path,
) -> None:
    root, manifest_path, manifest, manifest_bytes = _sealed_canonical_snapshot(
        tmp_path / "partial",
        include_failed_symbol=True,
    )
    partial = _retire(root, manifest_path, manifest, manifest_bytes)
    legacy_root, legacy_manifest_path = _workspace(tmp_path / "legacy")
    _publish_quote(legacy_root, run_id="run-1")
    legacy_manifest = _seal(legacy_root, legacy_manifest_path, _summary("3690.HK"))
    legacy = _retire(legacy_root, legacy_manifest_path, legacy_manifest, legacy_manifest_path.read_bytes())

    assert manifest["status"] == "partial"
    assert partial["removed_files"] == 2
    assert partial["failed_files"] == 0
    assert legacy == {
        "removed_files": 0,
        "removed_bytes": 0,
        "absent_files": 0,
        "failed_files": 0,
    }
    assert (legacy_root / "raw/3690.HK_required_data.json").is_file()
    assert (legacy_root / "parsed/3690.HK_required_data.csv").is_file()


def test_cleanup_preserves_historical_dual_output_receipt(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    raw = root / "raw/3690.HK_required_data.json"
    csv = root / "parsed/3690.HK_required_data.csv"
    _rewrite_quote_bundle(
        root,
        lambda bundle: bundle.update(
            {
                "raw_json_base64": base64.b64encode(raw.read_bytes()).decode(),
                "required_data_csv_base64": base64.b64encode(
                    csv.read_bytes()
                ).decode(),
            }
        ),
    )
    manifest = _seal(root, manifest_path, _summary("3690.HK"))

    result = _retire(root, manifest_path, manifest, manifest_path.read_bytes())

    assert result == {
        "removed_files": 0,
        "removed_bytes": 0,
        "absent_files": 0,
        "failed_files": 0,
    }
    assert raw.is_file()
    assert csv.is_file()


def test_cleanup_rejects_noncanonical_and_traversal_paths(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    original = root / "raw/3690.HK_required_data.json"
    custom = root / "raw/custom.json"
    original.rename(custom)
    _rewrite_quote_bundle(
        root,
        lambda bundle: bundle.update({"raw_json_relpath": "raw/custom.json"}),
    )
    manifest = _seal(root, manifest_path, _summary("3690.HK"))

    result = _retire(root, manifest_path, manifest, manifest_path.read_bytes())

    assert manifest["status"] == "complete"
    assert result["failed_files"] == 2
    assert custom.is_file()
    assert (root / "parsed/3690.HK_required_data.csv").is_file()
    with pytest.raises(
        required_data_snapshot_module.RequiredDataBlobError,
        match="path is invalid",
    ):
        required_data_snapshot_module.retire_required_data_shadow_file(
            root=root,
            relpath="../outside.json",
            expected_bytes=b"",
        )


def test_canonical_root_resolves_without_legacy_and_corruption_fails_closed(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    old_receipt_path = next(root.glob("source_receipts/quotes/*/*/*/receipt.json"))
    old_receipt = json.loads(old_receipt_path.read_text(encoding="utf-8"))
    validated = validate_source_receipt(
        old_receipt,
        producer_root=root,
        now=datetime.now(timezone.utc),
        expected_source_kind="quotes",
    )
    bundle = json.loads(validated["payload_bytes"])
    assert "raw_json_base64" not in bundle
    assert "required_data_csv_base64" not in bundle
    (root / bundle["raw_json_relpath"]).unlink()
    (root / bundle["required_data_csv_relpath"]).unlink()

    manifest = _seal(root, manifest_path, _summary("3690.HK"))
    entry = manifest["symbols"]["3690.HK"]
    evidence = _resolve(root, manifest_path)

    assert entry["scan_blob_ref"] == bundle["scan_blob_ref"]
    assert evidence["scan_blob_ref"] == entry["scan_blob_ref"]
    assert evidence["read_source"] == "canonical_blob"


    blob_path = tmp_path / entry["scan_blob_ref"]["blob_relpath"]
    blob_path.write_bytes(b"corrupt")
    with pytest.raises(
        FrozenRequiredDataUnavailable,
        match="receipt_or_payload_mismatch",
    ):
        _resolve(root, manifest_path)




@contextmanager
def _fifo_deadline(operation: str) -> Iterator[None]:
    def fail_on_deadline(_signum, _frame) -> None:
        # pytest.fail escapes the facade's broad Exception wrappers.
        pytest.fail(f"{operation} blocked on a FIFO without a writer")

    previous_handler = signal.signal(signal.SIGALRM, fail_on_deadline)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        # A timeout is a failure, never an acceptable rejection result.
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


@pytest.mark.parametrize("entrypoint", ("frozen_batch", "canonical_blob", "publisher"))
def test_canonical_blob_fifo_is_rejected_without_waiting_for_writer(
    tmp_path: Path,
    entrypoint: str,
) -> None:
    root, manifest_path, manifest, _manifest_bytes = _sealed_canonical_snapshot(
        tmp_path
    )
    blob_ref = manifest["symbols"]["3690.HK"]["scan_blob_ref"]
    expected_csv = (root / "parsed/3690.HK_required_data.csv").read_bytes()

    # Prove the sealed fixture works through the real readers and adoption path.
    assert _batch(root, manifest_path).resolve("3690.HK")[1] == expected_csv
    loaded = load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=blob_ref)
    assert loaded["required_data_csv_bytes"] == expected_csv
    publication = {
        "runtime_root": tmp_path,
        "symbol": "3690.HK",
        "market": "HK",
        "raw_json_bytes": loaded["raw_json_bytes"],
        "required_data_csv_bytes": expected_csv,
        "columns": loaded["payload"]["projection"]["columns"],
    }
    assert publish_required_data_scan_blob(**publication) == blob_ref

    blob_path = tmp_path / blob_ref["blob_relpath"]
    blob_path.rename(blob_path.with_suffix(".regular"))
    os.mkfifo(blob_path)

    with _fifo_deadline(entrypoint):
        if entrypoint == "frozen_batch":
            with pytest.raises(
                FrozenRequiredDataUnavailable, match="receipt_or_payload_mismatch",
            ):
                _batch(root, manifest_path)
        else:
            with pytest.raises(RequiredDataBlobError, match="not a regular file"):
                if entrypoint == "canonical_blob":
                    load_required_data_scan_blob(runtime_root=tmp_path, blob_ref=blob_ref)
                else:
                    publish_required_data_scan_blob(**publication)
    assert blob_path.is_fifo()


def test_shadow_comparison_rejects_fifo_without_waiting_for_writer(tmp_path: Path) -> None:
    shadow = tmp_path / "shadow.json"
    expected_bytes = b"shadow data"
    shadow.write_bytes(expected_bytes)
    assert required_data_shadow_file_matches(shadow, expected_bytes)
    assert not required_data_shadow_file_matches(shadow, b"wrong bytes")
    os.link(shadow, tmp_path / "hardlink.json")
    assert required_data_shadow_file_matches(shadow, expected_bytes)

    shadow.rename(shadow.with_suffix(".regular"))
    os.mkfifo(shadow)

    with _fifo_deadline("shadow comparison"):
        assert not required_data_shadow_file_matches(shadow, expected_bytes)
    assert shadow.is_fifo()


@pytest.mark.parametrize(
    ("entrypoint", "message"),
    (("fsync", "changed before cleanup"), ("retire", "shadow content mismatch")),
)
def test_bound_file_operations_reject_fifo_without_waiting_for_writer(
    tmp_path: Path,
    entrypoint: str,
    message: str,
) -> None:
    bound_file = tmp_path / "bound.json"
    expected_bytes = b"bound data"
    bound_file.write_bytes(expected_bytes)
    operation = (
        fsync_required_data_bound_file
        if entrypoint == "fsync"
        else retire_required_data_shadow_file
    )
    result = operation(root=tmp_path, relpath=bound_file.name, expected_bytes=expected_bytes)
    if entrypoint == "fsync":
        assert bound_file.read_bytes() == expected_bytes
        bound_file.rename(bound_file.with_suffix(".regular"))
    else:
        assert result == "removed"
        assert not bound_file.exists()
    os.mkfifo(bound_file)

    with _fifo_deadline(entrypoint):
        with pytest.raises(RequiredDataBlobError, match=message):
            operation(root=tmp_path, relpath=bound_file.name, expected_bytes=expected_bytes)
    assert bound_file.is_fifo()


def test_manifest_snapshot_returns_the_exact_validated_generation(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    sealed = _seal(root, manifest_path, _summary("3690.HK"))

    payload, resolved_root, manifest_bytes = (
        load_required_data_snapshot_manifest_snapshot(
            manifest_path=manifest_path,
            expected_run_id="run-1",
            expected_required_data_root=root,
        )
    )
    manifest_path.write_text("{}\n", encoding="utf-8")

    assert payload == sealed
    assert resolved_root == root.resolve()
    assert json.loads(manifest_bytes) == sealed


def test_sealed_snapshot_accepts_positive_success_empty_evidence(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    observed_at = _publish_empty_quote(root, run_id="run-1")

    manifest = _seal(
        root,
        manifest_path,
        _summary(
            "3690.HK",
            outcomes={"3690.HK": "success_empty"},
        ),
    )

    assert manifest["status"] == "complete"
    entry = manifest["symbols"]["3690.HK"]
    assert entry["status"] == "ready"
    assert entry["source_outcome"] == "success_empty"
    assert entry["reason_code"] == "no_expirations"
    evidence = _resolve(root, manifest_path)
    assert evidence["source_outcome"] == "success_empty"
    assert evidence["reason_code"] == "no_expirations"
    assert evidence["source_observed_at"] == observed_at


@pytest.mark.parametrize("empty_symbol", ["0700.HK", "9898.HK"])
@pytest.mark.parametrize("rows_use_blob", [False, True])
@pytest.mark.parametrize("include_failed_symbol", [False, True])
def test_mixed_ready_outcomes_seal_resolve_and_reseal(
    tmp_path: Path,
    empty_symbol: str,
    rows_use_blob: bool,
    include_failed_symbol: bool,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    rows_symbol = "9898.HK" if empty_symbol == "0700.HK" else "0700.HK"
    _publish_empty_quote(root, run_id="run-1", symbol=empty_symbol)
    _publish_quote(
        root, run_id="run-1", symbol=rows_symbol, canonical_blob=rows_use_blob,
    )
    symbols = [rows_symbol, empty_symbol]
    if include_failed_symbol:
        symbols.append("9992.HK")
    summary = _summary(*symbols, outcomes={empty_symbol: "success_empty"})

    manifest = _seal(root, manifest_path, summary)

    assert manifest["status"] == ("partial" if include_failed_symbol else "complete")
    assert manifest["summary"] == {
        "symbols_total": len(symbols),
        "ready": 2,
        "failed": int(include_failed_symbol),
    }
    batch = _batch(root, manifest_path)
    for symbol, outcome, reason in (
        (empty_symbol, "success_empty", "no_expirations"),
        (rows_symbol, "success_rows", None),
    ):
        entry = manifest["symbols"][symbol]
        evidence, csv_bytes = batch.resolve(symbol)
        assert entry["status"] == "ready"
        assert evidence["source_outcome"] == outcome
        assert evidence["reason_code"] == reason
        assert evidence["snapshot_id"] == entry["snapshot_id"]
        assert csv_bytes == (root / entry["required_data_csv_relpath"]).read_bytes()
    assert ("scan_blob_ref" in manifest["symbols"][rows_symbol]) == rows_use_blob
    if include_failed_symbol:
        with pytest.raises(FrozenRequiredDataUnavailable) as failed:
            batch.resolve("9992.HK")
        assert failed.value.reason == "quote_receipt_unavailable"

    manifest_bytes = manifest_path.read_bytes()
    assert _seal(root, manifest_path, summary) == manifest
    assert manifest_path.read_bytes() == manifest_bytes


@pytest.mark.parametrize("optional_field", ["reason_code", "scan_blob_ref"])
def test_loading_reordered_optional_ready_fields_is_order_independent(
    tmp_path: Path,
    optional_field: str,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(
        root, run_id="run-1", symbol="0700.HK",
        canonical_blob=(optional_field == "reason_code"),
    )
    if optional_field == "reason_code":
        _publish_empty_quote(root, run_id="run-1", symbol="9898.HK")
        outcomes = {"9898.HK": "success_empty"}
    else:
        _publish_quote(root, run_id="run-1", symbol="9898.HK", canonical_blob=True)
        outcomes = {}
    manifest = _seal(root, manifest_path, _summary("0700.HK", "9898.HK", outcomes=outcomes))
    assert optional_field not in manifest["symbols"]["0700.HK"]
    assert optional_field in manifest["symbols"]["9898.HK"]
    manifest["symbols"] = dict(reversed(list(manifest["symbols"].items())))
    assert manifest["content_sha256"] == canonical_sha256(
        {key: value for key, value in manifest.items() if key != "content_sha256"}
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    batch = _batch(root, manifest_path)

    assert list(batch.manifest["symbols"]) == ["9898.HK", "0700.HK"]
    for symbol, entry in manifest["symbols"].items():
        assert batch.resolve(symbol)[0]["snapshot_id"] == entry["snapshot_id"]
        assert _resolve(root, manifest_path, symbol=symbol)["snapshot_id"] == entry["snapshot_id"]


@pytest.mark.parametrize("invalid_field", ["unexpected_field", "receipt_hash"])
def test_loading_rejects_invalid_ready_fields_with_valid_content_hash(
    tmp_path: Path,
    invalid_field: str,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    manifest = _seal(root, manifest_path, _summary("3690.HK"))
    entry = manifest["symbols"]["3690.HK"]
    if invalid_field == "unexpected_field":
        entry[invalid_field] = "unexpected"
    else:
        entry.pop(invalid_field)
    manifest["content_sha256"] = canonical_sha256(
        {key: value for key, value in manifest.items() if key != "content_sha256"}
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(FrozenRequiredDataUnavailable) as invalid:
        _batch(root, manifest_path)

    assert invalid.value.reason == "manifest_invalid"
    assert "ready manifest entry fields do not match schema" in invalid.value.detail


def test_live_batch_rechecks_success_empty_freshness_when_symbol_is_resolved(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_empty_quote(root, run_id="run-1")
    _seal(
        root,
        manifest_path,
        _summary(
            "3690.HK",
            outcomes={"3690.HK": "success_empty"},
        ),
    )
    batch = _batch(root, manifest_path)
    expires_at = datetime.fromisoformat(
        str(batch.entries["3690.HK"][0]["expires_at"]).replace("Z", "+00:00")
    )

    with pytest.raises(FrozenRequiredDataUnavailable) as stale:
        batch.resolve("3690.HK", now=expires_at)

    assert stale.value.reason == "receipt_or_payload_mismatch"
    assert "stale" in stale.value.detail


@pytest.mark.parametrize(
    "source_outcome",
    ("provider_error", "parse_error", "not_attempted"),
)
def test_frozen_bundle_rejects_rows_with_non_success_source_outcome(
    source_outcome: str,
) -> None:
    raw_payload = {
        "meta": {
            "status": "ok",
            "source_outcome": source_outcome,
            "reason_code": "UPSTREAM_FAILURE",
        },
        "rows": [{"symbol": "3690.HK"}],
    }
    with pytest.raises(
        SourceReceiptError,
        match="non-success required-data bundle contains rows",
    ):
        _validate_complete_required_data_bundle(raw_payload=raw_payload, required_data_csv_bytes=b"")


def test_sealed_snapshot_rejects_tampered_csv_and_other_run_receipt(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    _seal(root, manifest_path, _summary("3690.HK"))
    csv_path = root / "parsed" / "3690.HK_required_data.csv"
    csv_path.write_bytes(csv_path.read_bytes() + b"\n")

    with pytest.raises(FrozenRequiredDataUnavailable) as tampered:
        _resolve(root, manifest_path)
    assert tampered.value.reason == "receipt_or_payload_mismatch"

    other_root, other_manifest = _workspace(tmp_path / "other")
    _publish_quote(other_root, run_id="older-run")
    failed = _seal(other_root, other_manifest, _summary("3690.HK"))
    assert failed["status"] == "failed"
    assert failed["symbols"]["3690.HK"]["reason"] == "quote_receipt_unavailable"


def test_partial_snapshot_keeps_ready_symbol_and_types_failed_symbol(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", symbol="3690.HK")
    summary = _summary("3690.HK", "9898.HK")
    summary["errors"] = 1
    summary["symbols"] = [
        {
            "symbol": "9898.HK",
            "status": "error",
            "message": "empty_chain",
            "error_type": "RequiredDataFetchError",
        }
    ]

    manifest = _seal(root, manifest_path, summary)

    assert manifest["status"] == "partial"
    assert manifest["symbols"]["3690.HK"]["status"] == "ready"
    assert manifest["symbols"]["9898.HK"]["status"] == "failed"
    batch = _batch(root, manifest_path)
    evidence, csv_bytes = batch.resolve("3690.HK")
    assert evidence["snapshot_id"] == manifest["symbols"]["3690.HK"][
        "snapshot_id"
    ]
    assert b"3690.HK" in csv_bytes
    with pytest.raises(FrozenRequiredDataUnavailable) as failed:
        batch.resolve("9898.HK")
    assert failed.value.reason == "empty_chain"
    with pytest.raises(FrozenRequiredDataUnavailable) as compatible:
        _resolve(root, manifest_path, symbol="9898.HK", now=datetime(2099, 1, 1, tzinfo=timezone.utc))
    assert compatible.value.reason == "empty_chain"


@pytest.mark.parametrize("canonical_blob", [False, True])
def test_projection_reuse_still_checks_bound_bytes(tmp_path, monkeypatch, canonical_blob):
    from unittest.mock import Mock
    from src.application import required_data_snapshot as snapshot

    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=canonical_blob)
    manifest = _seal(root, manifest_path, _summary("3690.HK"))
    projection = Mock(wraps=snapshot.validate_required_data_quote_projection)
    monkeypatch.setattr(snapshot, "validate_required_data_quote_projection", projection)
    scope = snapshot.FrozenProjectionReadScope()

    def read():
        return resolve_frozen_required_data_csv_bytes_batch(
            manifest_path=manifest_path, expected_run_id="run-1", required_data_root=root,
            projection_scope=scope, require_fresh=False,
        ).resolve("3690.HK")

    first, csv_bytes = read()
    first["required_data_coverage"]["status"] = "changed by consumer"
    second, revalidated_bytes = read()
    assert second["required_data_coverage"]["status"] != "changed by consumer"
    assert revalidated_bytes == csv_bytes
    assert projection.call_count == 1

    if canonical_blob:
        ref = manifest["symbols"]["3690.HK"]["scan_blob_ref"]
        source = root.parents[2] / ref["blob_relpath"]
    else:
        source = root / manifest["symbols"]["3690.HK"]["required_data_csv_relpath"]
    source.write_bytes(source.read_bytes()[:-1])
    with pytest.raises(FrozenRequiredDataUnavailable) as corrupted:
        read()
    assert corrupted.value.reason == "receipt_or_payload_mismatch"


@pytest.mark.parametrize("mutate_blob", [False, True])
def test_seal_reuses_resolver_projection_after_fresh_blob_read(tmp_path, monkeypatch, mutate_blob):
    from unittest.mock import Mock
    from src.application import opend_symbol_outputs as outputs
    from src.application import required_data_snapshot as snapshot

    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    validate_bytes = Mock(wraps=outputs.validate_required_data_quote_bytes)
    validate_loaded = Mock(wraps=outputs.validate_required_data_quote_projection)
    validate_projection = Mock(wraps=snapshot.validate_required_data_quote_projection)
    resolve = snapshot.resolve_exact_fresh_required_data_quote_receipt

    def resolve_then_mutate(**kwargs):
        evidence = resolve(**kwargs)
        assert evidence is not None
        if mutate_blob:
            blob = root.parents[2] / evidence["scan_blob_ref"]["blob_relpath"]
            blob.write_bytes(blob.read_bytes()[:-1])
        return evidence

    monkeypatch.setattr(outputs, "validate_required_data_quote_bytes", validate_bytes)
    monkeypatch.setattr(outputs, "validate_required_data_quote_projection", validate_loaded)
    monkeypatch.setattr(snapshot, "validate_required_data_quote_projection", validate_projection)
    monkeypatch.setattr(snapshot, "resolve_exact_fresh_required_data_quote_receipt", resolve_then_mutate)
    result = _seal(root, manifest_path, _summary("3690.HK"))

    entry = result["symbols"]["3690.HK"]
    assert entry["status"] == ("failed" if mutate_blob else "ready")
    if mutate_blob:
        assert entry["reason"] == "quote_receipt_invalid"
    assert validate_bytes.call_count == 0
    assert validate_loaded.call_count == 1
    assert validate_projection.call_count == 0


def test_batch_validates_each_ready_symbol_once(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application import required_data_snapshot as snapshot

    root, manifest_path = _workspace(tmp_path)
    for symbol in ("3690.HK", "9898.HK"):
        _publish_quote(root, run_id="run-1", symbol=symbol)
    _seal(root, manifest_path, _summary("3690.HK", "9898.HK"))
    original_validate = snapshot._validate_ready_entry
    validated_symbols: list[str] = []

    def _count_validate(**kwargs):
        validated_symbols.append(str(kwargs["symbol"]))
        return original_validate(**kwargs)

    monkeypatch.setattr(snapshot, "_validate_ready_entry", _count_validate)
    batch = _batch(root, manifest_path)

    assert validated_symbols == ["3690.HK", "9898.HK"]
    assert b"3690.HK" in batch.resolve("3690.HK")[1]
    assert b"9898.HK" in batch.resolve("9898.HK")[1]
    assert validated_symbols == ["3690.HK", "9898.HK"]


def test_contract_mismatch_fails_one_symbol_without_losing_ready_peer(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", symbol="3690.HK")
    _publish_quote(root, run_id="run-1", symbol="9898.HK")
    mismatched_plan = _fetch_plan("9898.HK")
    mismatched_plan["side_plans"][0]["planning_reason"] = (
        "fixture mismatched exact position contract"
    )
    summary = _summary(
        "3690.HK",
        "9898.HK",
        fetch_plans={"9898.HK": mismatched_plan},
    )

    manifest = _seal(root, manifest_path, summary)

    assert manifest["status"] == "partial"
    assert manifest["symbols"]["3690.HK"]["status"] == "ready"
    assert manifest["symbols"]["9898.HK"] == {
        "status": "failed",
        "reason": "quote_receipt_unavailable",
        "error_type": "RequiredDataFetchError",
    }


def test_seal_rereads_canonical_blob_after_manifest_write(tmp_path, monkeypatch):
    from src.application import required_data_snapshot as snapshot

    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1", canonical_blob=True)
    write_json = snapshot.atomic_write_json

    def corrupt_after_write(path, payload):
        write_json(path, payload)
        ref = payload["symbols"]["3690.HK"]["scan_blob_ref"]
        blob = root.parents[2] / ref["blob_relpath"]
        blob.write_bytes(blob.read_bytes()[:-1])

    monkeypatch.setattr(snapshot, "atomic_write_json", corrupt_after_write)
    with pytest.raises(snapshot.RequiredDataSnapshotError, match="compressed size mismatch"):
        _seal(root, manifest_path, _summary("3690.HK"))


def test_snapshot_seal_rejects_self_inconsistent_plan_authority(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    summary = _summary("3690.HK")
    plan = summary["global_required_data_plan"]
    plan["symbols"][0]["fetch_plan"]["projection_outcome"] = (
        "success_empty"
    )
    plan["plan_id"] = required_data_plan_id(plan["symbols"])

    with pytest.raises(
        RequiredDataSnapshotError,
        match="global plan fetch plan contradicts its contract",
    ):
        _seal(root, manifest_path, summary)
    assert not manifest_path.exists()


def test_frozen_snapshot_rejects_manifest_content_tampering(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    _seal(root, manifest_path, _summary("3690.HK"))
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["status"] = "partial"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(FrozenRequiredDataUnavailable) as tampered:
        _resolve(root, manifest_path)
    assert tampered.value.reason == "manifest_invalid"


def test_snapshot_seal_rejects_mismatched_plan_id(tmp_path: Path) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    summary = _summary("3690.HK")
    summary["global_required_data_plan"]["plan_id"] = "a" * 64

    with pytest.raises(
        RequiredDataSnapshotError,
        match="global required-data plan id mismatch",
    ):
        _seal(root, manifest_path, summary)
    assert not manifest_path.exists()


def test_frozen_snapshot_cross_checks_manifest_plan_against_receipt(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    _seal(root, manifest_path, _summary("3690.HK"))
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["symbols"]["3690.HK"]["fetch_plan"]["min_dte"] = 999
    payload["content_sha256"] = canonical_sha256(
        {
            key: value
            for key, value in payload.items()
            if key != "content_sha256"
        }
    )
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(FrozenRequiredDataUnavailable) as mismatched:
        _resolve(root, manifest_path)
    assert mismatched.value.reason == "receipt_or_payload_mismatch"


def test_frozen_snapshot_rejects_forged_manifest_contract(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    _seal(root, manifest_path, _summary("3690.HK"))
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    forged_plan = _fetch_plan("3690.HK")
    forged_plan["side_plans"][0]["planning_reason"] = (
        "fixture forged exact position contract"
    )
    forged_contract = _expected_contract(
        "3690.HK",
        fetch_plan=forged_plan,
    )
    entry = payload["symbols"]["3690.HK"]
    entry["fetch_plan"] = forged_plan
    entry["expected_fetch_contract"] = forged_contract
    entry["expected_fetch_contract_sha256"] = forged_contract[
        "contract_sha256"
    ]
    payload["content_sha256"] = canonical_sha256(
        {
            key: value
            for key, value in payload.items()
            if key != "content_sha256"
        }
    )
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(FrozenRequiredDataUnavailable) as mismatched:
        _resolve(root, manifest_path)
    assert mismatched.value.reason == "receipt_or_payload_mismatch"


def test_frozen_snapshot_rejects_expired_receipt_and_missing_manifest(
    tmp_path: Path,
) -> None:
    root, manifest_path = _workspace(tmp_path)
    _publish_quote(root, run_id="run-1")
    _seal(root, manifest_path, _summary("3690.HK"))

    with pytest.raises(FrozenRequiredDataUnavailable) as expired:
        _resolve(root, manifest_path, now=datetime(2099, 1, 1, tzinfo=timezone.utc))
    assert expired.value.reason == "receipt_or_payload_mismatch"

    manifest_path.unlink()
    with pytest.raises(FrozenRequiredDataUnavailable) as missing:
        _resolve(root, manifest_path)
    assert missing.value.reason == "manifest_invalid"
