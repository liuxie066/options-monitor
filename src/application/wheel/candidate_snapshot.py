from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.risk_capacity import validate_ordinary_put_claims
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from src.application.candidate_snapshot_contract import (
    CANDIDATE_CAPTURE_STATUSES,
    CandidateSnapshotContractError,
    assert_current_candidate_artifact_boundary,
    dependency_hash,
    normalize_dependencies,
    normalize_json_value,
    required_text,
    required_data_coverage_fields,
    sha256_text,
    utc_timestamp,
    validate_candidate_run_mode,
)
from src.application.tick_run_workspace import (
    AccountRunConfigError,
    account_run_config_path,
    load_published_account_run_config,
    read_account_run_state_bytes_safely,
    write_account_run_state_bytes_once_safely,
)


WHEEL_CANDIDATE_SNAPSHOT_SCHEMA_V2 = "wheel_candidate_snapshot.v2"
WHEEL_CANDIDATE_SNAPSHOT_SCHEMA_V3 = "wheel_candidate_snapshot.v3"
WHEEL_CANDIDATE_SNAPSHOT_SCHEMA = WHEEL_CANDIDATE_SNAPSHOT_SCHEMA_V3
WHEEL_CANDIDATE_SNAPSHOT_FILE_V1 = "wheel_candidate_snapshot.json"
WHEEL_CANDIDATE_SNAPSHOT_FILE_V2 = "wheel_candidate_snapshot.v2.json"
WHEEL_CANDIDATE_SNAPSHOT_FILE_V3 = "wheel_candidate_snapshot.v3.json"
WHEEL_CANDIDATE_SNAPSHOT_FILE = WHEEL_CANDIDATE_SNAPSHOT_FILE_V3

WHEEL_STATUS_POLICY = "normal_skips.v1"
WHEEL_SCAN_RECOMMENDATION_EVIDENCE_SCHEMA = "wheel_scan_recommendation_evidence.v1"
_MARKET_TIMEZONES = {"hk": "Asia/Hong_Kong", "us": "America/New_York"}
_RUN_DATE_PREFIX_RE = re.compile(r"^(\d{8})(?:$|[T_\-])")


def _market_local_date(timestamp_ms: int, market: str) -> str:
    tz_name = _MARKET_TIMEZONES.get(market.lower())
    if not tz_name:
        raise ValueError(f"unsupported wheel scan market: {market}")
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=ZoneInfo(tz_name)).date().isoformat()


def _parse_utc_timestamp_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def _extract_call_scan_snapshot_summary(
    snapshot: Mapping[str, Any],
    *,
    account: str,
    market: str,
) -> dict[str, Any] | None:
    sealed_ms = _parse_utc_timestamp_ms(snapshot.get("sealed_at_utc"))
    if sealed_ms is None:
        return None
    scopes: dict[str, dict[str, Any]] = {}
    for row in snapshot.get("scope_results") or []:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("direction") or "").strip().lower() != "call":
            continue
        sym = canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        scopes[sym] = {
            "status": str(row.get("status") or "").strip().lower(),
            "reason_code": str(row.get("reason_code") or "").strip() or None,
        }
    scanned_branches: dict[str, dict[str, Any]] = {}
    recommendations: list[dict[str, Any]] = []
    for batch in snapshot.get("batches") or []:
        if not isinstance(batch, Mapping):
            continue
        if str(batch.get("direction") or "call").strip().lower() != "call":
            continue
        branch_id = str(batch.get("wheel_branch_id") or "").strip()
        if not branch_id:
            continue
        sym = canonical_symbol(batch.get("symbol")) or str(batch.get("symbol") or "").strip().upper()
        scanned_branches[branch_id] = {
            "symbol": sym,
            "candidate_status": str(batch.get("candidate_status") or "").strip().lower() or None,
            "reason_code": str(batch.get("reason_code") or "").strip() or None,
            "candidate_evidence_reason": str(batch.get("candidate_evidence_reason") or "").strip() or None,
        }
        final = batch.get("final_candidate")
        if not isinstance(final, Mapping):
            continue
        expiration_ymd = str(final.get("expiration_ymd") or final.get("expiration") or "").strip()
        try:
            if len(expiration_ymd) != 10:
                continue
            date.fromisoformat(expiration_ymd)
            strike_dec = Decimal(str(final.get("strike")))
            if not strike_dec.is_finite() or strike_dec <= 0:
                continue
            mult_raw = final.get("multiplier")
            mult_float = float(mult_raw)
            mult_int = int(mult_float)
            if mult_int <= 0 or mult_float != mult_int:
                continue
            batch_granted = int(batch.get("granted_contracts") or 0)
            raw_final_granted = final.get("granted_contracts")
            final_granted = int(batch_granted if raw_final_granted is None else raw_final_granted)
            if batch_granted <= 0 or final_granted != batch_granted:
                continue
        except (TypeError, ValueError, InvalidOperation):
            continue
        cand_id = str(final.get("final_candidate_id") or final.get("candidate_id") or "").strip()
        final_sym = canonical_symbol(final.get("symbol") or sym) or sym
        if not cand_id or not final_sym:
            continue
        recommendations.append({
            "wheel_branch_id": branch_id,
            "stock_lot_id": str(batch.get("stock_lot_id") or final.get("stock_lot_id") or "").strip() or None,
            "symbol": final_sym,
            "expiration_ymd": expiration_ymd,
            "strike": str(strike_dec),
            "multiplier": mult_int,
            "candidate_id": cand_id,
            "granted_contracts": final_granted,
        })
    return {
        "run_id": str(snapshot.get("run_id") or "").strip(),
        "snapshot_hash": str(snapshot.get("snapshot_hash") or "").strip(),
        "sealed_at_utc": str(snapshot.get("sealed_at_utc") or "").strip(),
        "sealed_at_ms": sealed_ms,
        "sealed_local_date": _market_local_date(sealed_ms, market),
        "market": market,
        "account": account,
        "scopes": scopes,
        "scanned_branches": scanned_branches,
        "recommendations": recommendations,
    }


def load_wheel_scan_recommendation_evidence(
    *,
    runtime_root: Path,
    account: str,
    market: str,
    facts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Read-only discovery of same-trading-day latest valid Wheel Call scan snapshots."""
    acct = str(account or "").strip().lower()
    mkt = str(market or "").strip().lower()
    empty = {
        "schema_version": WHEEL_SCAN_RECOMMENDATION_EVIDENCE_SCHEMA,
        "account": acct,
        "market": mkt,
        "snapshots": [],
    }
    if not acct or mkt not in _MARKET_TIMEZONES:
        return empty
    queries: set[tuple[str, str, int]] = set()
    fill_times_ms: list[int] = []
    for fact in facts:
        if (
            fact.get("position_side") != "short"
            or int(fact.get("contracts_open") or 0) <= 0
        ):
            continue
        contract = fact.get("contract_key") or {}
        if str(contract.get("option_type") or "").strip().lower() != "call":
            continue
        sym = canonical_symbol(contract.get("underlying_symbol")) or str(contract.get("underlying_symbol") or "").strip().upper()
        if not sym or str(symbol_market(sym) or "").lower() != mkt:
            continue
        try:
            fill_ms = int(fact["event_time_ms"])
        except (KeyError, TypeError, ValueError):
            continue
        if fill_ms <= 0:
            continue
        queries.add((sym, _market_local_date(fill_ms, mkt), fill_ms))
        fill_times_ms.append(fill_ms)
    if not queries:
        return empty
    root = Path(runtime_root).resolve()
    runs_root = root / "output_runs"
    if runs_root.is_symlink() or not runs_root.is_dir():
        return empty
    target_dates = {item[1] for item in queries}
    target_symbols = {item[0] for item in queries}
    max_fill_ms = max(fill_times_ms)
    min_utc_date = datetime.fromtimestamp(min(fill_times_ms) / 1000, tz=timezone.utc).date() - timedelta(days=1)
    max_utc_date = datetime.fromtimestamp(max_fill_ms / 1000, tz=timezone.utc).date() + timedelta(days=1)

    candidates: list[tuple[int, str]] = []
    try:
        entries = list(os.scandir(runs_root))
    except OSError:
        return empty
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        run_id = entry.name
        prefix_match = _RUN_DATE_PREFIX_RE.match(run_id)
        if prefix_match is not None:
            try:
                run_date = datetime.strptime(prefix_match.group(1), "%Y%m%d").date()
                if run_date < min_utc_date or run_date > max_utc_date:
                    continue
            except ValueError:
                pass
        run_path = Path(entry.path)
        accounts_dir = run_path / "accounts"
        acct_dir = accounts_dir / acct
        state_dir = acct_dir / "state"
        snap_path = state_dir / WHEEL_CANDIDATE_SNAPSHOT_FILE
        if any(p.is_symlink() for p in (accounts_dir, acct_dir, state_dir, snap_path)):
            continue
        if not snap_path.is_file():
            continue
        try:
            header = json.loads(snap_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(header, Mapping):
            continue
        if (
            header.get("schema_version") != WHEEL_CANDIDATE_SNAPSHOT_SCHEMA
            or header.get("scan_mode") != "standard"
            or str(header.get("account") or "").strip().lower() != acct
            or str(header.get("market") or "").strip().lower() != mkt
        ):
            continue
        sealed_ms = _parse_utc_timestamp_ms(header.get("sealed_at_utc"))
        if sealed_ms is None or sealed_ms > max_fill_ms:
            continue
        sealed_local_date = _market_local_date(sealed_ms, mkt)
        if sealed_local_date not in target_dates:
            continue
        has_relevant_scope = any(
            isinstance(row, Mapping)
            and str(row.get("direction") or "").strip().lower() == "call"
            and (canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()) in target_symbols
            and str(row.get("status") or "").strip().lower() in {"completed", "not_applicable"}
            for row in header.get("scope_results") or []
        )
        if not has_relevant_scope:
            continue
        candidates.append((sealed_ms, run_id))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    unresolved = set(queries)
    snapshots: list[dict[str, Any]] = []
    for pre_sealed_ms, run_id in candidates:
        if not unresolved:
            break
        # Pre-check against remaining unresolved fill timestamps before heavy SHA-256 verification.
        if not any(pre_sealed_ms <= q[2] for q in unresolved):
            continue
        try:
            validated = load_wheel_candidate_snapshot(base=root, run_id=run_id, account=acct)
        except (WheelCandidateSnapshotError, OSError, ValueError):
            continue
        if (
            str(validated.get("market") or "").strip().lower() != mkt
            or str(validated.get("account") or "").strip().lower() != acct
            or validated.get("scan_mode") != "standard"
        ):
            continue
        summary = _extract_call_scan_snapshot_summary(validated, account=acct, market=mkt)
        if summary is None:
            continue
        # Note-2: compute coverable strictly from the validated snapshot to eliminate TOCTOU.
        valid_symbols = {
            sym for sym, scope in summary["scopes"].items()
            if scope.get("status") in {"completed", "not_applicable"}
        }
        coverable = {
            q for q in unresolved
            if q[0] in valid_symbols
            and q[1] == summary["sealed_local_date"]
            and summary["sealed_at_ms"] <= q[2]
        }
        if not coverable:
            continue
        snapshots.append(summary)
        unresolved -= coverable
    snapshots.sort(key=lambda row: (row["sealed_at_ms"], row["run_id"]), reverse=True)
    return {
        "schema_version": WHEEL_SCAN_RECOMMENDATION_EVIDENCE_SCHEMA,
        "account": acct,
        "market": mkt,
        "snapshots": snapshots,
    }


def wheel_scope_is_normal_skip(row: Mapping[str, Any]) -> bool:
    """Only explicit lifecycle/capacity skips are neutral to scan completeness."""
    if row.get("candidate_evidence_reason") in {"partial_data", "data_unavailable", "wheel_candidate_data_unavailable"}:
        return False
    return row.get("status", row.get("candidate_status")) == "not_applicable" and row.get("reason_code") in {
        "wheel_pending_decision", "wheel_disabled", "wheel_capacity_fully_committed_or_reserved",
        "wheel_call_open", "wheel_call_pending", "wheel_put_open", "wheel_put_pending",
        "share_capacity_insufficient",
    }


class WheelCandidateSnapshotError(RuntimeError):
    pass


def current_wheel_candidate_policy_hash(
    *, base: Path, run_id: str, account: str, config_path: Path,
    config: Mapping[str, Any], snapshot: Mapping[str, Any],
) -> str:
    """Compare current policy in the exact symbol scope of a sealed account run."""
    from src.application.account_config import build_account_runtime_config
    from src.application.config_sections import resolve_watchlist_config, set_watchlist_config
    from src.application.opening_candidate_snapshot import strategy_policy_hash

    current_hash = strategy_policy_hash(config)
    if current_hash == snapshot.get("strategy_policy_sha256"):
        return current_hash
    try:
        state_path = account_run_config_path(base=base, run_id=run_id, account=account)
        retained = load_published_account_run_config(
            base=base, run_id=run_id, account=account, state_path=state_path,
            account_config_sha256=snapshot.get("account_config_sha256"),
        )
        if strategy_policy_hash(retained) != snapshot.get("strategy_policy_sha256"):
            raise ValueError("snapshot policy does not match its account config")
        scope = resolve_watchlist_config(retained)
        current = build_account_runtime_config(
            base_cfg=dict(config), cfg_path=config_path, account=account,
            markets_to_run=list(dict.fromkeys(str(row.get("broker") or "") for row in scope)),
            symbols_arg=",".join(str(row.get("symbol") or "") for row in scope) if scope else None,
        )
        if not scope:
            set_watchlist_config(current, [])
        return strategy_policy_hash(current)
    except (AccountRunConfigError, ValueError):
        # Already known unequal: reject new intents in the writer, after its replay check.
        return current_hash


def _canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _scopes(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in rows:
        symbol = required_text(raw.get("symbol"), "Wheel scope symbol").upper()
        direction = required_text(raw.get("direction"), "Wheel scope direction").lower()
        if direction not in {"call", "put"}:
            raise CandidateSnapshotContractError("Wheel candidate scope direction is invalid")
        identity = (symbol, direction)
        if identity in seen:
            raise CandidateSnapshotContractError("Wheel candidate scope is duplicated")
        seen.add(identity)
        status = required_text(raw.get("status"), "Wheel scope status").lower()
        if status not in CANDIDATE_CAPTURE_STATUSES:
            raise CandidateSnapshotContractError("Wheel candidate scope status is invalid")
        candidate_count = int(raw.get("candidate_count") or 0)
        if candidate_count < 0 or (status != "completed" and candidate_count):
            raise CandidateSnapshotContractError("Wheel candidate scope count is invalid")
        detail = raw.get("reason_detail", raw.get("detail"))
        out.append(
            {
                "scope": "strategy",
                "symbol": symbol,
                "direction": direction,
                "strategy_mode": "wheel",
                "candidate_owner": "wheel",
                "status": status,
                "reason_code": str(raw.get("reason_code") or raw.get("reason") or "").strip() or None,
                **({"reason_detail": detail.strip()} if isinstance(detail, str) and detail.strip() else {}),
                "candidate_count": candidate_count,
                "quote_snapshot_id": str(raw.get("quote_snapshot_id") or "").strip() or None,
                "quote_receipt_relpath": str(raw.get("quote_receipt_relpath") or "").strip() or None,
                **required_data_coverage_fields(raw),
            }
        )
    return sorted(
        out,
        key=lambda row: (str(row["symbol"]), str(row.get("direction") or "call")),
    )


def _batches(
    rows: Iterable[Mapping[str, Any]],
    *,
    account: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(rows):
        try:
            row = normalize_json_value(dict(raw), field=f"batches[{index}]")
            branch_id = required_text(row.get("wheel_branch_id"), "wheel_branch_id")
            direction = required_text(row.get("direction"), "direction").lower()
            if direction not in {"call", "put"}:
                raise CandidateSnapshotContractError("Wheel candidate batch direction is invalid")
            generation_hash = row.get("batch_generation_hash") or row.get("branch_generation_hash")
            identity = (branch_id, direction)
            if identity in seen:
                raise CandidateSnapshotContractError("Wheel candidate batch is duplicated")
            seen.add(identity)
            if str(row.get("account") or account).strip().lower() != account:
                raise CandidateSnapshotContractError("Wheel candidate batch account mismatch")
            if "effective_policy" in row:
                from domain.domain.wheel.config import validate_wheel_policy_side
                if not isinstance(row["effective_policy"], dict):
                    raise CandidateSnapshotContractError("Wheel effective policy must be an object")
                try:
                    validate_wheel_policy_side(row["effective_policy"], "effective_policy")
                except (TypeError, ValueError) as exc:
                    raise CandidateSnapshotContractError("Wheel effective policy is invalid") from exc
            if "policy_rejections" in row:
                evidence = row["policy_rejections"]
                if not isinstance(evidence, list) or any(
                    not isinstance(item, dict) or type(item.get("stage")) is not int or item["stage"] not in (1, 2)
                    or not isinstance(item.get("rule"), str) or not item["rule"]
                    or "threshold" not in item or not isinstance(item.get("sample"), dict)
                    or not isinstance(item["sample"].get("contract_symbol"), str)
                    or type(item.get("contract_count")) is not int or item["contract_count"] <= 0
                    for item in evidence
                ):
                    raise CandidateSnapshotContractError("Wheel policy rejection evidence is invalid")
            if "candidate_diagnostics" in row:
                diagnostics = row["candidate_diagnostics"]
                if not isinstance(diagnostics, list) or any(
                    not isinstance(item, dict)
                    or item.get("outcome") not in {"unavailable", "ineligible"}
                    or not isinstance(item.get("reason_code"), str) or not item["reason_code"]
                    or not isinstance(item.get("expiration"), str)
                    or type(item.get("contract_count")) is not int or item["contract_count"] <= 0
                    for item in diagnostics
                ):
                    raise CandidateSnapshotContractError("Wheel candidate diagnostics are invalid")
            sha256_text(generation_hash, "batch_generation_hash")
            sha256_text(row.get("projection_hash"), "projection_hash")
            raw_candidates = row.get("raw_candidates") or []
            if not isinstance(raw_candidates, list):
                raise CandidateSnapshotContractError("Wheel raw_candidates must be a list")
            candidate_ids = [required_text(item.get("candidate_id"), "candidate_id") for item in raw_candidates]
            if len(candidate_ids) != len(set(candidate_ids)):
                raise CandidateSnapshotContractError("Wheel candidate identity is duplicated")
            final = row.get("final_candidate")
            granted = int(row.get("granted_contracts") or 0)
            if final is None:
                if granted != 0:
                    raise CandidateSnapshotContractError("Wheel grant requires final candidate")
            else:
                if not isinstance(final, Mapping) or not raw_candidates:
                    raise CandidateSnapshotContractError("Wheel final candidate is invalid")
                final_id = required_text(
                    final.get("final_candidate_id") or final.get("candidate_id"),
                    "final_candidate_id",
                )
                if final_id != candidate_ids[0] or granted <= 0 or int(final.get("granted_contracts") or 0) != granted:
                    raise CandidateSnapshotContractError("Wheel final candidate does not match allocation")
                if str(final.get("wheel_branch_id") or "").strip() != branch_id:
                    raise CandidateSnapshotContractError("Wheel final candidate branch mismatch")
                final_direction = str(final.get("direction") or direction).strip().lower()
                if final_direction != direction:
                    raise CandidateSnapshotContractError("Wheel final candidate direction mismatch")
                if direction == "put":
                    for field in (
                        "capacity_identity_hash",
                        "allocation_input_hash",
                    ):
                        sha256_text(final.get(field), field)
                    res_currency = required_text(
                        final.get("cash_reservation_currency"),
                        "cash_reservation_currency",
                    ).upper()
                    cand_currency = str(final.get("currency") or "").strip().upper()
                    if cand_currency and cand_currency != res_currency:
                        raise CandidateSnapshotContractError(
                            "Wheel Put cash reservation currency mismatch"
                        )
                    res_amount = round(float(final.get("cash_reservation_amount") or 0), 6)
                    if res_amount <= 0:
                        raise CandidateSnapshotContractError(
                            "Wheel Put cash reservation is invalid"
                        )
                    if final.get("strike") is not None:
                        strike_val = float(final.get("strike"))
                        mult_val = int(final.get("multiplier"))
                        if (
                            strike_val <= 0
                            or mult_val <= 0
                            or round(strike_val * mult_val * granted, 6) != res_amount
                        ):
                            raise CandidateSnapshotContractError(
                                "Wheel Put cash reservation does not match strike*multiplier*contracts"
                            )
                    if "allocation" in row:
                        alloc = row.get("allocation")
                        if not isinstance(alloc, Mapping):
                            raise CandidateSnapshotContractError(
                                "Wheel Put batch allocation is invalid"
                            )
                        if alloc.get("allocation_status") not in (None, "allocated"):
                            raise CandidateSnapshotContractError(
                                "Wheel Put batch allocation is not allocated"
                            )
                        if (
                            int(alloc.get("granted_contracts") or 0) != granted
                            or str(alloc.get("capacity_identity_hash") or "").strip()
                            != str(final.get("capacity_identity_hash") or "").strip()
                            or str(alloc.get("cash_reservation_currency") or "").strip().upper()
                            != res_currency
                            or round(float(alloc.get("cash_reservation_amount") or 0), 6) != res_amount
                        ):
                            raise CandidateSnapshotContractError(
                                "Wheel Put final candidate does not match batch allocation"
                            )
            out.append(row)
        except (TypeError, ValueError) as exc:
            if isinstance(exc, CandidateSnapshotContractError):
                raise
            raise CandidateSnapshotContractError(str(exc)) from exc
    return sorted(
        out,
        key=lambda row: (
            str(row.get("wheel_branch_id") or row.get("stock_lot_id") or ""),
            str(row.get("direction") or "call"),
        ),
    )


def _opening_status(scopes: list[Mapping[str, Any]], batches: list[Mapping[str, Any]],
                    *, status_policy_version: str | None = None) -> str:
    if not scopes:
        raise CandidateSnapshotContractError("Wheel candidate scopes are missing")
    if status_policy_version == WHEEL_STATUS_POLICY:
        active_scopes = []
        for scope in scopes:
            matching = [batch for batch in batches
                        if batch.get("symbol") == scope.get("symbol")
                        and batch.get("direction", "call") == scope.get("direction", "call")]
            normal_skip = scope.get("status") == "not_applicable" and (
                all(wheel_scope_is_normal_skip(batch) for batch in matching)
                if matching else wheel_scope_is_normal_skip(scope)
            )
            if not normal_skip:
                active_scopes.append(scope)
        if not active_scopes:
            return "not_applicable"
        scopes = active_scopes
        if any(scope.get("reason_code") == "partial_data" for scope in scopes):
            return "partial_data"
    states = {str(row.get("status") or "") for row in scopes}
    candidate_count = (
        sum(int(row.get("candidate_count") or 0) for row in scopes if row.get("status") == "completed")
        if status_policy_version == WHEEL_STATUS_POLICY
        else sum(len(row.get("raw_candidates") or []) for row in batches)
    )
    if states == {"completed"}:
        if any(row.get("reason_code") == "partial_data" for row in scopes):
            return "partial_data"
        return "candidates_found" if candidate_count else "no_candidate"
    if states == {"not_applicable"}:
        return "data_unavailable" if status_policy_version == WHEEL_STATUS_POLICY else "not_applicable"
    if "completed" in states or "not_applicable" in states:
        return "partial_data"
    return "data_unavailable"


def _allocations(rows: Any) -> list[dict[str, Any]]:
    normalized = normalize_json_value(rows or [], field="capacity_allocations")
    if not isinstance(normalized, list) or any(
        not isinstance(row, Mapping) for row in normalized
    ):
        raise CandidateSnapshotContractError("Wheel capacity allocations are invalid")
    allocations = [dict(row) for row in normalized]
    seen: set[tuple[str, str]] = set()
    for row in allocations:
        if str(row.get("strategy_family") or "").strip().lower() != "wheel":
            continue
        direction = required_text(row.get("direction"), "allocation direction").lower()
        if direction not in {"call", "put"}:
            raise CandidateSnapshotContractError("Wheel allocation direction is invalid")
        branch_id = required_text(row.get("wheel_branch_id"), "wheel_branch_id")
        identity = (branch_id, direction)
        if identity in seen:
            raise CandidateSnapshotContractError("Wheel capacity allocation is duplicated")
        seen.add(identity)
        if direction == "put":
            sha256_text(row.get("capacity_identity_hash"), "capacity_identity_hash")
            sha256_text(row.get("allocation_input_hash"), "allocation_input_hash")
    return sorted(
        allocations,
        key=lambda row: (
            str(row.get("wheel_branch_id") or row.get("stock_lot_id") or ""),
            str(row.get("direction") or "call"),
            str(row.get("claim_id") or ""),
        ),
    )


def _ordinary_put_claims(rows: Any, *, account: str) -> list[dict[str, Any]]:
    if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Iterable):
        raise CandidateSnapshotContractError("Wheel ordinary_put_claims must be a list")
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping):
            raise CandidateSnapshotContractError(
                "Wheel ordinary_put_claims entry must be an object"
            )
        normalized.append(
            normalize_json_value(
                dict(raw),
                field=f"ordinary_put_claims[{index}]",
            )
        )
    try:
        return validate_ordinary_put_claims(normalized, account=account)
    except ValueError as exc:
        raise CandidateSnapshotContractError(str(exc)) from exc


def _requires_ordinary_put_claims(
    batches: Sequence[Mapping[str, Any]],
    allocations: Sequence[Mapping[str, Any]],
) -> bool:
    if any(
        str(row.get("direction") or "call").strip().lower() == "put"
        and row.get("final_candidate") is not None
        for row in batches
    ):
        return True
    return any(
        str(row.get("strategy_family") or "").strip().lower() == "wheel"
        and str(row.get("direction") or "call").strip().lower() == "put"
        and int(row.get("granted_contracts") or 0) > 0
        for row in allocations
    )


def _validate_put_batch_allocations(
    batches: Sequence[Mapping[str, Any]],
    allocations: Sequence[Mapping[str, Any]],
) -> None:
    put_allocs = {
        str(row.get("wheel_branch_id") or "").strip(): row
        for row in allocations
        if str(row.get("strategy_family") or "").strip().lower() == "wheel"
        and str(row.get("direction") or "call").strip().lower() == "put"
    }
    for batch in batches:
        if str(batch.get("direction") or "call").strip().lower() != "put":
            continue
        final = batch.get("final_candidate")
        if final is None:
            continue
        branch_id = str(batch.get("wheel_branch_id") or "").strip()
        alloc = put_allocs.get(branch_id)
        if alloc is None:
            raise CandidateSnapshotContractError(
                "Wheel Put final candidate requires matching capacity_allocations entry"
            )
        if alloc.get("allocation_status") not in (None, "allocated"):
            raise CandidateSnapshotContractError(
                "Wheel Put capacity allocation is not allocated"
            )
        granted = int(batch.get("granted_contracts") or 0)
        res_currency = str(final.get("cash_reservation_currency") or "").strip().upper()
        res_amount = round(float(final.get("cash_reservation_amount") or 0), 6)
        if (
            int(alloc.get("granted_contracts") or 0) != granted
            or str(alloc.get("capacity_identity_hash") or "").strip()
            != str(final.get("capacity_identity_hash") or "").strip()
            or str(alloc.get("cash_reservation_currency") or "").strip().upper() != res_currency
            or round(float(alloc.get("cash_reservation_amount") or 0), 6) != res_amount
        ):
            raise CandidateSnapshotContractError(
                "Wheel Put final candidate does not match capacity_allocations"
            )


def validate_wheel_candidate_snapshot(
    payload: Mapping[str, Any],
    *,
    expected_run_id: str,
    expected_account: str,
    verify_dependency_root: Path | None = None,
) -> None:
    try:
        item = normalize_json_value(dict(payload or {}), field="wheel_snapshot")
        schema_version = str(item.get("schema_version") or "")
        if schema_version != WHEEL_CANDIDATE_SNAPSHOT_SCHEMA:
            raise WheelCandidateSnapshotError("Wheel candidate snapshot schema mismatch")
        if item.get("run_id") != expected_run_id or item.get("account") != expected_account:
            raise WheelCandidateSnapshotError("Wheel candidate snapshot identity mismatch")
        if item.get("candidate_owner") != "wheel":
            raise WheelCandidateSnapshotError("Wheel candidate snapshot owner mismatch")
        mode_fields = validate_candidate_run_mode(item)
        if mode_fields["scan_mode"] != "standard":
            raise WheelCandidateSnapshotError("Wheel is unavailable in experience mode")
        for field in ("account_config_sha256", "strategy_policy_sha256", "required_data_manifest_sha256", "snapshot_hash", "content_sha256"):
            sha256_text(item.get(field), field)
        content = {key: value for key, value in item.items() if key != "content_sha256"}
        if canonical_sha256(content) != item["content_sha256"]:
            raise WheelCandidateSnapshotError("Wheel candidate snapshot content hash mismatch")
        utc_timestamp(item.get("sealed_at_utc"))
        required_text(item.get("market"), "market")
        dependencies = normalize_dependencies(item.get("dependencies") or [], verify_root=verify_dependency_root)
        if dependency_hash(dependencies, "required_data") != item["required_data_manifest_sha256"]:
            raise WheelCandidateSnapshotError("Wheel required-data dependency hash mismatch")
        scopes = _scopes(item.get("scope_results") or [])
        batches = _batches(item.get("batches") or [], account=expected_account)
        allocations = _allocations(item.get("capacity_allocations") or [])
        _validate_put_batch_allocations(batches, allocations)
        has_ordinary_put_claims = "ordinary_put_claims" in item
        ordinary_put_claims: list[dict[str, Any]] | None = None
        if has_ordinary_put_claims:
            raw_claims = item["ordinary_put_claims"]
            if not isinstance(raw_claims, list):
                raise WheelCandidateSnapshotError("Wheel ordinary_put_claims must be a list")
            ordinary_put_claims = _ordinary_put_claims(
                raw_claims,
                account=expected_account,
            )
            if raw_claims != ordinary_put_claims:
                raise WheelCandidateSnapshotError(
                    "Wheel ordinary_put_claims must be canonical"
                )
        status_policy = item.get("status_policy_version")
        if status_policy not in (None, WHEEL_STATUS_POLICY):
            raise WheelCandidateSnapshotError("Wheel status policy version mismatch")
        if item.get("opening_status") != _opening_status(scopes, batches, status_policy_version=status_policy):
            raise WheelCandidateSnapshotError("Wheel candidate snapshot terminal status mismatch")
        binding = {
            "run_id": item["run_id"],
            "account": item["account"],
            "account_config_sha256": item["account_config_sha256"],
            "strategy_policy_sha256": item["strategy_policy_sha256"],
            "required_data_manifest_sha256": item["required_data_manifest_sha256"],
            "scope_results": scopes,
            "batches": batches,
            "capacity_allocations": allocations,
            **(
                {"ordinary_put_claims": ordinary_put_claims}
                if has_ordinary_put_claims
                else {}
            ),
        }
        if canonical_sha256(binding) != item["snapshot_hash"]:
            raise WheelCandidateSnapshotError("Wheel candidate snapshot input hash mismatch")
    except CandidateSnapshotContractError as exc:
        raise WheelCandidateSnapshotError(str(exc)) from exc


def seal_wheel_candidate_snapshot(
    *,
    base: Path,
    run_id: str,
    account: str,
    market: str,
    account_config_sha256: str,
    strategy_policy_sha256: str,
    dependencies: Iterable[Mapping[str, Any]],
    scope_results: Iterable[Mapping[str, Any]],
    batches: Iterable[Mapping[str, Any]],
    capacity_allocations: Iterable[Mapping[str, Any]] = (),
    ordinary_put_claims: Iterable[Mapping[str, Any]] | None = None,
    run_mode: Mapping[str, Any],
    sealed_at: datetime | str | None = None,
) -> dict[str, Any]:
    try:
        run = required_text(run_id, "run_id")
        acct = required_text(account, "account").lower()
        market_value = required_text(market, "market").lower()
        config_hash = sha256_text(account_config_sha256, "account_config_sha256")
        policy_hash = sha256_text(strategy_policy_sha256, "strategy_policy_sha256")
        mode_fields = validate_candidate_run_mode(run_mode)
        if mode_fields["scan_mode"] != "standard":
            raise WheelCandidateSnapshotError("Wheel is unavailable in experience mode")
        dependency_rows = normalize_dependencies(dependencies)
        scopes = _scopes(scope_results)
        batch_rows = _batches(batches, account=acct)
        allocation_rows = _allocations([dict(row) for row in capacity_allocations])
        _validate_put_batch_allocations(batch_rows, allocation_rows)
        if ordinary_put_claims is None:
            if _requires_ordinary_put_claims(batch_rows, allocation_rows):
                raise WheelCandidateSnapshotError(
                    "Wheel Put final candidate requires explicit ordinary_put_claims"
                )
            ordinary_claim_rows: list[dict[str, Any]] | None = None
        else:
            ordinary_claim_rows = _ordinary_put_claims(
                ordinary_put_claims,
                account=acct,
            )
        seal_time = utc_timestamp(sealed_at or datetime.now(timezone.utc))
    except CandidateSnapshotContractError as exc:
        raise WheelCandidateSnapshotError(str(exc)) from exc
    required_data_hash = dependency_hash(dependency_rows, "required_data")
    binding = {
        "run_id": run,
        "account": acct,
        "account_config_sha256": config_hash,
        "strategy_policy_sha256": policy_hash,
        "required_data_manifest_sha256": required_data_hash,
        "scope_results": scopes,
        "batches": batch_rows,
        "capacity_allocations": allocation_rows,
        **(
            {"ordinary_put_claims": ordinary_claim_rows}
            if ordinary_claim_rows is not None
            else {}
        ),
    }
    payload = {
        "schema_version": WHEEL_CANDIDATE_SNAPSHOT_SCHEMA,
        "run_id": run,
        "account": acct,
        "market": market_value,
        "candidate_owner": "wheel",
        "account_config_sha256": config_hash,
        "strategy_policy_sha256": policy_hash,
        "required_data_manifest_sha256": required_data_hash,
        "dependencies": dependency_rows,
        "sealed_at_utc": seal_time,
        "status_policy_version": WHEEL_STATUS_POLICY,
        "opening_status": _opening_status(scopes, batch_rows, status_policy_version=WHEEL_STATUS_POLICY),
        "scope_results": scopes,
        "batches": batch_rows,
        "capacity_allocations": allocation_rows,
        **(
            {"ordinary_put_claims": ordinary_claim_rows}
            if ordinary_claim_rows is not None
            else {}
        ),
        "snapshot_hash": canonical_sha256(binding),
        **mode_fields,
    }
    payload["content_sha256"] = canonical_sha256(payload)
    validate_wheel_candidate_snapshot(payload, expected_run_id=run, expected_account=acct)
    state_dir = Path(base).resolve() / "output_runs" / run / "accounts" / acct / "state"
    try:
        assert_current_candidate_artifact_boundary(
            account_dir=state_dir.parent,
            target=state_dir / WHEEL_CANDIDATE_SNAPSHOT_FILE,
        )
    except CandidateSnapshotContractError as exc:
        raise WheelCandidateSnapshotError(str(exc)) from exc
    if any(
        (state_dir / name).exists() or (state_dir / name).is_symlink()
        for name in (WHEEL_CANDIDATE_SNAPSHOT_FILE_V1, WHEEL_CANDIDATE_SNAPSHOT_FILE_V2)
    ):
        raise WheelCandidateSnapshotError("artifact_version_mismatch")
    try:
        write_account_run_state_bytes_once_safely(
            base=Path(base), run_id=run, account=acct, name=WHEEL_CANDIDATE_SNAPSHOT_FILE, payload=_canonical_bytes(payload)
        )
    except AccountRunConfigError as exc:
        raise WheelCandidateSnapshotError("terminal Wheel candidate snapshot conflicts") from exc
    adopted = load_wheel_candidate_snapshot(base=base, run_id=run, account=acct)
    if adopted != payload:
        raise WheelCandidateSnapshotError("Wheel candidate snapshot adoption mismatch")
    return adopted


def load_wheel_candidate_snapshot(*, base: Path, run_id: str, account: str) -> dict[str, Any]:
    try:
        run = required_text(run_id, "run_id")
        acct = required_text(account, "account").lower()
        state_dir = Path(base).resolve() / "output_runs" / run / "accounts" / acct / "state"
        if any(
            (state_dir / name).exists() or (state_dir / name).is_symlink()
            for name in (WHEEL_CANDIDATE_SNAPSHOT_FILE_V1, WHEEL_CANDIDATE_SNAPSHOT_FILE_V2)
        ):
            raise WheelCandidateSnapshotError("artifact_version_mismatch")
        payload = json.loads(
            read_account_run_state_bytes_safely(
                base=Path(base),
                run_id=run,
                account=acct,
                name=WHEEL_CANDIDATE_SNAPSHOT_FILE,
            ).decode()
        )
    except WheelCandidateSnapshotError:
        raise
    except Exception as exc:
        raise WheelCandidateSnapshotError("Wheel candidate snapshot is unavailable") from exc
    if not isinstance(payload, dict):
        raise WheelCandidateSnapshotError("Wheel candidate snapshot must be an object")
    validate_wheel_candidate_snapshot(
        payload,
        expected_run_id=run,
        expected_account=acct,
        verify_dependency_root=Path(base).resolve(),
    )
    return payload


def load_wheel_candidate_cash_fact(*, base: Path, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Read the preview's hash-bound portfolio without fetching replacement cash."""
    from hashlib import sha256
    from src.application.prepared_portfolio_context import PreparedPortfolioContextError, load_prepared_portfolio_context
    from src.application.portfolio_context_service import cash_snapshot_evidence

    from src.application.prepared_option_positions_context import (
        PREPARED_OPTION_POSITIONS_MANIFEST_NAME, PreparedOptionPositionsContextError,
        load_prepared_option_positions_context,
    )

    try:
        run, account = str(snapshot["run_id"]), str(snapshot["account"])
        dependencies = normalize_dependencies(snapshot.get("dependencies") or [], verify_root=base)
        dependency = next(row for row in dependencies if row["kind"] == "portfolio")
        state_path = account_run_config_path(base=base, run_id=run, account=account)
        config = load_published_account_run_config(
            base=base, run_id=run, account=account, state_path=state_path,
            account_config_sha256=snapshot["account_config_sha256"],
        )
        def read_dependency(row):
            relpath = row.get("relpath")
            if not relpath:
                raise WheelCandidateSnapshotError("dependency path missing; repreview required")
            path = (base / relpath).resolve()
            if path.parent != state_path.parent.resolve():
                raise WheelCandidateSnapshotError("dependency run/account mismatch")
            raw = read_account_run_state_bytes_safely(base=base, run_id=run, account=account, name=path.name)
            if sha256(raw).hexdigest() != row["sha256"]:
                raise WheelCandidateSnapshotError("dependency hash changed")
            return path, raw

        path, raw = read_dependency(dependency)
        if path.name == "prepared_portfolio_context.v1.json":
            portfolio = load_prepared_portfolio_context(
                manifest_path=path, expected_base=base, expected_run_id=run, expected_account=account,
                expected_account_config_sha256=snapshot["account_config_sha256"],
                expected_manifest_sha256=dependency["sha256"], expected_runtime_config=config,
            )
        elif path.name == "portfolio_context.json":
            portfolio = json.loads(raw)
        else:
            raise WheelCandidateSnapshotError("portfolio dependency artifact invalid")
        if not isinstance(portfolio, Mapping):
            raise WheelCandidateSnapshotError("portfolio dependency unavailable")
        # The preview cash allocation used the ledger context's frozen FX.
        ledger_dependency = next(row for row in dependencies if row["kind"] == "ledger")
        ledger_path, ledger_raw = read_dependency(ledger_dependency)
        if ledger_path.name == PREPARED_OPTION_POSITIONS_MANIFEST_NAME:
            options = load_prepared_option_positions_context(
                manifest_path=ledger_path, expected_base=base, expected_run_id=run, expected_account=account,
                expected_account_config_sha256=snapshot["account_config_sha256"],
                expected_manifest_sha256=ledger_dependency["sha256"], expected_runtime_config=config,
            )
        elif ledger_path.name == "option_positions_context.json":
            options = json.loads(ledger_raw)
        else:
            raise WheelCandidateSnapshotError("ledger dependency artifact invalid")
        if not isinstance(options, Mapping):
            raise WheelCandidateSnapshotError("ledger dependency unavailable")
        return {
            "withdrawal_runtime_root": str(base.resolve()),
            "cash_evidence": cash_snapshot_evidence(portfolio),
            "cash_snapshot": portfolio.get("cash_snapshot"),
            "cash_authority": portfolio.get("capacity_authority"),
            "cash_authority_hash": portfolio.get("capacity_identity_hash"),
            "cash_by_currency": portfolio.get("cash_by_currency"),
            "source_observed_at": portfolio.get("cash_source_observed_at"),
            "fx_snapshot": options.get("exchange_rates") or {},
        }

    except (OSError, ValueError, AccountRunConfigError, WheelCandidateSnapshotError,
            PreparedPortfolioContextError, PreparedOptionPositionsContextError) as exc:
        # The writer reads durable request receipts before checking new intent evidence.
        # Missing/changed preview evidence must fail new intents without blocking replay.
        return {"cash_evidence_error": str(exc)}


__all__ = [
    "WHEEL_CANDIDATE_SNAPSHOT_FILE",
    "WHEEL_CANDIDATE_SNAPSHOT_FILE_V1",
    "WHEEL_CANDIDATE_SNAPSHOT_FILE_V2",
    "WHEEL_CANDIDATE_SNAPSHOT_FILE_V3",
    "WHEEL_CANDIDATE_SNAPSHOT_SCHEMA",
    "WHEEL_CANDIDATE_SNAPSHOT_SCHEMA_V2",
    "WHEEL_CANDIDATE_SNAPSHOT_SCHEMA_V3",
    "WHEEL_SCAN_RECOMMENDATION_EVIDENCE_SCHEMA",
    "WheelCandidateSnapshotError",
    "current_wheel_candidate_policy_hash",
    "load_wheel_candidate_snapshot",
    "load_wheel_candidate_cash_fact",
    "load_wheel_scan_recommendation_evidence",
    "seal_wheel_candidate_snapshot",
    "validate_wheel_candidate_snapshot",
]
