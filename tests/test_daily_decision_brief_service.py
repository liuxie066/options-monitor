from __future__ import annotations

from tests.candidate_snapshot_test_support import snapshot_dependency_rows as _fixture_dependencies

from cash_evidence_helpers import cash_portfolio

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from domain.domain.engine import (
    EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
    EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
    STAGE_INPUT_NORMALIZATION,
    build_candidate_decision,
)
from src.application.multi_tick.misc import AccountResult
from src.application.close_advice_report_manifest import (
    publish_close_advice_report_manifest,
)
from src.application.opening_candidate_snapshot import (
    ranked_opening_candidates,
    seal_opening_candidate_snapshot,
)


def _account_dir(base: Path, run_id: str = "run-1", account: str = "lx") -> Path:
    path = base / "output_runs" / run_id / "accounts" / account
    path.mkdir(parents=True, exist_ok=True)
    state_dir = path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "portfolio_context.json").write_text(
        json.dumps(
            cash_portfolio({
                "as_of_utc": "2026-07-17T13:59:00+00:00",
                "cash_by_currency": {"HKD": 480_000, "USD": 18_000},
            })
        ),
        encoding="utf-8",
    )
    (state_dir / "option_positions_context.json").write_text(
        json.dumps(
            {
                "as_of_utc": "2026-07-17T13:59:30+00:00",
                "decision_snapshot_status": "trusted",
                "cash_secured_total_by_ccy": {"HKD": 255_000, "USD": 3_000},
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_total_cny": 250_500.0,
                "exchange_rates": {
                    "rates": {"USDCNY": 7.0, "HKDCNY": 0.9},
                    "timestamp": "2026-07-17T13:59:30+00:00",
                },
                "filters": {"account": account},
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_close_report(
    account_dir: Path,
    rows: list[dict[str, Any]],
    *,
    run_id: str = "run-1",
    market: str = "US",
) -> None:
    snapshot_sha256 = "a" * 64
    plan_sha256 = "b" * 64
    sealed_rows: list[dict[str, Any]] = []
    for source_row in rows:
        row = dict(source_row)
        row.setdefault("quote_mode", "frozen_snapshot")
        row.setdefault(
            "required_data_snapshot_manifest_sha256",
            snapshot_sha256,
        )
        row.setdefault(
            "close_advice_required_data_plan_sha256",
            plan_sha256,
        )
        sealed_rows.append(row)
    csv_path = account_dir / "close_advice.csv"
    text_path = account_dir / "close_advice.txt"
    if sealed_rows:
        pd.DataFrame(sealed_rows).to_csv(csv_path, index=False)
    else:
        csv_path.write_text("", encoding="utf-8")
    text_path.write_text("", encoding="utf-8")
    context_path = account_dir / "state" / "option_positions_context.json"
    context = json.loads(context_path.read_text(encoding="utf-8"))
    publish_close_advice_report_manifest(
        csv_path=csv_path,
        text_path=text_path,
        context_path=context_path,
        context=context,
        rows=sealed_rows,
        markets_to_run=[market],
        run_id=run_id,
        quote_mode="frozen_snapshot",
        required_data_snapshot_manifest_sha256=snapshot_sha256,
        close_advice_required_data_plan_sha256=plan_sha256,
    )


def _config(*, timezone_name: str = "America/New_York") -> dict:
    return {
        "close_advice": {"enabled": True},
        "schedule": {
            "timezone": timezone_name,
            "run_window": {"start": "09:30", "end": "16:00", "breaks": []},
        },
        "notifications": {"daily_brief": {"max_candidates_per_strategy": 3}},
    }


def _live_window_config(now_utc: datetime) -> dict:
    offset_hours = 12 - now_utc.hour
    if offset_hours > 0:
        timezone_name = f"Etc/GMT-{offset_hours}"
    elif offset_hours < 0:
        timezone_name = f"Etc/GMT+{abs(offset_hours)}"
    else:
        timezone_name = "Etc/GMT"
    return _config(timezone_name=timezone_name)


def _result(*, ran_scan: bool = True, reason: str = "ok") -> AccountResult:
    return AccountResult("lx", ran_scan, True, reason, "legacy markdown must not be parsed")


def test_brief_omits_retired_ai_decision_advice_section(tmp_path: Path) -> None:
    brief = _assemble(tmp_path)
    assert "ai_decision_advice" not in brief
    assert "ai_decision_advice_evidence_index" not in brief


def test_current_wheel_snapshot_maps_put_branch_identity(monkeypatch) -> None:
    from src.application import daily_decision_brief_service as service

    monkeypatch.setattr(
        service,
        "validate_wheel_candidate_snapshot",
        lambda *_args, **_kwargs: None,
    )
    artifacts: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    batches, candidates, available = service._load_wheel_snapshot_family(
        run_id="run-1",
        account="lx",
        market="US",
        source_artifacts=artifacts,
        data_gaps=gaps,
        snapshot={
            "schema_version": "wheel_candidate_snapshot.v3",
            "snapshot_hash": "a" * 64,
            "content_sha256": "b" * 64,
            "batches": [
                {
                    "wheel_branch_id": "put-branch-1",
                    "direction": "put",
                    "symbol": "NVDA",
                    "remaining_contracts": 1,
                    "principal_anchor": 10_500,
                    "currency": "USD",
                    "phase": "ready",
                    "granted_contracts": 1,
                    "final_candidate": {
                        "candidate_id": "put-1",
                        "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
                        "expiration": "2026-08-21",
                        "strike": 100,
                        "candidate_put_net_premium": 185,
                        "replenishment_cash_remainder": 684,
                    },
                }
            ],
        },
    )

    assert available is True
    assert gaps == []
    assert batches[0]["wheel_branch_id"] == "put-branch-1"
    assert batches[0]["direction"] == "put"
    assert candidates[0]["position_lot_id"] == ""
    assert candidates[0]["wheel_branch_id"] == "put-branch-1"
    assert candidates[0]["_source_path"] == "state/wheel_candidate_snapshot.v3.json"
    assert artifacts[0]["path"] == "state/wheel_candidate_snapshot.v3.json"


def test_brief_uses_explicit_candidate_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.application import daily_decision_brief_service as service

    account_dir = _write_labeled_put_candidates(tmp_path)
    _materialize_opening_snapshot_fixture(tmp_path, market="US")
    _materialize_candidate_bundle_fixture(tmp_path)
    snapshot = json.loads(
        (account_dir / "state" / "opening_candidate_snapshot.json").read_text(
            encoding="utf-8"
        )
    )
    bundle_loads: list[dict[str, Any]] = []
    original_load_bundle = service.load_candidate_snapshot_bundle

    def load_bundle(**kwargs):
        bundle_loads.append(dict(kwargs))
        return original_load_bundle(**kwargs)

    monkeypatch.setattr(service, "load_candidate_snapshot_bundle", load_bundle)

    brief = service.assemble_daily_decision_brief(
        base=tmp_path,
        run_id="run-1",
        account="lx",
        market="US",
        scheduler_decision={"in_run_window": True},
        account_result=_result(),
        pipeline_succeeded=True,
        config=_config(),
        now_utc=datetime(2026, 7, 17, 14, 0, tzinfo=timezone.utc),
        opening_candidate_snapshot=snapshot,
    )

    assert brief["candidates"]["sell_put"]
    assert len(bundle_loads) == 1
    assert "ai_decision_advice" not in brief
    assert "ai_decision_advice_evidence_index" not in brief


def _assemble(
    base: Path,
    *,
    market: str = "US",
    result: AccountResult | None = None,
    pipeline_succeeded: bool = True,
    config: dict | None = None,
    now_utc: datetime | None = None,
):
    from src.application.daily_decision_brief_service import assemble_daily_decision_brief

    _materialize_opening_snapshot_fixture(base, market=market)
    _materialize_combo_snapshot_fixture(base, market=market)
    _materialize_candidate_bundle_fixture(base)
    return assemble_daily_decision_brief(
        base=base,
        run_id="run-1",
        account="lx",
        market=market,
        scheduler_decision={"in_run_window": True},
        account_result=result or _result(),
        pipeline_succeeded=pipeline_succeeded,
        config=config or _config(timezone_name="Asia/Hong_Kong" if market == "HK" else "America/New_York"),
        now_utc=now_utc
        or datetime(2026, 7, 17, 14, 0, tzinfo=timezone.utc),
    )


def _fixture_symbol_from_path(path: Path, marker: str) -> str:
    return path.name.split(marker, 1)[0].upper()


def _materialize_opening_snapshot_fixture(base: Path, *, market: str) -> None:
    """Translate legacy test setup into the current sealed-source contract.

    Individual scenarios below still use compact CSV setup as fixture syntax;
    production code never reads those files as opening-candidate authority.
    """

    account_dir = base / "output_runs" / "run-1" / "accounts" / "lx"
    if not account_dir.is_dir():
        return
    if (
        account_dir / "state" / "candidate_snapshot_manifest.v4.json"
    ).is_file():
        return
    path_groups = {
        "put": sorted(account_dir.glob("*_sell_put_candidates_labeled.csv")),
        "call": sorted(account_dir.glob("*_sell_call_candidates.csv")),
    }
    if not any(path_groups.values()):
        return

    rows_by_mode: dict[str, list[dict]] = {"put": [], "call": []}
    scopes_by_mode: dict[str, dict[str, dict[str, Any]]] = {
        "put": {},
        "call": {},
    }
    markers = {
        "put": "_sell_put_candidates_labeled.csv",
        "call": "_sell_call_candidates.csv",
    }
    for mode, paths in path_groups.items():
        for path in paths:
            path_symbol = _fixture_symbol_from_path(path, markers[mode])
            scope = {
                "scope": "strategy",
                "symbol": path_symbol,
                "strategy_mode": mode,
                "status": "completed",
                "reason_code": None,
                "quote_snapshot_id": None,
                "quote_receipt_relpath": None,
            }
            try:
                raw = path.read_bytes()
                if raw in {b"\n", b"\r\n"}:
                    frame = pd.DataFrame()
                else:
                    frame = pd.read_csv(path)
            except Exception:
                scope["status"] = "unavailable"
                scope["reason_code"] = "candidate_fixture_parse_failed"
                scopes_by_mode[mode][path_symbol] = scope
                continue
            frame_rows = json.loads(frame.to_json(orient="records"))
            for item in frame_rows:
                row = dict(item)
                raw_events = row.get("earnings_events")
                if isinstance(raw_events, str):
                    try:
                        parsed_events = json.loads(raw_events)
                    except json.JSONDecodeError:
                        parsed_events = []
                    row["earnings_events"] = (
                        parsed_events
                        if isinstance(parsed_events, list)
                        else []
                    )
                rows_by_mode[mode].append(row)
                row_symbol = str(row.get("symbol") or path_symbol).upper()
                scopes_by_mode[mode].setdefault(
                    row_symbol,
                    {
                        **scope,
                        "symbol": row_symbol,
                    },
                )
            if not frame_rows:
                scopes_by_mode[mode].setdefault(path_symbol, scope)

    market_norm = market.upper()
    for mode in scopes_by_mode:
        scopes_by_mode[mode] = {
            symbol: scope
            for symbol, scope in scopes_by_mode[mode].items()
            if ("HK" if symbol.endswith(".HK") else "US") == market_norm
        }
    for mode, rows in rows_by_mode.items():
        deduped: dict[tuple[str, str, str, str], dict] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "").upper()
            row_market = "HK" if symbol.endswith(".HK") else "US"
            if row_market != market_norm:
                continue
            identity = (
                symbol,
                str(row.get("contract_symbol") or row.get("code") or ""),
                str(row.get("expiration") or ""),
                str(row.get("strike") or ""),
            )
            deduped.setdefault(identity, row)
        rows_by_mode[mode] = list(deduped.values())

    for mode, scopes in scopes_by_mode.items():
        family = "sell_put" if mode == "put" else "covered_call"
        for scope in scopes.values():
            from src.application.strategy_scan_status import strategy_status_path

            status_path = strategy_status_path(
                report_dir=account_dir,
                symbol=str(scope["symbol"]),
                strategy_family=family,
            )
            try:
                status_payload = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if (
                status_payload.get("run_id") == "run-1"
                and status_payload.get("account") == "lx"
                and status_payload.get("strategy_family") == family
            ):
                scope["status"] = status_payload.get("status")
                scope["reason_code"] = (
                    status_payload.get("reason_code")
                    or status_payload.get("reason")
                )
                scope["quote_snapshot_id"] = status_payload.get("snapshot_id")
                scope["quote_receipt_relpath"] = status_payload.get("receipt_relpath")

    observed_modes = [
        mode for mode in ("put", "call") if scopes_by_mode[mode]
    ]
    scan_statuses: list[dict[str, Any]] = []
    candidate_evaluations: dict[str, list[dict[str, Any]]] = {
        mode: [] for mode in observed_modes
    }
    for mode in observed_modes:
        scan_statuses.extend(
            {
                "symbol": scope["symbol"],
                "strategy_mode": mode,
                "status": scope["status"],
                "reason": scope.get("reason_code"),
                "quote_snapshot_id": scope.get("quote_snapshot_id"),
                "quote_receipt_relpath": scope.get("quote_receipt_relpath"),
            }
            for scope in scopes_by_mode[mode].values()
        )
        for facts in rows_by_mode[mode]:
            candidate_evaluations[mode].append(
                {
                    "normalized_input": facts,
                    "opening_decision": build_candidate_decision(
                        mode=mode,
                        symbol=str(facts.get("symbol") or ""),
                        contract_symbol=str(facts.get("contract_symbol") or ""),
                        accepted=True,
                        normalized_input=facts,
                    ),
                }
            )

    seal_opening_candidate_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market=market_norm,
        physical_account={
            "status": "available",
            "logical_account": "lx",
            "futu_account_id": "12345",
            "trd_env": "REAL",
            "market": market_norm,
            "source": "opend",
        },
        account_config_sha256="f" * 64,
        strategy_policy_sha256="1" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=scan_statuses,
        final_candidates={
            mode: rows_by_mode[mode] for mode in observed_modes
        },
        candidate_evaluations=candidate_evaluations,
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )


def _materialize_combo_snapshot_fixture(base: Path, *, market: str) -> None:
    """Translate legacy Combo CSV setup into a historical Combo snapshot fixture."""

    from tests.candidate_snapshot_test_support import (
        write_historical_combo_yield_snapshot,
    )

    account_dir = base / "output_runs" / "run-1" / "accounts" / "lx"
    if not account_dir.is_dir():
        return
    combo_paths = sorted(account_dir.glob("*_combo_yield_candidates.csv"))
    if not combo_paths:
        return
    snapshot_path = account_dir / "state" / "combo_yield_candidate_snapshot.json"
    if snapshot_path.is_file():
        return
    pairs: list[dict[str, Any]] = []
    scope_symbols: set[str] = set()
    for path in combo_paths:
        scope_symbols.add(
            _fixture_symbol_from_path(path, "_combo_yield_candidates.csv")
        )
        try:
            raw = path.read_bytes()
            if raw in {b"\n", b"\r\n"}:
                frame = pd.DataFrame()
            else:
                frame = pd.read_csv(path)
        except Exception:
            continue
        for item in json.loads(frame.to_json(orient="records")):
            row = dict(item)
            symbol = str(row.get("symbol") or "").upper()
            row_market = "HK" if symbol.endswith(".HK") else "US"
            if row_market != market.upper():
                continue
            scope_symbols.add(symbol)
            pairs.append(row)
    ranked_pairs: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    for row in sorted(
        pairs,
        key=lambda item: (
            -float(item.get("net_credit_retention") or 0.0),
            -float(item.get("put_only_annualized_net_return") or 0.0),
            str(item.get("symbol") or ""),
        ),
    ):
        sym = str(row.get("symbol") or "").upper()
        if sym in seen_symbols:
            continue
        seen_symbols.add(sym)
        ranked_pairs.append(row)
    rank_records = [
        {
            **pair,
            "baseline_rank": rank,
            "shadow_rank": rank,
            "baseline_selected": True,
            "shadow_selected": True,
            "rank_changed": False,
        }
        for rank, pair in enumerate(ranked_pairs, start=1)
    ]
    write_historical_combo_yield_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market=market.lower(),
        account_config_sha256="f" * 64,
        strategy_policy_sha256="1" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[
            {
                "symbol": symbol,
                "strategy_mode": "combo_yield",
                "variant": "sp_lc",
                "status": "completed",
                "quote_snapshot_id": None,
                "quote_receipt_relpath": None,
            }
            for symbol in sorted(scope_symbols)
        ],
        pair_evaluations=[
            {
                **pair,
                "diagnostic_scope": "pair",
                "diagnostic_stage": "pair_filter",
                "accepted": True,
                "reject_reasons": "",
            }
            for pair in ranked_pairs
        ],
        rank_records=rank_records,
        ranked_pairs=ranked_pairs,
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )


def _seal_combo_status_snapshot(
    base: Path,
    *,
    opening_status: str,
    ranked_pairs: list[dict[str, Any]] | None = None,
) -> None:
    from tests.candidate_snapshot_test_support import (
        write_historical_combo_yield_snapshot,
    )

    status_map = {
        "partial_data": ("completed", "partial_data"),
        "data_unavailable": ("unavailable", "data_unavailable"),
        "not_applicable": ("not_applicable", "not_applicable_for_test"),
        "no_candidate": ("completed", None),
        "candidates_found": ("completed", None),
    }
    scope_status, scope_reason = status_map[opening_status]
    pairs = list(ranked_pairs or [])
    write_historical_combo_yield_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market="us",
        account_config_sha256="f" * 64,
        strategy_policy_sha256="1" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[
            {
                "symbol": "NVDA",
                "strategy_mode": "combo_yield",
                "variant": "sp_lc",
                "status": scope_status,
                "reason": scope_reason,
            }
        ],
        pair_evaluations=[
            {
                **pair,
                "diagnostic_scope": "pair",
                "diagnostic_stage": "pair_filter",
                "accepted": True,
                "reject_reasons": "",
            }
            for pair in pairs
        ],
        rank_records=[
            {
                **pair,
                "baseline_rank": rank,
                "shadow_rank": rank,
                "baseline_selected": True,
                "shadow_selected": True,
                "rank_changed": False,
            }
            for rank, pair in enumerate(pairs, start=1)
        ],
        ranked_pairs=pairs,
        opening_status=opening_status,
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )


def _materialize_candidate_bundle_fixture(base: Path) -> None:
    from src.application.candidate_snapshot_manifest import (
        CANDIDATE_SNAPSHOT_MANIFEST_FILE,
        publish_candidate_snapshot_manifest,
    )
    from src.application.strategy_scan_status import (
        publish_strategy_scan_status,
        publish_strategy_scan_status_index,
        strategy_status_path,
    )

    account_dir = base / "output_runs" / "run-1" / "accounts" / "lx"
    if not account_dir.is_dir():
        return
    if (account_dir / "state" / CANDIDATE_SNAPSHOT_MANIFEST_FILE).is_file():
        return
    wheel_path = account_dir / "state" / "wheel_candidate_snapshot.v3.json"
    snapshot_paths = {
        "opening": account_dir / "state" / "opening_candidate_snapshot.json",
        "sp_lc": account_dir / "state" / "combo_yield_candidate_snapshot.json",
        "cc_lp": account_dir / "state" / "cc_lp_candidate_snapshot.json",
        "wheel": wheel_path,
    }
    snapshots: dict[str, dict[str, Any]] = {}
    for owner, path in snapshot_paths.items():
        if path.is_file():
            snapshots[owner] = json.loads(path.read_text(encoding="utf-8"))

    expected: list[dict[str, str]] = []
    for owner, snapshot in snapshots.items():
        counts: dict[tuple[str, str, str], int] = {}
        selected = (
            ranked_opening_candidates(snapshot)
            if owner == "opening"
            else snapshot.get("ranked_pairs")
        ) or []
        for row in selected:
            facts = row.get("facts") if owner == "opening" else row
            facts = facts if isinstance(facts, dict) else {}
            key = (
                str(facts.get("symbol") or row.get("symbol") or "").upper(),
                str(row.get("strategy_mode") or "combo_yield").lower(),
                "",
            )
            counts[key] = counts.get(key, 0) + 1
        if owner == "wheel":
            for batch in snapshot.get("batches") or []:
                if not isinstance(batch, dict):
                    continue
                key = (
                    str(batch.get("symbol") or "").upper(),
                    "wheel",
                    str(batch.get("direction") or "").lower(),
                )
                counts[key] = counts.get(key, 0) + len(
                    batch.get("raw_candidates") or []
                )
        for scope in snapshot.get("scope_results") or []:
            if not isinstance(scope, dict) or scope.get("scope") != "strategy":
                continue
            symbol = str(scope.get("symbol") or "").upper()
            mode = str(scope.get("strategy_mode") or "").lower()
            family = {
                "put": "sell_put",
                "call": "covered_call",
                "combo_yield": "combo_yield",
                "wheel": "wheel",
            }[mode]
            status = str(scope.get("status") or "").lower()
            reason = str(scope.get("reason_code") or "").strip() or None
            direction = str(scope.get("direction") or "").lower()
            status_path = strategy_status_path(
                report_dir=account_dir,
                symbol=symbol,
                strategy_family=family,
                direction=direction or None,
            )
            keep_existing = False
            try:
                existing = json.loads(status_path.read_text(encoding="utf-8"))
                keep_existing = (
                    existing.get("run_id") == "run-1"
                    and existing.get("account") == "lx"
                    and existing.get("market") == str(snapshot.get("market") or "").upper()
                    and existing.get("symbol") == symbol
                    and existing.get("strategy_family") == family
                    and existing.get("status") == status
                    and (
                        status != "completed"
                        or int(existing.get("candidate_count", -1))
                        == counts.get((symbol, mode, direction), 0)
                    )
                )
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                keep_existing = False
            if not keep_existing:
                publish_strategy_scan_status(
                    report_dir=account_dir,
                    run_id="run-1",
                    account="lx",
                    market=str(snapshot.get("market") or "").upper(),
                    symbol=symbol,
                    strategy_family=family,
                    status=status,
                    candidate_count=(
                        counts.get((symbol, mode, direction), 0)
                        if status == "completed"
                        else None
                    ),
                    reason=reason or (
                        f"{owner}_fixture_{status}"
                        if status != "completed"
                        else None
                    ),
                    snapshot_id=scope.get("quote_snapshot_id"),
                    receipt_relpath=scope.get("quote_receipt_relpath"),
                    direction=direction or None,
                )
            expected.append(
                {
                    "market": str(snapshot.get("market") or "").upper(),
                    "symbol": symbol,
                    "strategy_family": family,
                    "strategy_mode": mode,
                    "candidate_owner": owner,
                    "account_config_sha256": "f" * 64,
                    **({"direction": direction} if direction else {}),
                }
            )
    publish_strategy_scan_status_index(
        report_dir=account_dir,
        run_id="run-1",
        account="lx",
        account_config_sha256="f" * 64,
        expected=expected,
        run_mode={"scan_mode": "standard", "executable": True},
    )
    publish_candidate_snapshot_manifest(
        base=base,
        run_id="run-1",
        account="lx",
        strategy_policy_sha256="1" * 64,
        sealed_at="2026-07-17T13:59:59Z",
    )


def _put_row(
    *,
    symbol: str = "NVDA",
    contract: str = "NVDA260821P00100000",
    annualized: float = 0.2,
    priority: str | None = None,
) -> dict:
    row = {
        "symbol": symbol,
        "option_type": "put",
        "contract_symbol": contract,
        "expiration": "2026-08-21",
        "strike": 100,
        "spot": 120,
        "dte": 35,
        "delta": -0.2,
        "annualized_net_return_on_cash_basis": annualized,
        "net_income": 200,
        "spread_ratio": 0.1,
        "open_interest": 500,
        "volume": 20,
        "cash_required_cny": 10_000,
        "cash_free_cny": 25_000,
        "earnings_snapshot_hash": "e" * 64,
    }
    row.update(_earnings_evidence())
    if priority is not None:
        row["tier"] = priority
    return row


def _write_labeled_put_candidates(
    tmp_path: Path,
    *,
    header_only: bool = False,
) -> Path:
    account_dir = _account_dir(tmp_path)
    frame = (
        pd.DataFrame(columns=_put_row().keys())
        if header_only
        else pd.DataFrame([_put_row()])
    )
    frame.to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )
    return account_dir


def _partial_range_provenance(*, expiration: str = "2026-08-21", status: str = "incomplete") -> dict[str, Any]:
    missing = [[105.0, 110.0]] if status == "incomplete" else []
    inclusive = [[False, True]] if missing else []
    scope = {
        "request_index": 0, "option_type": "put", "status": status,
        "strike_window": [95.0, 110.0 if status == "incomplete" else 105.0], "covered_strikes": [95.0, 100.0, 105.0],
        "covered_ranges": [[95.0, 105.0]], "missing_ranges": missing,
        "missing_range_inclusive": inclusive,
    }
    return {
        "required_data_coverage": {
            "status": "partial", "reason_code": "required_data_partial_coverage",
            "covered_expirations": [expiration] if status == "covered" else [],
            "incomplete_expirations": [expiration] if status == "incomplete" else [],
            "ranking_complete": False, "ranking_scope": "observed_contracts",
            "partial_candidate_policy": "retain_and_mark",
            "per_expiration": [{
                "expiration": expiration, "status": status,
                "missing_requirements": [{"request_index": 0, "option_type": "put", "missing": ["upper_bound"]}] if missing else [],
                **{key: scope[key] for key in (
                    "covered_strikes", "covered_ranges", "missing_ranges", "missing_range_inclusive",
                )}, "strike_coverage": [scope],
            }],
        },
        "required_data_expiration_status": status,
        "ranking_complete": False, "ranking_scope": "observed_contracts",
        "partial_candidate_policy": "retain_and_mark",
    }


@pytest.mark.parametrize("status", ["incomplete", "covered"])
def test_brief_preserves_candidate_range_provenance_through_normalization(tmp_path, status) -> None:
    from tests.candidate_evidence_helpers import seal_opening_candidate_fixture

    _write_labeled_put_candidates(tmp_path)
    provenance = _partial_range_provenance(status=status)
    row = {**_put_row(contract="NVDA_OBSERVED"), **provenance}
    seal_opening_candidate_fixture(tmp_path, run_id="run-1", accepted_rows=[row])

    brief = _assemble(tmp_path)

    candidate = brief["candidates"]["sell_put"][0]
    representative = next(item["representative"] for item in brief["candidate_index"] if item["strategy_family"] == "sell_put")
    action = next(item for item in brief["actions"] if item["strategy_family"] == "sell_put")
    for projection in (candidate, candidate["metrics"], representative, representative["metrics"], action["metrics"]):
        for key, value in provenance.items():
            assert projection[key] == value
    assert candidate["contract_symbol"] == "NVDA_OBSERVED"
    assert candidate["rank"] == 1


@pytest.mark.parametrize("price_fields", [{"sell_limit": 0.83}, {}])
def test_csp_brief_preserves_sealed_limit_and_market_mid(tmp_path, price_fields) -> None:
    from tests.candidate_evidence_helpers import seal_opening_candidate_fixture
    from src.application.daily_decision_brief_renderer import render_fixed_report_card_markdown

    _write_labeled_put_candidates(tmp_path)
    row = {**_put_row(), "bid": 0.76, "ask": 0.88, "mid": 0.82,
           "net_income": 62, "period_net_return_on_cash_basis": 0.0062, **price_fields}
    seal_opening_candidate_fixture(tmp_path, run_id="run-1", accepted_rows=[row])

    brief = _assemble(tmp_path)

    candidate = brief["candidates"]["sell_put"][0]
    representative = next(item["representative"] for item in brief["candidate_index"]
                          if item["strategy_family"] == "sell_put")
    action = next(item for item in brief["actions"] if item["strategy_family"] == "sell_put")
    for projection in (candidate, representative, action):
        metrics = projection["metrics"]
        assert metrics["mid"] == 0.82
        assert metrics.get("sell_limit") == price_fields.get("sell_limit")
        assert metrics["net_income"] == 62
        assert metrics["period_net_return_on_cash_basis"] == 0.0062
    rendered = render_fixed_report_card_markdown(brief)
    expected = "$0.83" if price_fields else "—"
    assert f"建议卖出限价 {expected}" in rendered
    assert "净权利金 $62.00/张" in rendered
    assert "持有期净收益 0.6%" in rendered
    assert "权利金 $0.82" not in rendered


def test_wheel_batch_and_candidate_preserve_final_range_provenance(monkeypatch) -> None:
    from src.application import daily_decision_brief_service as service

    provenance = _partial_range_provenance()
    batch = {
        "symbol": "NVDA", "stock_lot_id": "stock-1", "wheel_branch_id": "branch-1",
        "direction": "put", "recommended_contracts": 1,
        "final_candidate": {
            "contract_symbol": "NVDA_OBSERVED", "expiration": "2026-08-21", "strike": 100.0,
            "sell_limit": 1.2, "quote_observed_at_utc": "2026-07-17T14:00:00Z",
            **provenance,
        },
    }
    monkeypatch.setattr(service, "validate_wheel_candidate_snapshot", lambda *args, **kwargs: None)
    batches, candidates, available = service._load_wheel_snapshot_family(
        run_id="run-1", account="lx", market="US", source_artifacts=[], data_gaps=[],
        snapshot={"market": "US", "wheel_branches": [batch]},
    )
    assert available is True
    assert len(batches) == len(candidates) == 1
    candidate_view = service._candidate_view(candidates[0], family="wheel", rank=1)
    for projection in (batches[0], candidates[0], candidate_view, candidate_view["metrics"]):
        for key, value in provenance.items():
            assert projection[key] == value


def test_close_csv_range_provenance_survives_position_projection(tmp_path) -> None:
    from src.application import daily_decision_brief_service as service

    account_dir = _account_dir(tmp_path)
    provenance = _partial_range_provenance()
    close_row = {
        "account": "lx", "position_lot_id": "lot-1", "symbol": "NVDA",
        "option_type": "put", "contract_symbol": "NVDA_P100", "expiration": "2026-08-21",
        "strike": 100.0, **provenance,
        "required_data_coverage": json.dumps(provenance["required_data_coverage"]),
    }
    _write_close_report(account_dir, [close_row])
    csv_path = account_dir / "close_advice.csv"
    gaps = []
    rows, available = service._load_close_advice(
        path=csv_path, run_account_dir=account_dir, market="US", account="lx", run_id="run-1",
        source_artifacts=[], data_gaps=gaps,
    )
    assert available is True
    assert gaps == []
    view = service._position_view(rows[0], notification_eligible=True, close_actionable=True)
    for projection in (rows[0], view, view["metrics"]):
        for key, value in provenance.items():
            assert projection[key] == value
    assert view["ranking_complete"] is False


def _earnings_evidence(
    *,
    event_date: str | None = None,
    expiration: str = "2026-08-21",
    event_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    market_day = date.fromisoformat("2026-07-17")
    expiration_day = date.fromisoformat(expiration)
    hard_start = max(
        market_day,
        expiration_day - timedelta(days=EARNINGS_NEAR_EXPIRY_WINDOW_DAYS),
    )
    event = None
    if event_date is not None:
        days_before_expiration = (
            expiration_day - date.fromisoformat(event_date)
        ).days
        blocking = days_before_expiration <= EARNINGS_NEAR_EXPIRY_WINDOW_DAYS
        event = {
            **dict(event_extra or {}),
            "earnings_date": event_date,
            "days_before_expiration": days_before_expiration,
            "classification": "blocking" if blocking else "nonblocking",
            "blocking": blocking,
        }
    events = [] if event is None else [event]
    blocking_events = [item for item in events if item["blocking"]]
    nonblocking_events = [item for item in events if not item["blocking"]]
    soft_end = hard_start - timedelta(days=1) if hard_start > market_day else None
    return {
        "earnings_evidence_status": "ready",
        "earnings_reason_code": None,
        "earnings_policy_version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
        "earnings_window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
        "earnings_market_date": market_day.isoformat(),
        "earnings_hard_window_start": hard_start.isoformat(),
        "earnings_hard_window_end": expiration_day.isoformat(),
        "earnings_hard_coverage_status": "complete",
        "earnings_hard_reason_codes": [],
        "earnings_hard_failed_intervals": [],
        "earnings_soft_window_start": (
            market_day.isoformat() if soft_end is not None else None
        ),
        "earnings_soft_window_end": (
            soft_end.isoformat() if soft_end is not None else None
        ),
        "earnings_soft_coverage_status": (
            "complete" if soft_end is not None else "not_applicable"
        ),
        "earnings_soft_reason_codes": [],
        "earnings_soft_failed_intervals": [],
        "earnings_has_event": bool(events),
        "earnings_blocking_has_event": bool(blocking_events),
        "earnings_event_dates": ",".join(
            item["earnings_date"] for item in events
        ),
        "earnings_blocking_event_dates": ",".join(
            item["earnings_date"] for item in blocking_events
        ),
        "earnings_nonblocking_event_dates": ",".join(
            item["earnings_date"] for item in nonblocking_events
        ),
        "earnings_events": events,
        "earnings_blocking_events": blocking_events,
        "earnings_nonblocking_events": nonblocking_events,
    }


def _install_success_empty_strategy_evidence(
    base: Path,
    *,
    reason_code: str = "no_expirations",
) -> tuple[datetime, dict]:
    from src.application.opend_symbol_outputs import (
        publish_required_data_quote_snapshot,
        save_outputs,
    )
    from src.application.required_data_plan_identity import (
        build_required_data_expected_fetch_contract,
        required_data_plan_id,
    )
    from src.application.required_data_snapshot import (
        resolve_frozen_required_data,
        seal_required_data_snapshot,
    )
    from src.application.strategy_scan_status import (
        publish_strategy_scan_status,
    )

    account_dir = _account_dir(base)
    pd.DataFrame(columns=("symbol", "contract_symbol")).to_csv(
        account_dir / "nvda_sell_put_candidates.csv",
        index=False,
    )
    pd.DataFrame(columns=("symbol", "contract_symbol")).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )

    observed_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    completed_at = observed_at + timedelta(seconds=1)
    run_root = base / "output_runs" / "run-1"
    required_data_root = run_root / "required_data"
    required_data_root.mkdir(parents=True, exist_ok=True)
    trading_date = observed_at.date().isoformat()
    fetch_plan = {
        "symbol": "NVDA",
        "spot_reference": None,
        "require_realized_volatility": False,
        "side_plans": [],
        "merged_requests": [],
        "expiration_discovery_complete": True,
        "expiration_discovery_error": None,
        "expiration_discovery": {
            "outcome": "success_empty",
            "reason_code": reason_code,
            "expirations": [],
            "observed_at_utc": observed_at.isoformat(),
            "completed_at_utc": completed_at.isoformat(),
            "request_identity": {
                "symbol": "NVDA",
                "underlier": "US.NVDA",
                "source": "opend",
                "host": "127.0.0.1",
                "port": 11111,
                "trading_date": trading_date,
            },
            "error": None,
        },
        "projection_outcome": "success_empty",
        "projected_expirations": [],
    }
    expected_contract = build_required_data_expected_fetch_contract(
        symbol="NVDA",
        fetch_plan=fetch_plan,
        source="futu",
        host="127.0.0.1",
        port=11111,
    )
    raw_path, csv_path = save_outputs(
        base,
        "NVDA",
        {
            "symbol": "NVDA",
            "underlier_code": "US.NVDA",
            "trading_date": trading_date,
            "expirations": [],
            "expiration_count": 0,
            "meta": {
                "status": "ok",
                "source": "futu",
                "host": "127.0.0.1",
                "port": 11111,
                "trading_date": trading_date,
                "source_outcome": "success_empty",
                "reason_code": reason_code,
                "source_observed_at": observed_at.isoformat(),
                "completed_at_utc": completed_at.isoformat(),
                "snapshot_requested_codes": 0,
                "snapshot_returned_codes": 0,
                "snapshot_missing_codes": 0,
                "snapshot_unexpected_codes": 0,
                "snapshot_requested_code_set": [],
                "snapshot_returned_code_set": [],
                "snapshot_missing_code_set": [],
                "snapshot_unexpected_code_set": [],
                "snapshot_complete": True,
                "realized_volatility": {
                    "status": "not_applicable_no_contracts",
                },
            },
            "rows": [],
        },
        output_root=required_data_root,
    )
    quote_receipt_path, _quote_receipt = (
        publish_required_data_quote_snapshot(
            runtime_root=base,
            producer_root=required_data_root,
            producer_run_id="run-1",
            symbol="NVDA",
            raw_path=raw_path,
            csv_path=csv_path,
            fetch_plan=fetch_plan,
            fetch_policy={
                "source": "futu",
                "host": "127.0.0.1",
                "port": 11111,
            },
            expected_fetch_contract=expected_contract,
            source_observed_at=observed_at,
            completed_at=completed_at,
            now=completed_at,
        )
    )
    plan_items = [
        {
            "symbol": "NVDA",
            "source": "futu",
            "fetch_plan": fetch_plan,
            "fetch_binding": expected_contract["fetch_binding"],
            "expected_fetch_contract": expected_contract,
            "projection_outcome": "success_empty",
            "discovery_status": "complete",
        }
    ]
    plan_id = required_data_plan_id(plan_items)
    manifest_path = (
        run_root / "state" / "required_data_snapshot_manifest.json"
    )
    seal_required_data_snapshot(
        manifest_path=manifest_path,
        required_data_root=required_data_root,
        run_id="run-1",
        prefetch_summary={
            "schema_version": "1.0",
            "errors": 0,
            "global_required_data_plan": {
                "plan_id": plan_id,
                "symbols": plan_items,
                "symbols_count": 1,
                "discovery_complete": True,
            },
            "symbols": [],
            "results": [],
        },
        sealed_at=completed_at,
    )
    evidence = resolve_frozen_required_data(
        manifest_path=manifest_path,
        expected_run_id="run-1",
        symbol="NVDA",
        required_data_root=required_data_root,
        now=completed_at,
    )
    publish_strategy_scan_status(
        report_dir=account_dir,
        run_id="run-1",
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="sell_put",
        status="completed",
        candidate_count=0,
        snapshot_id=evidence["snapshot_id"],
        receipt_relpath=evidence["receipt_relpath"],
        source_outcome="success_empty",
        reason_code=reason_code,
    )
    return completed_at + timedelta(seconds=1), evidence


def test_success_empty_opening_snapshot_remains_non_actionable(
    tmp_path: Path,
) -> None:
    now_utc, _evidence = _install_success_empty_strategy_evidence(
        tmp_path
    )

    brief = _assemble(
        tmp_path,
        now_utc=now_utc,
        config=_live_window_config(now_utc),
    )

    assert brief["status"] == "degraded"
    assert brief["actionability"] == "live_actionable"
    assert "notification_authority" not in brief
    assert brief["candidates"]["sell_put"] == []
    assert not any(
        item.get("strategy_family") == "sell_put"
        and item.get("actionable") is True
        for item in brief["data_gaps"]
    )
    assert not any(
        item.get("reason")
        == "strategy_status_projection_mismatch"
        for item in brief["data_gaps"]
    )


def test_success_empty_bundle_publishes_only_current_status_index(
    tmp_path: Path,
) -> None:
    now_utc, _evidence = _install_success_empty_strategy_evidence(tmp_path)

    brief = _assemble(
        tmp_path,
        now_utc=now_utc,
        config=_live_window_config(now_utc),
    )

    account_dir = _account_dir(tmp_path)
    assert brief["candidates"]["sell_put"] == []
    assert not (account_dir / "strategy_scan_status_index.v1.json").exists()
    assert (account_dir / "strategy_scan_status_index.v5.json").is_file()


def _call_row(*, symbol: str = "NVDA", contract: str = "NVDA260821C00140000", annualized: float = 0.1) -> dict:
    return {
        "symbol": symbol,
        "option_type": "call",
        "contract_symbol": contract,
        "expiration": "2026-08-21",
        "strike": 140,
        "spot": 120,
        "dte": 35,
        "delta": 0.2,
        "annualized_net_premium_return": annualized,
        "net_income": 100,
        "spread_ratio": 0.1,
        "open_interest": 500,
        "volume": 20,
        "shares_total": 350,
        "shares_locked": 100,
        "shares_available_for_cover": 250,
        "multiplier": 100,
        "call_covered_contracts_available": 2,
    }


def test_assembler_uses_structured_candidates_ranking_and_capacity(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame(
        [
            _put_row(contract="NVDA_LOW", annualized=0.10),
            _put_row(contract="NVDA_HIGH", annualized=0.25),
            _put_row(contract="NVDA_HIGH", annualized=0.25),
        ]
    ).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)
    pd.DataFrame([_call_row()]).to_csv(account_dir / "nvda_sell_call_candidates.csv", index=False)
    (account_dir / "symbols_notification.txt").write_text("P0 fake action from markdown", encoding="utf-8")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert [
        item["contract_symbol"]
        for item in brief["candidates"]["sell_put"]
    ] == ["NVDA_HIGH", "NVDA_LOW"]
    assert brief["capacity"]["sell_put"]["contracts_available"] == 2
    assert brief["capacity"]["covered_call"]["contracts_available"] == 2
    assert len(
        [
            item
            for item in brief["actions"]
            if item["strategy_family"] == "sell_put"
        ]
    ) == 2
    assert all("fake" not in item.get("reason", "") for item in brief["actions"])


@pytest.mark.parametrize(
    "allocation_case", ["reserved", "free", "missing", "duplicate", "unavailable", "malformed", "foreign_account"]
)
def test_brief_consumes_shared_capacity_without_raw_holdings_fallback(
    tmp_path: Path, allocation_case: str,
) -> None:
    from domain.domain.risk_capacity import allocate_opening_share_capacity
    from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot

    account_dir = _account_dir(tmp_path)
    for symbol in ("NVDA", "MSFT", "AAPL"):
        pd.DataFrame([_call_row(symbol=symbol, contract=f"{symbol}_CALL")]).to_csv(
            account_dir / f"{symbol.lower()}_sell_call_candidates.csv", index=False,
        )
    allocations = allocate_opening_share_capacity(
        [{
            "account": "lx", "symbol": "NVDA", "status": "available",
            "shares_eligible": 100, "shares_locked": 0,
            "shares_reserved": 100 if allocation_case == "reserved" else 0,
        }],
        [{
            "claim_id": "cc-nvda", "account": "lx", "symbol": "NVDA",
            "strategy_family": "covered_call", "multiplier": 100,
            "requested_contracts": 1,
        }],
    )
    if allocation_case == "missing":
        allocations = []
    elif allocation_case == "duplicate":
        allocations += [dict(allocations[0])]
    elif allocation_case == "unavailable":
        allocations[0].update(
            granted_contracts=0, granted_shares=0, capacity_before=None,
            capacity_after=None, allocation_status="blocked",
            allocation_reason="share_capacity_fact_unavailable",
        )
    elif allocation_case == "malformed":
        allocations[0]["granted_contracts"] = 1.5
    elif allocation_case == "foreign_account":
        allocations[0]["account"] = "sy"
    seal_wheel_candidate_snapshot(
        base=tmp_path, run_id="run-1", account="lx", market="US",
        account_config_sha256="f" * 64, strategy_policy_sha256="1" * 64,
            dependencies=_fixture_dependencies(), batches=[],
            scope_results=[
                {"symbol": "NVDA", "direction": "call", "status": "failed", "reason_code": "wheel_scan_failed"},
                {"symbol": "AAPL", "direction": "call", "status": "not_applicable", "reason_code": "wheel_not_applicable"},
            ],
        capacity_allocations=allocations,
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )

    brief = _assemble(tmp_path)

    actions = {item["symbol"] for item in brief["actions"] if item["strategy_family"] == "covered_call"}
    assert actions == ({"NVDA", "MSFT", "AAPL"} if allocation_case == "free" else {"MSFT", "AAPL"})
    candidates = {item["symbol"]: item for item in brief["candidates"]["covered_call"]}
    capacity = candidates["NVDA"]["capacity"]
    if allocation_case in {"reserved", "free"}:
        expected = int(allocation_case == "free")
        assert capacity["contracts_available"] == expected
        assert capacity["shares_available_for_cover"] == expected * 100
        assert capacity["reason"] == ("share_capacity_supported" if expected else "share_capacity_insufficient")
    else:
        assert capacity == {}
    assert any(
        gap.get("reason") == "share_capacity_unavailable" and gap.get("symbol") == "NVDA"
        for gap in brief["data_gaps"]
    ) == (allocation_case not in {"reserved", "free"})
    assert candidates["MSFT"]["capacity"]["contracts_available"] == 2
    assert candidates["AAPL"]["capacity"]["contracts_available"] == 2


def test_assembler_projects_multicurrency_funds_from_run_scoped_context(tmp_path: Path) -> None:
    _write_labeled_put_candidates(tmp_path, header_only=True)

    brief = _assemble(tmp_path)

    funds = brief["funds"]
    assert funds["cash_total_by_currency"] == {"HKD": 480_000.0, "USD": 18_000.0}
    assert funds["option_opening_available_by_currency"] == {"HKD": 225_000.0, "USD": 15_000.0}
    assert funds["cash_total_cny"] is None
    assert funds["option_opening_available_cny"] is None
    assert funds["available"] is True


def test_known_pending_collateral_is_deducted_and_explained(tmp_path: Path) -> None:
    from src.application.daily_decision_brief_renderer import render_fixed_report

    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    path = account_dir / "state/option_positions_context.json"
    context = json.loads(path.read_text(encoding="utf-8"))
    context["cash_secured_total_by_ccy"] = {"HKD": 255_000, "USD": 13_000}
    context["cash_secured_pending_by_symbol_by_ccy"] = {"PDD": {"USD": 10_000}}
    path.write_text(json.dumps(context), encoding="utf-8")

    brief = _assemble(tmp_path)
    funds = brief["funds"]
    message = render_fixed_report(brief)

    assert funds["option_opening_available_by_currency"] == {"HKD": 225_000.0, "USD": 5_000.0}
    assert funds["option_opening_reliable"] is True
    assert funds["cash_secured_pending_by_symbol_by_ccy"] == {"PDD": {"USD": 10_000.0}}
    assert "PDD 归属未定，已保守扣留担保｜$10,000.00（未计入可用资金）" in message
    assert "可用于期权开仓｜HK$225,000.00" in message
    assert "可用于期权开仓｜$5,000.00" in message


@pytest.mark.parametrize(("unavailable_by_ccy", "expected_opening"), [
    ({"USD": ["PDD"]}, {"HKD": 225_000.0}),
    ({"UNKNOWN": ["PDD"]}, {}),
    ({}, {}),
    ({"USD": ["OTHER"]}, {}),
])
def test_partial_collateral_keeps_unaffected_currency_available(
    tmp_path: Path, unavailable_by_ccy: dict, expected_opening: dict,
) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    state_dir = account_dir / "state"
    (state_dir / "portfolio_context.json").write_text(
        json.dumps(cash_portfolio({"cash_by_currency": {"HKD": 480_000, "USD": 50_000}})),
        encoding="utf-8",
    )
    (state_dir / "option_positions_context.json").write_text(json.dumps({
        "decision_snapshot_status": "trusted",
        "as_of_utc": "2026-07-17T13:59:30+00:00",
        "cash_secured_total_by_ccy": {"HKD": 255_000, "USD": 3_000},
        "cash_secured_unavailable_by_symbol": {"PDD": "short_put_cash_secured_basis_missing"},
        "cash_secured_unavailable_by_ccy": unavailable_by_ccy,
        "filters": {"account": "lx"},
    }), encoding="utf-8")

    brief = _assemble(tmp_path)
    funds = brief["funds"]
    if expected_opening:
        from src.application.daily_decision_brief_renderer import render_fixed_report

        message = render_fixed_report(brief)
        assert "可用于期权开仓｜HK$225,000.00" in message
        assert "PDD 可开仓资金待核实（USD）｜期权担保计算依据缺失" in message

    assert funds["option_opening_available_by_currency"] == expected_opening
    assert funds["option_opening_available_cny"] is None
    assert funds["option_opening_reliable"] is False
    assert funds["available"] is bool(expected_opening)
    assert funds["cash_secured_unavailable_by_symbol"] == {"PDD": "short_put_cash_secured_basis_missing"}


def test_funds_cny_totals_cover_secured_currency_without_cash(tmp_path: Path, monkeypatch) -> None:
    from src.infrastructure import exchange_rates as fx
    from src.application.daily_decision_brief_renderer import render_fixed_report

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 2, 1, 43, tzinfo=timezone.utc))
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    state_dir = account_dir / "state"
    (state_dir / "portfolio_context.json").write_text(
        json.dumps(
            cash_portfolio({
                "as_of_utc": "2026-07-17T13:59:00+00:00",
                "cash_by_currency": {"HKD": 1_104_060.32},
                "fx_snapshot_sha256": "a" * 64,
            })
        ),
        encoding="utf-8",
    )
    (state_dir / "option_positions_context.json").write_text(
        json.dumps(
            {
                "as_of_utc": "2026-07-17T13:59:30+00:00",
                "decision_snapshot_status": "trusted",
                "cash_secured_total_by_ccy": {"HKD": 171_000, "USD": 8_500},
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_total_cny": 213_400.0,
                "prepared_authority": {"run_fx_snapshot_sha256": "a" * 64},
                "exchange_rates": {
                    "pairs": {
                        pair: {
                            "rate": rate, "source": "tencent_quote",
                            "quote_at_utc": "2026-09-30T07:00:00+00:00",
                            "observed_at_utc": "2026-09-30T07:01:00+00:00",
                        }
                        for pair, rate in (("USDCNY", 7.0), ("HKDCNY", 0.9))
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)

    funds = brief["funds"]
    assert funds["cash_total_by_currency"] == {"HKD": 1_104_060.32}
    assert funds["option_opening_available_by_currency"]["HKD"] == pytest.approx(933_060.32)
    assert funds["option_opening_available_by_currency"]["USD"] == -8_500.0
    assert funds["cash_total_cny"] == pytest.approx(1_104_060.32 * 0.9)
    assert funds["cash_secured_total_cny"] == 213_400.0
    assert funds["option_opening_available_cny"] == pytest.approx(1_104_060.32 * 0.9 - 213_400.0)
    assert funds["available"] is True
    assert funds["reason"] == "ok"
    assert not any(item.get("scope") == "funds" for item in brief["data_gaps"])
    assert funds["fx_pairs"]["USDCNY"]["quality"] == "holiday_carried"
    assert funds["fx_snapshot_sha256"] == "a" * 64
    rendered = render_fixed_report(brief)
    assert "现金总额（折CNY）" in rendered
    assert "现金总额｜HK$" not in rendered
    assert "汇率｜" not in rendered
    assert "假期沿用" not in rendered
    assert "可用于期权开仓｜-$8,500.00" not in rendered
    assert "tencent_quote" not in rendered
    assert "2026-09-30T07:00:00+00:00" not in rendered


def test_unreliable_secured_usage_keeps_cash_but_does_not_invent_opening_funds(
    tmp_path: Path,
) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    state_dir = account_dir / "state"
    (state_dir / "option_positions_context.json").write_text(
        json.dumps(
            {
                "as_of_utc": "2026-07-17T13:59:30+00:00",
                "cash_secured_total_by_ccy": {"USD": 3_000},
                "cash_secured_unavailable_by_symbol": {"PDD": "basis_missing"},
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["funds"]["cash_total_by_currency"] == {"HKD": 480_000.0, "USD": 18_000.0}
    assert brief["funds"]["option_opening_available_by_currency"] == {}
    assert brief["funds"]["available"] is False
    assert brief["funds"]["reason"] == "option_cash_secured_unavailable"


def test_funds_preserve_cross_market_unavailable_reasons(tmp_path: Path, monkeypatch) -> None:
    from src.infrastructure import exchange_rates as fx
    from src.application.daily_decision_brief_renderer import render_fixed_report

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 2, 1, 43, tzinfo=timezone.utc))
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").rename(
        account_dir / "0700.hk_sell_put_candidates_labeled.csv"
    )
    option_path = account_dir / "state" / "option_positions_context.json"
    option = json.loads(option_path.read_text(encoding="utf-8"))
    unavailable = {"PDD": "option_close_settlement_pending", "AAPL": "short_put_cash_secured_basis_missing"}
    option["cash_secured_unavailable_by_symbol"] = unavailable
    option["exchange_rates"] = {"pairs": {
        pair: {"rate": rate, "source": "tencent_quote",
               "quote_at_utc": "2026-09-30T07:00:00+00:00", "observed_at_utc": "2026-09-30T07:01:00+00:00"}
        for pair, rate in (("USDCNY", 7.0), ("HKDCNY", 0.9))
    }}
    option_path.write_text(json.dumps(option), encoding="utf-8")

    brief = _assemble(tmp_path, market="HK")

    assert brief["funds"]["cash_secured_unavailable_by_symbol"] == unavailable
    assert brief["funds"]["cash_total_cny"] == 558000.0
    assert brief["funds"]["option_opening_reliable"] is False
    assert brief["funds"]["option_opening_available_cny"] is None
    assert brief["funds"]["option_opening_available_by_currency"] == {}
    message = render_fixed_report(brief)
    assert "PDD 期权平仓待结算确认" in message
    assert "AAPL 可开仓资金待核实｜期权担保计算依据缺失" in message
    assert "可用于期权开仓（折CNY）｜暂不可用" in message
    assert "option_close_settlement_pending" not in message


def test_closed_put_with_newer_futu_cash_keeps_settlement_block(tmp_path: Path) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    state_dir = account_dir / "state"
    portfolio_path = state_dir / "portfolio_context.json"
    portfolio = json.loads(portfolio_path.read_text(encoding="utf-8"))
    portfolio.update(context_source="futu_direct", source_observed_at="2026-07-17T13:59:00+00:00")
    portfolio_path.write_text(json.dumps(portfolio), encoding="utf-8")
    option_path = state_dir / "option_positions_context.json"
    option_ctx = json.loads(option_path.read_text(encoding="utf-8"))
    option_ctx["cash_secured_unavailable_by_symbol"] = {"0700.HK": "option_close_settlement_pending"}
    option_ctx["open_positions_min"] = [{
        "lot_id": "closed-put", "symbol": "0700.HK", "side": "short", "option_type": "put",
        "closure_fact": "option_leg_closed", "reserved_contracts_by_lot": {"closed-put": 1},
        "first_option_close_received_at_ms": int(datetime(2026, 7, 17, 12, tzinfo=timezone.utc).timestamp() * 1000),
        "last_option_close_received_at_ms": int(datetime(2026, 7, 17, 12, tzinfo=timezone.utc).timestamp() * 1000),
    }]
    option_path.write_text(json.dumps(option_ctx), encoding="utf-8")

    brief = _assemble(tmp_path)

    assert brief["funds"]["available"] is False
    assert brief["funds"].get("option_opening_available_cny") is None
    assert any(item.get("kind") == "option_opening_available" for item in brief["data_gaps"])


def test_malformed_secured_reliability_flag_fails_opening_funds_closed(tmp_path: Path) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    (account_dir / "state" / "option_positions_context.json").write_text(
        json.dumps(
            {
                "as_of_utc": "2026-07-17T13:59:30+00:00",
                "cash_secured_total_by_ccy": {},
                "cash_secured_unavailable_by_symbol": ["malformed"],
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)

    assert brief["funds"]["available"] is False
    assert brief["funds"]["option_opening_available_by_currency"] == {}
    assert brief["status"] == "degraded"


def test_missing_cash_context_blocks_snapshot_without_fabricating_zero(tmp_path: Path) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    (account_dir / "state" / "portfolio_context.json").unlink()

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    assert brief["funds"]["cash_total_by_currency"] == {}
    assert brief["funds"]["option_opening_available_by_currency"] == {}
    assert "cash_total_unavailable" in brief["actions"][0]["reason"]


def test_prepared_portfolio_context_is_used_when_legacy_file_is_absent(
    tmp_path: Path,
) -> None:
    from src.application.source_receipts import sha256_bytes
    from src.application.tick_run_workspace import publish_account_run_config

    account_dir = _account_dir(tmp_path)
    state_dir = account_dir / "state"
    (state_dir / "portfolio_context.json").unlink()
    config = _config()
    config["portfolio"] = {"account": "lx", "source": "futu"}
    authority = publish_account_run_config(
        base=tmp_path,
        run_id="run-1",
        account="lx",
        config=config,
    )
    context = cash_portfolio({
        "as_of_utc": "2026-07-17T13:59:00+00:00",
        "source_observed_at": "2026-07-17T13:59:00+00:00",
        "filters": {"account": "lx"},
        "portfolio_source_name": "futu",
        "cash_by_currency": {"HKD": 480_000, "USD": 18_000},
    })
    payload_bytes = (
        json.dumps(
            context,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    payload_digest = sha256_bytes(payload_bytes)
    payload_name = f"portfolio_context.{payload_digest}.json"
    (state_dir / payload_name).write_bytes(payload_bytes)
    manifest = {
        "schema_version": "prepared_portfolio_context.v1",
        "run_id": "run-1",
        "account": "lx",
        "status": "ready",
        "account_config_sha256": authority.account_config_sha256,
        "portfolio_context_relpath": payload_name,
        "payload_sha256": payload_digest,
        "portfolio_source_name": "futu",
        "portfolio_source_account": "lx",
    }
    (state_dir / "prepared_portfolio_context.v1.json").write_text(
        json.dumps(
            manifest,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )
    pd.DataFrame(columns=_put_row().keys()).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv", index=False
    )

    brief = _assemble(tmp_path, config=config)

    assert brief["funds"]["cash_total_by_currency"] == {
        "HKD": 480_000.0,
        "USD": 18_000.0,
    }
    assert not any(
        item.get("kind") == "portfolio_context"
        for item in brief["data_gaps"]
    )
    assert any(
        item.get("kind") == "prepared_portfolio_context"
        for item in brief["source_artifacts"]
    )


def test_candidate_index_uses_one_ranked_candidate_per_symbol_beyond_display_limit(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame(
        [
            _put_row(symbol="NVDA", contract="NVDA_LOW", annualized=0.10),
            _put_row(symbol="NVDA", contract="NVDA_HIGH", annualized=0.30),
            _put_row(symbol="PDD", contract="PDD_1", annualized=0.25),
            _put_row(symbol="FUTU", contract="FUTU_1", annualized=0.20),
            _put_row(symbol="GOOGL", contract="GOOGL_1", annualized=0.15),
        ]
    ).to_csv(account_dir / "all_sell_put_candidates_labeled.csv", index=False)

    brief = _assemble(tmp_path)

    assert len(brief["candidates"]["sell_put"]) == 5
    from src.application.daily_decision_brief_renderer import build_daily_brief_user_view
    assert len(build_daily_brief_user_view(brief)["candidates"]) == 3
    assert len(build_daily_brief_user_view(brief, limits={"max_candidates_per_strategy": 5})["candidates"]) == 4
    assert len(brief["candidate_index"]) == 4
    by_symbol = {item["symbol"]: item for item in brief["candidate_index"]}
    assert by_symbol["NVDA"]["contract_count"] == 2
    assert by_symbol["NVDA"]["representative"]["contract_symbol"] == "NVDA_HIGH"
    assert set(by_symbol) == {"NVDA", "PDD", "FUTU", "GOOGL"}


def test_noop_account_result_is_not_a_successful_snapshot(tmp_path: Path) -> None:
    _write_labeled_put_candidates(tmp_path, header_only=True)

    brief = _assemble(tmp_path, result=_result(ran_scan=False, reason="scheduler noop"))

    assert brief["actionability"] == "blocked"
    assert "scheduler noop" in brief["actions"][0]["reason"]
    assert brief["candidate_index"] == []


@pytest.mark.parametrize("completion_offset", [-1, 0, 1])
def test_real_completion_boundary_keeps_planning_snapshot_without_candidate_delivery(
    monkeypatch, tmp_path: Path, completion_offset: int,
) -> None:
    from dataclasses import replace

    from domain.storage import paths
    from src.application import daily_decision_brief_service as service
    from src.application import tick_brief_preparation as brief_preparation
    from src.application.daily_decision_brief_repository import (
        read_daily_decision_brief_delivery_state,
        read_latest_daily_decision_brief,
    )
    from tests.test_daily_decision_brief_notification_flow import (
        _config as notification_config,
        _patch_sender,
        _request,
        _run_flow,
    )

    _write_labeled_put_candidates(tmp_path)
    _materialize_opening_snapshot_fixture(tmp_path, market="US")
    _materialize_combo_snapshot_fixture(tmp_path, market="US")
    _materialize_candidate_bundle_fixture(tmp_path)
    boundary = datetime(2026, 7, 17, 14, 0, tzinfo=timezone.utc)
    completed_at = boundary + timedelta(seconds=completion_offset)

    class CompletionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return completed_at.astimezone(tz) if tz else completed_at.replace(tzinfo=None)

    monkeypatch.setattr(service, "datetime", CompletionClock)
    config = notification_config()
    config["schedule"] = _config()["schedule"]
    config["schedule"]["run_window"]["end"] = "10:00"
    bundle = _request(tmp_path, run_id="run-1", fixed=False, config=config)
    target = "2026-07-17T09:45:00-04:00"
    scheduler = {
        "in_run_window": True, "should_run_scan": True,
        "now_utc": "2026-07-17T13:45:00Z", "now_market": target,
        "scheduled_scan_target_market": target, "scheduled_target_market": None,
    }
    request = replace(
        bundle.request, scheduler_decision=scheduler,
        scheduler_decisions_by_account={"lx": scheduler},
        scheduled_scan_targets_by_account={"lx": target},
    )
    persisted_results = []
    persist = brief_preparation.persist_daily_decision_brief_success

    def capture_success(**kwargs):
        result = persist(**kwargs)
        persisted_results.append(result)
        return result

    monkeypatch.setattr(brief_preparation, "persist_daily_decision_brief_success", capture_success)
    calls = []
    _patch_sender(monkeypatch, calls=calls)
    assert _run_flow(request) == 0
    assert len(persisted_results) == 1
    persisted = persisted_results[0]
    brief = persisted["brief"]
    assert brief["status"] in {"ready", "degraded"}
    assert brief["valid_until_utc"] == boundary.isoformat()
    assert brief["generated_at_utc"] == completed_at.isoformat()
    assert any(
        action["state"] == "active" and action["priority"] == "P1"
        and action["action_type"] == "open_candidate"
        and action["metrics"]["capacity"]["contracts_available"] >= 1
        for action in brief["actions"]
    )
    current = read_latest_daily_decision_brief(base=tmp_path, account="lx", market="US")["brief"]
    assert current == brief
    assert json.loads(persisted["paths"]["run_brief"].read_text())["actions"] == brief["actions"]
    assert bundle.commits == [{"lx": target}]
    state = read_daily_decision_brief_delivery_state(base=tmp_path, account="lx", market="US")
    assert state["available"] is True
    day = state["state"]["days"]["2026-07-17"]
    if completion_offset < 0:
        assert brief["actionability"] == "live_actionable"
        assert brief["candidate_index"]
        assert persisted["current_candidate_identities"]
        assert len(calls) == 1
        assert day["candidate_delivery"]["delivery_kind"] == "candidate_alert"
        assert day["candidate_delivery"]["status"] == "confirmed"
    else:
        assert brief["actionability"] == "planning_only"
        assert brief["candidate_index"] == []
        assert persisted["current_candidate_identities"] == []
        assert persisted["newly_detected_candidate_identities"] == []
        assert day["pending_candidates"] == {}
        assert day["candidate_delivery"] is None
        assert day["fixed_reports"] == {}
        assert calls == []
        assert bundle.completions == [{"status": "skipped", "message": "no_daily_brief_delivery"}]
        assert request.tick_metrics["sent"] is False
        assert request.audit_helper.successes == 1
        for state_dir in (paths.shared_state_dir(tmp_path), paths.run_state_dir(tmp_path, "run-1")):
            metrics = json.loads((state_dir / "tick_metrics.json").read_text())
            assert metrics["sent"] is False
        assert [e["status"] for e in request.runlog.events if e["step"] == "run_end"] == ["ok"]


def test_distant_candidate_event_is_retained_without_attention_filter(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    row = _put_row()
    row.update(
        _earnings_evidence(
            event_date="2026-08-05",
            event_extra={"fiscal_year": "2026", "financial_type": "Q2"},
        )
    )
    pd.DataFrame([row]).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv", index=False
    )

    brief = _assemble(tmp_path)
    candidate = brief["candidates"]["sell_put"][0]
    action = next(item for item in brief["actions"] if item["action_type"] == "open_candidate")
    risk = candidate["event_risk"]

    assert action["event_risk"] == risk
    assert risk["user_state"] == "confirmed_event"
    assert risk["reason_code"] == "confirmed_distant_earnings_event"
    assert risk["days_to_event"] == 19
    assert risk["expiration_relations"]["contract"] == {
        "expiration": "2026-08-21",
        "relation": "before_expiration",
        "days_before_expiration": 16,
    }
    assert risk["in_attention_window"] is False
    assert brief["events"] == [
        {
            **risk["events"][0],
            "symbol": "NVDA",
            "candidate_action_id": action["action_id"],
            "strategy_family": "sell_put",
            "contract_symbol": "NVDA260821P00100000",
            "strategy_group_id": "",
        }
    ]


def test_candidate_event_presence_mismatch_fails_closed(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    row = _put_row()
    row.update(_earnings_evidence(event_date="2026-08-05"))
    row["earnings_has_event"] = False
    pd.DataFrame([row]).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )

    brief = _assemble(tmp_path)
    risk = brief["candidates"]["sell_put"][0]["event_risk"]

    assert risk["user_state"] == "unknown"
    assert risk["reason_code"] == "earnings_event_evidence_inconsistent"
    assert risk["reliable"] is False


def test_candidate_event_projection_confirms_complete_primary_absence(tmp_path: Path) -> None:
    _write_labeled_put_candidates(tmp_path)
    brief = _assemble(tmp_path)

    assert brief["candidates"]["sell_put"][0]["event_risk"]["user_state"] == "confirmed_none"
    assert brief["events"] == []


def test_candidate_event_projection_never_falls_back_to_candidate_csv_fields(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    row = _put_row()
    row.update(
        {
            "earnings_evidence_status": "data_unavailable",
            "earnings_reason_code": "earnings_evidence_unavailable",
            "event_flag": True,
            "event_types": "earnings",
            "event_dates": "2026-08-05",
            "event_source_status": "ok",
        }
    )
    pd.DataFrame([row]).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)

    brief = _assemble(tmp_path)

    assert brief["candidates"]["sell_put"][0]["event_risk"]["user_state"] == "unknown"
    assert brief["candidates"]["sell_put"][0]["event_risk"]["reason_code"] == "earnings_evidence_unavailable"
    assert brief["events"] == []


def test_event_projection_does_not_change_action_identity_or_candidate_order(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame(
        [
            _put_row(contract="NVDA_LOW", annualized=0.10),
            _put_row(contract="NVDA_HIGH", annualized=0.25),
        ]
    ).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)

    without_snapshot = _assemble(tmp_path)
    before = {
        item["contract_symbol"]: item["action_id"]
        for item in without_snapshot["actions"]
        if item["action_type"] == "open_candidate"
    }
    with_events = []
    for row in (
        _put_row(contract="NVDA_LOW", annualized=0.10),
        _put_row(contract="NVDA_HIGH", annualized=0.25),
    ):
        row.update(_earnings_evidence(event_date="2026-08-05"))
        with_events.append(row)
    pd.DataFrame(with_events).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )
    with_snapshot = _assemble(tmp_path)
    after = {
        item["contract_symbol"]: item["action_id"]
        for item in with_snapshot["actions"]
        if item["action_type"] == "open_candidate"
    }

    assert before == after
    assert [
        item["contract_symbol"]
        for item in with_snapshot["candidates"]["sell_put"]
    ] == ["NVDA_HIGH", "NVDA_LOW"]


def test_candidate_priority_does_not_change_sealed_candidate_order(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame(
        [
            _put_row(contract="NVDA_DEFAULT", annualized=0.30),
            _put_row(contract="NVDA_STRONG", annualized=0.20, priority="strong"),
        ]
    ).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)

    brief = _assemble(tmp_path)
    priorities = {item["contract_symbol"]: item["priority"] for item in brief["actions"] if item["action_type"] == "open_candidate"}

    assert [
        item["contract_symbol"]
        for item in brief["candidates"]["sell_put"]
    ] == ["NVDA_DEFAULT", "NVDA_STRONG"]
    assert priorities["NVDA_DEFAULT"] == "P1"
    assert priorities["NVDA_STRONG"] == "P0"


@pytest.mark.parametrize(
    ("option_type", "group_id", "leg_role", "lot_id", "family"),
    [
        ("put", "group-1", "funding_put", "", "sell_put"),
        ("call", "", "wheel_call", "stock-1", "covered_call"),
        ("put", "", "", "", "sell_put"),
    ],
)
def test_close_advice_preserves_lot_group_and_leg_identity(
    tmp_path: Path, option_type: str, group_id: str, leg_role: str,
    lot_id: str, family: str,
) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    _write_close_report(
        account_dir,
        [
            {
                "account": "lx",
                "position_lot_id": "lot-put",
                "strategy_group_id": group_id,
                "leg_role": leg_role,
                "source_stock_lot_id": lot_id,
                "strategy_family": family,
                "symbol": "NVDA",
                "option_type": option_type,
                "expiration": "2026-08-21",
                "strike": 100,
                "reason": "收益已锁定",
                "recommendation_state": "close",
                "policy_version": "remaining_yield_capture.v3",
                "decision_basis": "strict_profit_capture_all_gates_passed",
                "decision_evidence_status": "complete",
                "evaluation_status": "priced",
                "quote_status": "priced",
                "position_side": "short",
                "ask": 0.54,
                "net_capture_ratio": 0.94,
                "capital_basis": 10000.0 if option_type == "put" else 8000.0,
                "remaining_max_annualized_return": 0.05,
                "all_in_close_cost": 52.0,
                "close_cost_ratio": 0.00052,
                "remaining_term_ratio": 0.60,
                "estimated_pnl_if_close_net": 474.5,
            }
        ],
    )

    brief = _assemble(tmp_path)
    action = next(item for item in brief["actions"] if item["action_type"] == "close_position")

    assert action["priority"] == "P2"
    assert action["position_lot_id"] == "lot-put"
    assert action["strategy_group_id"] == group_id
    assert action["leg_role"] == leg_role
    assert action["source_stock_lot_id"] == lot_id
    assert action["strategy_family"] == family
    assert action["recommendation_state"] == "close"
    assert brief["positions"][0]["position_lot_id"] == "lot-put"
    assert brief["positions"][0]["source_stock_lot_id"] == (lot_id or None)
    assert brief["positions"][0]["metrics"] == {
        "ask": 0.54,
        "remaining_term_ratio": 0.60,
        "net_capture_ratio": 0.94,
        "capital_basis": 10000.0 if option_type == "put" else 8000.0,
        "remaining_max_annualized_return": 0.05,
        "all_in_close_cost": 52.0,
        "close_cost_ratio": 0.00052,
        "estimated_pnl_if_close_net": 474.5,
    }


def test_close_advice_daily_brief_selects_only_close_state(tmp_path: Path) -> None:
    from src.application.daily_decision_brief_renderer import render_full_brief

    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    close_rows = [
            {
                "account": "lx",
                "position_lot_id": f"lot-{state}-{symbol.lower()}",
                "symbol": symbol,
                "strategy_family": "sell_put",
                "option_type": "put",
                "expiration": "2026-08-21",
                "strike": strike,
                "reason": "test",
                "recommendation_state": state,
                "policy_version": "remaining_yield_capture.v3",
                "decision_basis": (
                    "strict_profit_capture_all_gates_passed"
                    if state == "close"
                    else "test_gate"
                ),
                "decision_evidence_status": (
                    "not_evaluable" if state == "not_evaluable" else "complete"
                ),
                "evaluation_status": "priced",
                "quote_status": "priced",
                "net_capture_ratio": 0.94,
                "capital_basis": strike * 100,
                "remaining_max_annualized_return": 0.05,
            }
            for state, symbol, strike in (
                ("close", "FIRST", 100),
                ("close", "SECOND", 101),
                ("hold", "HOLD", 102),
                ("not_evaluable", "GAP", 103),
            )
        ]
    _write_close_report(account_dir, close_rows)
    config = _config()
    config["close_advice"] = {
        "enabled": True,
    }

    brief = _assemble(tmp_path, config=config)
    close_actions = [
        item
        for item in brief["actions"]
        if item["action_type"] == "close_position"
    ]
    eligibility = {
        item["symbol"]: item["notification_eligible"]
        for item in brief["positions"]
    }
    message = render_full_brief(
        brief,
        limits={"max_items_per_account": 10},
    )

    assert {item["symbol"] for item in close_actions} == {"FIRST", "SECOND"}
    assert eligibility == {
        "FIRST": True,
        "SECOND": True,
        "HOLD": False,
        "GAP": False,
    }
    assert "FIRST｜CSP｜08-21 $100 Put｜建议平仓" in message
    assert "SECOND｜CSP｜08-21 $101 Put｜建议平仓" in message
    assert "HOLD" not in message
    assert "GAP" not in message
    assert "汇总｜共 4 条，需处理 2 条，普通持有 1 条，缺口摘要：1 条暂无法评估。" in message


def test_close_advice_without_valid_manifest_cannot_enter_daily_brief(
    tmp_path: Path,
) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    pd.DataFrame(
        [
            {
                "account": "lx",
                "position_lot_id": "lot-unbound",
                "symbol": "NVDA",
                "strategy_family": "sell_put",
                "option_type": "put",
                "expiration": "2026-08-21",
                "strike": 100,
                "recommendation_state": "close",
                "policy_version": "remaining_yield_capture.v3",
                "decision_basis": "strict_profit_capture_all_gates_passed",
                "decision_evidence_status": "complete",
                "evaluation_status": "priced",
                "quote_status": "priced",
            }
        ]
    ).to_csv(account_dir / "close_advice.csv", index=False)

    brief = _assemble(tmp_path)

    assert not any(
        action["action_type"] == "close_position"
        for action in brief["actions"]
    )
    assert any(
        gap.get("reason") == "close_advice_manifest_missing"
        for gap in brief["data_gaps"]
    )


def test_close_advice_mixed_account_report_cannot_enter_daily_brief(
    tmp_path: Path,
) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    common = {
        "position_lot_id": "lot-close",
        "symbol": "NVDA",
        "strategy_family": "sell_put",
        "option_type": "put",
        "expiration": "2026-08-21",
        "strike": 100,
        "recommendation_state": "close",
        "policy_version": "strict_profit_capture.v1",
        "decision_basis": "strict_profit_capture_all_gates_passed",
        "decision_evidence_status": "complete",
        "evaluation_status": "priced",
        "quote_status": "priced",
    }
    _write_close_report(
        account_dir,
        [
            {**common, "account": "lx"},
            {**common, "account": "sy", "position_lot_id": "lot-other"},
        ],
    )

    brief = _assemble(tmp_path)

    assert not any(
        action["action_type"] == "close_position"
        for action in brief["actions"]
    )
    assert any(
        gap.get("reason")
        == "close_advice_report_account_row_mismatch"
        for gap in brief["data_gaps"]
    )


def test_close_advice_loader_consumes_the_validated_csv_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application import daily_decision_brief_service as service

    account_dir = _account_dir(tmp_path)
    csv_path = account_dir / "close_advice.csv"
    original_row = {
        "account": "lx",
        "symbol": "NVDA",
        "recommendation_state": "close",
        "policy_version": "strict_profit_capture.v1",
        "decision_basis": "strict_profit_capture_all_gates_passed",
        "decision_evidence_status": "complete",
        "evaluation_status": "priced",
    }
    _write_close_report(account_dir, [original_row])
    original_reader = service.read_close_advice_report_snapshot

    def _read_then_replace(**kwargs):
        snapshot = original_reader(**kwargs)
        pd.DataFrame([{**original_row, "symbol": "TSLA"}]).to_csv(
            csv_path,
            index=False,
        )
        return snapshot

    monkeypatch.setattr(
        service,
        "read_close_advice_report_snapshot",
        _read_then_replace,
    )
    source_artifacts: list[dict[str, Any]] = []
    data_gaps: list[dict[str, Any]] = []

    rows, available = service._load_close_advice(
        path=csv_path,
        run_account_dir=account_dir,
        market="US",
        account="lx",
        run_id="run-1",
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
    )

    assert available is True
    assert [row["symbol"] for row in rows] == ["NVDA"]
    assert data_gaps == []


def test_close_advice_daily_brief_honors_ranked_account_limit(
    tmp_path: Path,
) -> None:
    from src.application.daily_decision_brief_renderer import render_full_brief

    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    close_rows = [
            {
                "account": "lx",
                "position_lot_id": f"lot-{symbol.lower()}",
                "symbol": symbol,
                "strategy_family": "sell_put",
                "option_type": "put",
                "expiration": "2026-08-21",
                "strike": strike,
                "reason": "test",
                "recommendation_state": "close",
                "policy_version": "remaining_yield_capture.v3",
                "decision_basis": "strict_profit_capture_all_gates_passed",
                "decision_evidence_status": "complete",
                "evaluation_status": "priced",
                "quote_status": "priced",
                "net_capture_ratio": capture_ratio,
                "capital_basis": strike * 100,
                "remaining_max_annualized_return": annualized,
                "all_in_close_cost": remaining_premium,
            }
            for symbol, strike, capture_ratio, remaining_premium, annualized in (
                ("SECOND", 101, 0.80, 10, 0.03),
                ("FIRST", 100, 0.95, 5, 0.08),
                ("THIRD", 102, 0.85, 20, 0.09),
            )
        ]
    _write_close_report(account_dir, close_rows)
    config = _config()
    config["close_advice"] = {
        "enabled": True,
        "max_items_per_account": 1,
    }

    brief = _assemble(tmp_path, config=config)
    close_actions = [
        item
        for item in brief["actions"]
        if item["action_type"] == "close_position"
    ]
    eligibility = {
        item["symbol"]: item["notification_eligible"]
        for item in brief["positions"]
    }
    message = render_full_brief(
        brief,
        limits={"max_close_items": 2},
    )

    assert [item["symbol"] for item in close_actions] == ["SECOND", "FIRST", "THIRD"]
    assert eligibility == {"SECOND": True, "FIRST": True, "THIRD": True}
    assert "SECOND｜CSP｜08-21 $101 Put｜建议平仓" in message
    assert "FIRST｜CSP｜08-21 $100 Put｜建议平仓" in message
    assert "THIRD｜CSP｜08-21 $102 Put｜建议平仓" not in message
    assert "汇总｜共 3 条，需处理 3 条，本消息展示 2 条。" in message
    # Standalone CLOSE quota does not remove eligible facts before Brief selection.
    assert brief["next_fixed_report_at_utc"] == "2026-07-17T15:00:00+00:00"


@pytest.mark.parametrize("sessions", [0, 2, None])
@pytest.mark.parametrize("market,option_type,symbol,spot", [
    ("US", "put", "NVDA", 120), ("HK", "call", "3690.HK", 70),
])
def test_near_expiry_hold_preserves_source_evidence_without_notification_detail(
    tmp_path: Path, sessions, market, option_type, symbol, spot,
) -> None:
    from test_strict_close_advice import _row
    from src.application.daily_decision_brief_renderer import (
        render_fixed_report_card_markdown, render_fixed_report_text,
    )

    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    if market == "HK":
        (account_dir / "nvda_sell_put_candidates_labeled.csv").rename(
            account_dir / "3690.hk_sell_put_candidates_labeled.csv"
        )
    row = _row(dte=4, bid=0.0, ask=0.01, delta=0.05 if option_type == "call" else -0.05, option_type=option_type,
               symbol=symbol, spot=spot, currency="HKD" if market == "HK" else "USD",
               remaining_trading_sessions=sessions,
               remaining_trading_sessions_min=0 if sessions is None else sessions,
               remaining_trading_sessions_max=1 if sessions is None else sessions)
    assert row["decision_basis"] == "near_expiry_far_otm_hold"
    _write_close_report(account_dir, [row], market=market)
    brief = _assemble(tmp_path, market=market)
    assert brief["positions"][0]["reason"] == row["reason"]
    assert brief["positions"][0]["delta"] == row["delta"]
    assert brief["positions"][0]["recommendation_state"] == "hold"
    for render in (render_fixed_report_card_markdown, render_fixed_report_text):
        text = render(brief)
        assert row["reason"] not in text
        assert "Delta" not in text
        assert "持仓提醒" not in text
        assert "普通持有 1 条" in text
        assert "时间待核实" not in text
        assert "核查原因" not in text
        assert "建议平仓" not in text


@pytest.mark.parametrize("missing", [{"delta": None}, {"remaining_trading_sessions": None}])
def test_missing_hold_evidence_remains_unavailable_in_brief(tmp_path: Path, missing) -> None:
    from test_strict_close_advice import _row
    from src.application.daily_decision_brief_renderer import render_fixed_report_card_markdown

    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    row = _row(**{"dte": 4, "bid": 0.0, "ask": 0.01, "delta": -0.05,
                  "remaining_trading_sessions": 2, **missing})
    assert row["recommendation_state"] == "not_evaluable"
    _write_close_report(account_dir, [row])
    brief = _assemble(tmp_path)
    assert brief["positions"][0]["reason"] == row["reason"]
    text = render_fixed_report_card_markdown(brief)
    assert "1 条暂无法评估" in text
    assert "倾向持有到期" not in text
    assert "时间待核实" not in text


def test_daily_brief_retains_all_qualified_closes_before_configured_section_limit(tmp_path: Path) -> None:
    from domain.domain.close_advice import select_close_advice_notification_rows
    from src.application.daily_decision_brief_renderer import build_daily_brief_user_view
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    rows = [{
        "account": "lx", "position_lot_id": f"lot-{index}", "symbol": f"CLOSE{index}",
        "strategy_family": "sell_put", "option_type": "put", "expiration": "2026-08-21", "strike": 100,
        "recommendation_state": "close", "policy_version": "remaining_yield_capture.v3",
        "decision_basis": "strict_profit_capture_all_gates_passed", "decision_evidence_status": "complete",
        "evaluation_status": "priced", "quote_status": "priced", "ask": 0.1, "capital_basis": 10000,
        "net_capture_ratio": 0.95, "remaining_max_annualized_return": index / 1000,
    } for index in range(7)]
    _write_close_report(account_dir, rows)
    config = _config()
    config["close_advice"] = {"enabled": True, "max_items_per_account": 1}
    brief = _assemble(tmp_path, config=config)
    assert len(select_close_advice_notification_rows(rows, max_items_per_account=1)) == 1
    assert all(row["notification_eligible"] for row in brief["positions"])
    assert len([row for row in brief["actions"] if row["action_type"] == "close_position"]) == 7
    assert len(build_daily_brief_user_view(brief, limits={"max_close_items": 6})["positions"]) == 6


@pytest.mark.parametrize("expired_roll", [False, True])
@pytest.mark.parametrize("second_currency", ["USD", "HKD"])
def test_close_group_currency_survives_source_projection_with_partial_roll_coverage(
    expired_roll: bool, second_currency: str,
) -> None:
    from copy import deepcopy

    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from src.application.daily_decision_brief_renderer import build_daily_brief_user_view
    from src.application.daily_decision_brief_service import _position_view
    from test_daily_decision_brief_renderer import _brief
    from test_tick_position_advice_views import position_row

    first = position_row(lot="a-close-roll")
    first.update(currency="USD", recommendation_state="close", evaluation_status="evaluable",
        quote_status="priced", ask=0.1, capital_basis=10000,
        remaining_max_annualized_return=0.01, net_capture_ratio=0.95)
    second = {**deepcopy(first), "position_lot_id": "b-close-only", "currency": second_currency}
    second.pop("roll_advice")
    if expired_roll:
        first["roll_advice"]["actionable_until_utc"] = "2026-07-20T13:00:00Z"
    brief = _brief()
    brief.update(candidates={}, actions=[], source_artifacts=[], positions=[
        _position_view(row, notification_eligible=True, close_actionable=True)
        for row in (first, second)
    ])
    brief = normalize_daily_decision_brief(brief)
    view = build_daily_brief_user_view(brief, limits={"max_close_items": 1})
    same_currency = second_currency == "USD"
    assert sum(row["lot_count"] for row in view["positions"]) == (2 if same_currency else 1)
    assert any("平仓子区上限" in note for note in view["selection_omissions"]) is not same_currency
    assert [row["currency"] for row in brief["positions"]] == ["USD", second_currency]


def test_partial_symbol_csv_failure_becomes_gap_without_blocking_other_actions(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "aaa_sell_put_candidates_labeled.csv").write_text('symbol,contract_symbol\n"broken', encoding="utf-8")
    pd.DataFrame([_put_row(symbol="PDD", contract="PDD_VALID")]).to_csv(
        account_dir / "pdd_sell_put_candidates_labeled.csv", index=False
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert any(item["contract_symbol"] == "PDD_VALID" for item in brief["actions"])
    assert any(
        item.get("symbol") == "AAA"
        and item.get("reason") == "candidate_fixture_parse_failed"
        for item in brief["data_gaps"]
    )


def test_partial_frozen_scope_warns_without_erasing_valid_candidate(
    tmp_path: Path,
) -> None:
    from src.application.daily_decision_brief_renderer import render_full_brief

    _account_dir(tmp_path)
    put_row = _put_row()
    call_row = _call_row(symbol="AAPL", contract="AAPL_CALL_UNAVAILABLE")
    seal_opening_candidate_snapshot(
        base=tmp_path,
        run_id="run-1",
        account="lx",
        market="US",
        physical_account={
            "status": "available",
            "logical_account": "lx",
            "futu_account_id": "12345",
            "trd_env": "REAL",
            "market": "US",
            "source": "opend",
        },
        account_config_sha256="f" * 64,
        strategy_policy_sha256="1" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[
            {
                "symbol": "NVDA",
                "strategy_mode": "put",
                "status": "completed",
            },
            {
                "symbol": "AAPL",
                "strategy_mode": "call",
                "status": "unavailable",
                "reason": "partial_data",
            },
        ],
        final_candidates={"put": [put_row], "call": []},
        candidate_evaluations={
            "put": [
                {
                    "normalized_input": put_row,
                    "opening_decision": build_candidate_decision(
                        mode="put",
                        symbol="NVDA",
                        contract_symbol=str(put_row["contract_symbol"]),
                        accepted=True,
                        normalized_input=put_row,
                    ),
                }
            ],
            "call": [
                {
                    "normalized_input": call_row,
                    "opening_decision": build_candidate_decision(
                        mode="call",
                        symbol="AAPL",
                        contract_symbol=str(call_row["contract_symbol"]),
                        accepted=False,
                        rejects=[
                            {
                                "stage": STAGE_INPUT_NORMALIZATION,
                                "reason": "input_invalid",
                                "message": "term-matched realized volatility is unavailable",
                                "metric_value": {
                                    "reason_code": "term_matched_rv_unavailable",
                                },
                                "threshold": "ready",
                            }
                        ],
                        normalized_input=call_row,
                    ),
                }
            ],
        },
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )

    brief = _assemble(tmp_path)

    assert [
        item["contract_symbol"]
        for item in brief["candidates"]["sell_put"]
    ] == ["NVDA260821P00100000"]
    assert any(
        item.get("symbol") == "AAPL"
        and item.get("strategy_family") == "covered_call"
        and item.get("reason") == "opening_candidate_strategy_partial_data"
        and item.get("reason_code") == "term_matched_rv_unavailable"
        for item in brief["data_gaps"]
    )
    assert "AAPL CC｜历史波动率数据不足，候选结果不完整" in (
        render_full_brief(brief)
    )


def test_header_only_and_empty_csv_are_readable_empty_decisions(tmp_path: Path) -> None:
    account_dir = _write_labeled_put_candidates(tmp_path, header_only=True)
    _write_close_report(account_dir, [])

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["candidates"]["sell_put"] == []
    assert not any(item["action_type"] == "resolve_data_blocker" for item in brief["actions"])


def test_all_structured_sources_unavailable_blocks_account(tmp_path: Path) -> None:
    _account_dir(tmp_path)

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    blocker = brief["actions"][0]
    assert blocker["priority"] == "P0"
    assert blocker["state"] == "blocked"
    assert "all_structured_decision_sources_unavailable" in blocker["reason"]


def test_pipeline_failure_blocks_even_when_ran_scan_and_candidate_artifact_exist(tmp_path: Path) -> None:
    _write_labeled_put_candidates(tmp_path)

    brief = _assemble(
        tmp_path,
        result=_result(ran_scan=True, reason="pipeline failed"),
        pipeline_succeeded=False,
    )

    assert brief["actionability"] == "blocked"
    assert "pipeline failed" in brief["actions"][0]["reason"]


def test_missing_capacity_suppresses_only_affected_candidate_and_blocks_when_all_requirements_missing(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    row = _put_row()
    row.pop("cash_required_cny")
    row.pop("cash_free_cny")
    pd.DataFrame([row]).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)

    brief = _assemble(tmp_path)

    assert brief["candidates"]["sell_put"][0]["contract_symbol"] == row["contract_symbol"]
    assert not any(item.get("contract_symbol") == row["contract_symbol"] for item in brief["actions"])
    assert brief["actionability"] == "blocked"
    assert any(item["reason"] == "cash_capacity_unavailable" for item in brief["data_gaps"])


def test_market_partition_excludes_other_market_rows_and_uses_market_date(tmp_path: Path) -> None:
    roots = {market: tmp_path / market.lower() for market in ("US", "HK")}
    for root in roots.values():
        account_dir = _account_dir(root)
        pd.DataFrame(
            [
                _put_row(symbol="NVDA", contract="US_NVDA"),
                _put_row(symbol="0700.HK", contract="HK_0700"),
            ]
        ).to_csv(account_dir / "mixed_sell_put_candidates_labeled.csv", index=False)

    us = _assemble(roots["US"], market="US")
    hk = _assemble(roots["HK"], market="HK")

    assert [item["contract_symbol"] for item in us["candidates"]["sell_put"]] == ["US_NVDA"]
    assert [item["contract_symbol"] for item in hk["candidates"]["sell_put"]] == ["HK_0700"]
    assert us["market_trading_date"] == "2026-07-17"
    assert hk["market_trading_date"] == "2026-07-17"
    assert us["valid_until_utc"] != hk["valid_until_utc"]


def test_prefetch_symbol_failure_is_a_local_gap_not_account_blocker(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(symbol="PDD", contract="PDD_VALID")]).to_csv(
        account_dir / "pdd_sell_put_candidates_labeled.csv", index=False
    )
    state_dir = account_dir / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "required_data_prefetch_summary.json").write_text(
        json.dumps(
            {
                "as_of_utc": "2026-07-17T13:59:00+00:00",
                "summary": {"errors": 1},
                "symbols": {"NVDA": {"status": "error", "reason": "quote unavailable"}},
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert any(item.get("symbol") == "NVDA" for item in brief["data_gaps"])
    assert any(item["contract_symbol"] == "PDD_VALID" for item in brief["actions"])


def test_canonical_prefetch_shape_projects_one_symbol_gap_without_duplicate_aggregate(
    tmp_path: Path,
) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(symbol="PDD", contract="PDD_VALID")]).to_csv(
        account_dir / "pdd_sell_put_candidates_labeled.csv",
        index=False,
    )
    state_dir = account_dir / "state"
    (state_dir / "required_data_prefetch_summary.json").write_text(
        json.dumps(
            {
                "errors": 1,
                "symbols": [
                    {"symbol": "NVDA", "status": "error"},
                    {"symbol": "PDD", "status": "ok"},
                ],
                "results": {"NVDA": "empty_chain", "PDD": "ok"},
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)
    matching = [
        item
        for item in brief["data_gaps"]
        if item.get("symbol") == "NVDA"
        and item.get("reason") == "empty_chain"
    ]

    assert len(matching) == 1
    assert not any(
        item.get("reason") == "required_data_prefetch_errors"
        for item in brief["data_gaps"]
    )


def test_successfully_fetched_prefetch_symbols_do_not_create_data_gaps(
    tmp_path: Path,
) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(symbol="PDD", contract="PDD_VALID")]).to_csv(
        account_dir / "pdd_sell_put_candidates_labeled.csv",
        index=False,
    )
    state_dir = account_dir / "state"
    (state_dir / "required_data_prefetch_summary.json").write_text(
        json.dumps(
            {
                "errors": 0,
                "symbols": [
                    {"symbol": "GOOGL", "status": "fetched"},
                    {"symbol": "NVDA", "status": "fetched"},
                ],
                "results": {"GOOGL": "ok", "NVDA": "ok"},
            }
        ),
        encoding="utf-8",
    )

    brief = _assemble(tmp_path)

    assert not any(
        item.get("source") == "required_data_prefetch_summary"
        and item.get("symbol") in {"GOOGL", "NVDA"}
        for item in brief["data_gaps"]
    )


@pytest.mark.parametrize(
    "symbol_cfg",
    [
        {"symbol": "NVDA", "combo_yield": {"enabled": True, "variant": "sp_lc"}},
        {"symbol": "NVDA", "combo_yield": {"enabled": False, "variant": "cc_lp"}},
        {"symbol": "0700.HK", "combo_yield": {"enabled": True, "variant": "cc_lp"}},
    ],
)
def test_cc_lp_snapshot_is_not_required_without_enabled_current_market_cc_lp(
    tmp_path: Path,
    symbol_cfg: dict,
) -> None:
    _write_labeled_put_candidates(tmp_path)
    config = _config()
    config["symbols"] = [symbol_cfg]

    brief = _assemble(tmp_path, config=config)

    assert not any(
        item.get("reason")
        in {"cc_lp_snapshot_unavailable", "cc_lp_snapshot_market_mismatch"}
        for item in brief["data_gaps"]
    )


@pytest.mark.parametrize(
    "config_overlay",
    [
        {
            "symbols": [
                {
                    "symbol": "NVDA",
                    "combo_yield": {"enabled": True, "variant": "cc_lp"},
                }
            ]
        },
        {
            "templates": {
                "cc_lp_base": {
                    "combo_yield": {"enabled": True, "variant": "cc_lp"},
                }
            },
            "symbols": [{"symbol": "NVDA", "use": "cc_lp_base"}],
        },
    ],
)
def test_cc_lp_applicability_comes_from_terminal_manifest_not_live_config(
    tmp_path: Path,
    config_overlay: dict,
) -> None:
    _write_labeled_put_candidates(tmp_path)
    config = _config()
    config.update(config_overlay)

    brief = _assemble(tmp_path, config=config)

    assert not any(
        item.get("variant") == "cc_lp"
        for item in brief["data_gaps"]
    )


def test_symbol_override_can_disable_template_cc_lp_snapshot_requirement(
    tmp_path: Path,
) -> None:
    _write_labeled_put_candidates(tmp_path)
    config = _config()
    config["templates"] = {
        "cc_lp_base": {
            "combo_yield": {"enabled": True, "variant": "cc_lp"},
        }
    }
    config["symbols"] = [
        {
            "symbol": "NVDA",
            "use": "cc_lp_base",
            "combo_yield": {"enabled": False},
        }
    ]

    brief = _assemble(tmp_path, config=config)

    assert not any(
        item.get("reason")
        in {"cc_lp_snapshot_unavailable", "cc_lp_snapshot_market_mismatch"}
        for item in brief["data_gaps"]
    )


def test_status_index_treats_completed_zero_as_available_with_partial_failure(
    tmp_path: Path,
) -> None:
    from src.application.strategy_scan_status import publish_strategy_scan_status

    account_dir = _account_dir(tmp_path)
    pd.DataFrame(columns=["symbol", "contract_symbol"]).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )
    (account_dir / "nvda_sell_call_candidates.csv").write_bytes(b"\n")
    publish_strategy_scan_status(
        report_dir=account_dir,
        run_id="run-1",
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="sell_put",
        status="completed",
        candidate_count=0,
    )
    publish_strategy_scan_status(
        report_dir=account_dir,
        run_id="run-1",
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="covered_call",
        status="unavailable",
        reason="empty_chain",
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["status"] == "degraded"
    assert not any(
        "candidate_strategy_execution_failed" in str(item.get("reason"))
        for item in brief["actions"]
    )
    assert any(
        item.get("strategy_family") == "covered_call"
        and item.get("reason") == "empty_chain"
        for item in brief["data_gaps"]
    )


def test_sell_put_conflict_uses_only_labeled_candidates(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    labeled_rows = [
        _put_row(symbol="0700.HK", contract="0700_P430", annualized=0.18),
        _put_row(symbol="0700.HK", contract="0700_P440", annualized=0.20),
    ]
    raw_rows = [
        *labeled_rows,
        _put_row(symbol="0700.HK", contract="0700_P450_RAW_ONLY", annualized=0.99),
    ]
    pd.DataFrame(labeled_rows).to_csv(account_dir / "0700_sell_put_candidates_labeled.csv", index=False)
    pd.DataFrame(raw_rows).to_csv(account_dir / "0700_sell_put_candidates.csv", index=False)

    brief = _assemble(tmp_path, market="HK")

    assert [
        item["contract_symbol"]
        for item in brief["candidates"]["sell_put"]
    ] == ["0700_P430", "0700_P440"]
    assert {item["contract_symbol"] for item in brief["actions"] if item.get("contract_symbol")} == {
        "0700_P430",
        "0700_P440",
    }
    assert "0700_P450_RAW_ONLY" not in json.dumps(brief, sort_keys=True)
    from src.application.daily_decision_brief_renderer import render_full_brief

    assert "0700_P450_RAW_ONLY" not in render_full_brief(brief)
    assert "有效行动 2 条" in brief["strategy_summary"]
    assert "候选证据：CSP 2，CC 0" in brief["strategy_summary"]
    assert "Combo Yield" not in brief["strategy_summary"]
    assert not any(item["path"].endswith("_sell_put_candidates.csv") for item in brief["source_artifacts"])


def test_sell_put_controlled_newline_is_authoritative_empty(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_bytes(b"\n")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["candidates"]["sell_put"] == []
    assert not any(
        item.get("strategy_family") == "sell_put" and item["reason"] == "csv_unavailable"
        for item in brief["data_gaps"]
    )


def test_sell_put_controlled_crlf_is_authoritative_empty(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_bytes(b"\r\n")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["candidates"]["sell_put"] == []
    assert not any(
        item.get("strategy_family") == "sell_put" and item["reason"] == "csv_unavailable"
        for item in brief["data_gaps"]
    )


def test_legacy_header_shape_does_not_define_snapshot_availability(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_text("symbol,annualized\n", encoding="utf-8")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["candidates"]["sell_put"] == []
    assert any(
        item["kind"] == "opening_candidate_snapshot"
        for item in brief["source_artifacts"]
    )


def test_sell_put_zero_byte_is_malformed_not_empty(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_bytes(b"")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    assert any(
        item["strategy_family"] == "sell_put"
        and item["reason"] == "opening_candidate_strategy_data_unavailable"
        for item in brief["data_gaps"]
    )


def test_sell_put_unrecognized_whitespace_is_malformed_not_empty(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_bytes(b"  ")

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    assert any(
        item["strategy_family"] == "sell_put"
        and item["reason"] == "opening_candidate_strategy_data_unavailable"
        for item in brief["data_gaps"]
    )


def test_sell_put_raw_only_artifact_reports_canonical_missing_without_fallback(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(contract="RAW_ONLY")]).to_csv(
        account_dir / "nvda_sell_put_candidates.csv", index=False
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    assert brief["candidates"]["sell_put"] == []
    assert "RAW_ONLY" not in json.dumps(brief, sort_keys=True)
    assert any(
        item.get("kind") == "candidate_snapshot_manifest"
        for item in brief["source_artifacts"]
    )
    assert not any(
        item.get("kind") == "opening_candidate_snapshot"
        for item in brief["source_artifacts"]
    )


def test_sell_put_failure_preserves_covered_call_action_and_degrades_status(tmp_path: Path) -> None:
    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_text(
        'symbol,contract_symbol\n"broken', encoding="utf-8"
    )
    pd.DataFrame([_call_row(contract="NVDA_CALL_VALID")]).to_csv(
        account_dir / "nvda_sell_call_candidates.csv", index=False
    )

    brief = _assemble(tmp_path)

    assert brief["actionability"] == "live_actionable"
    assert brief["status"] == "degraded"
    assert brief["candidates"]["sell_put"] == []
    assert any(item.get("contract_symbol") == "NVDA_CALL_VALID" for item in brief["actions"])
    assert any(
        item["strategy_family"] == "sell_put"
        and item["reason"] == "opening_candidate_strategy_data_unavailable"
        for item in brief["data_gaps"]
    )


def _failed_strategy_fixture(account_dir, *symbols):
    from src.application.strategy_scan_status import publish_strategy_scan_status
    for symbol in symbols:
        (account_dir / f"{symbol.lower()}_sell_put_candidates_labeled.csv").write_text("\n")
        publish_strategy_scan_status(report_dir=account_dir, run_id="run-1", account="lx",
            market="US", symbol=symbol, strategy_family="sell_put", status="failed", reason="sell_put_scan_failed")


def test_strategy_step_failure_trace_blocks_false_normal_empty_result(tmp_path: Path) -> None:
    from src.application.strategy_scan_failures import append_strategy_scan_failure

    account_dir = _account_dir(tmp_path)
    (account_dir / "nvda_sell_put_candidates_labeled.csv").write_bytes(b"\n")
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="NVDA",
        strategy_family="sell_put",
        error=RuntimeError("scanner crashed"),
    )

    _failed_strategy_fixture(account_dir, "NVDA")
    brief = _assemble(tmp_path)

    assert brief["actionability"] == "blocked"
    assert "candidate_strategy_execution_failed" in brief["actions"][0]["reason"]
    assert any(
        item["strategy_family"] == "sell_put"
        and item["reason"] == "strategy_step_failed"
        and item["error_type"] == "RuntimeError"
        for item in brief["data_gaps"]
    )


def test_strategy_step_failure_preserves_other_candidates_and_warns_user(tmp_path: Path) -> None:
    from src.application.strategy_scan_failures import append_strategy_scan_failure
    from src.application.daily_decision_brief_renderer import render_fixed_report

    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(contract="STALE_PUT")]).to_csv(
        account_dir / "nvda_sell_put_candidates_labeled.csv",
        index=False,
    )
    pd.DataFrame([_call_row(contract="NVDA_CALL_VALID")]).to_csv(
        account_dir / "nvda_sell_call_candidates.csv",
        index=False,
    )
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="NVDA",
        strategy_family="sell_put",
        error=RuntimeError("scanner crashed"),
    )

    _failed_strategy_fixture(account_dir, "NVDA")
    brief = _assemble(tmp_path)
    message = render_fixed_report(brief)

    assert brief["actionability"] == "live_actionable"
    assert brief["status"] == "degraded"
    assert any(item.get("contract_symbol") == "NVDA_CALL_VALID" for item in brief["actions"])
    assert not any(item.get("contract_symbol") == "STALE_PUT" for item in brief["actions"])
    assert brief["candidates"]["sell_put"] == []
    assert "NVDA CSP 扫描失败，本轮无结果" in message
    assert "补充｜NVDA CSP 扫描失败，未纳入本轮候选" not in message
    assert message.count("NVDA CSP 扫描失败") == 1
    assert "本轮结果不完整" not in message
    assert "NVDA_CALL_VALID" not in message
    assert "CC" in message


def test_strategy_step_failure_reminders_list_each_failed_symbol(tmp_path: Path) -> None:
    from src.application.strategy_scan_failures import append_strategy_scan_failure
    from src.application.daily_decision_brief_renderer import render_fixed_report

    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_call_row(contract="NVDA_CALL_VALID")]).to_csv(
        account_dir / "nvda_sell_call_candidates.csv", index=False
    )
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="SPCX",
        strategy_family="sell_put",
        error=RuntimeError("rv missing"),
    )
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="XYZ",
        strategy_family="sell_put",
        error=RuntimeError("scanner crashed"),
    )
    # Duplicate rows for the same symbol+family collapse into one reminder.
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="SPCX",
        strategy_family="sell_put",
        error=RuntimeError("rv missing again"),
    )

    _failed_strategy_fixture(account_dir, "SPCX", "XYZ")
    brief = _assemble(tmp_path)
    message = render_fixed_report(brief)

    assert message.count("SPCX、XYZ CSP 扫描失败，本轮无结果") == 1
    assert "补充｜SPCX、XYZ CSP 扫描失败，未纳入本轮候选" not in message
    assert "本轮结果不完整" not in message


def test_strategy_step_failure_empty_summary_points_to_reminders(tmp_path: Path) -> None:
    from src.application.strategy_scan_failures import append_strategy_scan_failure
    from src.application.daily_decision_brief_renderer import (
        build_daily_brief_user_view,
    )

    account_dir = _account_dir(tmp_path)
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="SPCX",
        strategy_family="sell_put",
        error=RuntimeError("rv missing"),
    )
    append_strategy_scan_failure(
        report_dir=account_dir,
        symbol="XYZ",
        strategy_family="sell_put",
        error=RuntimeError("scanner crashed"),
    )

    _failed_strategy_fixture(account_dir, "SPCX", "XYZ")
    brief = _assemble(tmp_path)
    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report")

    assert (
        view["candidate_empty_summary"]
        == "本轮扫描未全部完成，候选结果不完整。"
    )
    assert "SPCX、XYZ CSP 扫描失败，本轮无结果" in view["reminders"]
    assert not any("本轮结果不完整" in item for item in view["reminders"])


@pytest.mark.parametrize("quote_time,price", [(None,2.1),("bad-time",2.1),("2026-07-31T14:00:00Z",None),
    ("2026-07-31T14:00:00Z",float("nan")),("2026-07-31T14:00:00Z",2.15)])
def test_wheel_suggestion_requires_original_price_and_quote_time(monkeypatch, quote_time, price):
    from src.application import daily_decision_brief_service as service
    monkeypatch.setattr(service, "validate_wheel_candidate_snapshot", lambda *a, **k: None)
    coverage = {"status": "partial", "target_shares":300,"committed_shares":100,"reserved_shares":0,
        "available_shares":200,"reason_codes":[]}
    final = {"sell_limit":price,"price_tick":0.05,"bid":2.10,"ask":2.15,"mid":2.125,
        "quote_observed_at_utc":quote_time,"quote_update_time":None,"currency":"USD","multiplier":100,
        "fee_basis":"estimated","granted_contracts":2,"strike":110,"expiration":"2026-08-21"}
    gaps=[]
    views, candidates, available = service._load_wheel_snapshot_family(run_id="run",account="lx",market="US",
        source_artifacts=[],data_gaps=gaps,snapshot={"batches":[{"symbol":"NVDA","coverage":coverage,
            "shares_remaining":300,"granted_contracts":2,"final_candidate":final}]})
    assert available and views[0]["coverage"] == coverage
    if quote_time == "2026-07-31T14:00:00Z" and price == 2.15:
        assert len(candidates) == 1 and views[0]["recommended_contracts"] == 2
        assert all(views[0][key] == final[key] for key in final if key not in {"mid"})
        assert not gaps
    else:
        assert not candidates and views[0]["recommended_contracts"] == 0
        assert gaps[0]["reason"] == "wheel_suggested_price_unavailable"


def test_daily_brief_funds_do_not_offer_explicitly_stale_broker_cash() -> None:
    from src.application.daily_decision_brief_service import _build_funds
    gaps: list[dict[str, Any]] = []
    funds, cash_reliable = _build_funds(
        portfolio_context=cash_portfolio({
            "as_of_utc": "2026-09-30T03:00:00+00:00", "cash_by_currency": {"HKD": 100_000},
            "cash_balance_reliable": True, "cash_source_observation_status": "stale",
        }),
        option_positions_context={
            "as_of_utc": "2026-09-30T03:00:00+00:00", "cash_secured_total_by_ccy": {},
            "cash_secured_total_cny": 0, "cash_secured_unavailable_by_symbol": {},
        },
        data_gaps=gaps,
    )
    assert cash_reliable is False
    assert funds["available"] is False
    assert funds["option_opening_available_by_currency"] == {}
    assert funds["cash_total_cny"] is None
    assert funds["cash_total_by_currency"] == {}


def test_funds_require_every_needed_pair_but_cny_zero_needs_no_fx(monkeypatch) -> None:
    from src.application.daily_decision_brief_service import _build_funds
    from src.infrastructure import exchange_rates as fx

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 2, 1, 43, tzinfo=timezone.utc))
    pair = {
        "rate": 0.92, "source": "tencent_quote",
        "quote_at_utc": "2026-09-30T07:00:00+00:00",
        "observed_at_utc": "2026-09-30T07:01:00+00:00",
    }
    options = {
        "as_of_utc": "2026-10-02T01:43:00+00:00",
        "decision_snapshot_status": "trusted",
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
        "exchange_rates": {"pairs": {"HKDCNY": pair}},
    }
    portfolio = cash_portfolio({"as_of_utc": options["as_of_utc"], "cash_by_currency": {"HKD": 100, "USD": -1}})
    funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=options, data_gaps=[])
    assert funds["cash_total_cny"] is None
    assert funds["option_opening_available_cny"] is None
    assert funds["option_opening_available_by_currency"] == {"HKD": 100.0, "USD": -1.0}
    assert "USD/CNY" in funds["cash_total_cny_unavailable_reason"]
    assert funds["fx_pairs"]["HKDCNY"]["quality"] == "holiday_carried"

    portfolio["cash_by_currency"] = {"CNY": 0}
    funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=options, data_gaps=[])
    assert funds["cash_total_cny"] == 0.0
    assert funds["option_opening_available_cny"] == 0.0

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 8, 2, 0, tzinfo=timezone.utc))
    portfolio["cash_by_currency"] = {"HKD": 100}
    funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=options, data_gaps=[])
    assert funds["cash_total_cny"] is None
    assert funds["fx_pairs"]["HKDCNY"]["reason"] == "trading_session_gap"

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 9, 30, 7, 5, tzinfo=timezone.utc))
    funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=options, data_gaps=[])
    assert funds["cash_total_cny"] == pytest.approx(92.0)
    assert funds["fx_pairs"]["HKDCNY"]["quality"] == "fresh"


def test_funds_reject_conflicting_run_fx_hashes(monkeypatch) -> None:
    from src.application.daily_decision_brief_service import _build_funds
    from src.infrastructure import exchange_rates as fx

    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 2, 1, 43, tzinfo=timezone.utc))
    observation = {"pairs": {"HKDCNY": {
        "rate": 0.92, "source": "tencent_quote",
        "quote_at_utc": "2026-09-30T07:00:00+00:00",
        "observed_at_utc": "2026-09-30T07:01:00+00:00",
    }}}
    funds, _ = _build_funds(
        portfolio_context=cash_portfolio({
            "as_of_utc": "2026-10-02T01:43:00+00:00", "cash_by_currency": {"HKD": 100},
            "exchange_rates": observation, "fx_snapshot_sha256": "a" * 64,
        }),
        option_positions_context={
            "as_of_utc": "2026-10-02T01:43:00+00:00", "cash_secured_total_by_ccy": {},
            "cash_secured_unavailable_by_symbol": {}, "exchange_rates": observation,
            "prepared_authority": {"run_fx_snapshot_sha256": "b" * 64},
        },
        data_gaps=[],
    )
    assert funds["cash_total_cny"] is None
    assert funds["cash_total_cny_unavailable_reason"] == "批次汇率快照不一致"
    assert funds["fx_pairs"] == {}


def test_diagnostic_failure_log_cannot_erase_healthy_sealed_results(tmp_path):
    from src.application.strategy_scan_failures import append_strategy_scan_failure
    account_dir = _account_dir(tmp_path)
    pd.DataFrame([_put_row(contract="HEALTHY_PUT")]).to_csv(account_dir / "nvda_sell_put_candidates_labeled.csv", index=False)
    _assemble(tmp_path)
    append_strategy_scan_failure(report_dir=account_dir, symbol="NVDA", strategy_family="sell_put", error=RuntimeError("late diagnostic"))
    brief = _assemble(tmp_path)
    assert any(row.get("contract_symbol") == "HEALTHY_PUT" for row in brief["actions"])
    assert not any(row.get("reason") == "strategy_step_failed" for row in brief["data_gaps"])


def test_wheel_gap_deduplication_preserves_directions():
    from src.application.daily_decision_brief_service import _append_strategy_status_gaps, _dedupe_gaps
    gaps = []
    _append_strategy_status_gaps({"run_id": "run-1", "account": "lx", "items": [
        {"market": "US", "symbol": "NVDA", "strategy_family": "wheel", "candidate_owner": "wheel",
         "direction": direction, "status": "failed", "reason": "wheel_scan_failed"} for direction in ("call", "put")]},
        run_id="run-1", account="lx", market="US", data_gaps=gaps)
    assert {gap["direction"] for gap in _dedupe_gaps(gaps)} == {"call", "put"}


@pytest.mark.parametrize("source", ["missing", "invalid", "corrupt_manifest", "foreign_account", "wrong_run",
                                    "empty", "disabled", "disabled_leftover", "omitted"])
def test_close_source_state_survives_assembly_and_both_renderers(tmp_path, source):
    from src.application.daily_decision_brief_renderer import (
        build_daily_brief_user_view, render_fixed_report_card_markdown, render_fixed_report_text,
    )
    account_dir = _write_labeled_put_candidates(tmp_path)
    config = _config()
    if source in {"empty", "corrupt_manifest", "foreign_account", "wrong_run"}:
        _write_close_report(account_dir, [])
        manifest = account_dir / "close_advice.manifest.json"
        if source == "corrupt_manifest":
            manifest.write_text("{broken")
        elif source in {"foreign_account", "wrong_run"}:
            payload = json.loads(manifest.read_text())
            payload["accounts" if source == "foreign_account" else "run_id"] = ["other"] if source == "foreign_account" else "other"
            manifest.write_text(json.dumps(payload))
    elif source == "disabled_leftover":
        _write_close_report(account_dir, [{"account": "lx", "symbol": "NVDA", "market": "US",
            "option_type": "put", "position_lot_id": "disabled-lot", "recommendation_state": "hold"}])
    elif source == "invalid":
        (account_dir / "close_advice.csv").write_text("account,symbol\nlx,NVDA\n")
    if source.startswith("disabled"):
        config["close_advice"]["enabled"] = False
    elif source == "omitted":
        config.pop("close_advice")
    brief = _assemble(tmp_path, config=config)
    assert brief["candidates"]["sell_put"]
    gaps = [gap for gap in brief["data_gaps"] if gap.get("strategy_family") == "close_advice"]
    unavailable = source in {"missing", "invalid", "corrupt_manifest", "foreign_account", "wrong_run"}
    assert bool(gaps) is unavailable
    view = build_daily_brief_user_view(brief)
    assert view["position_source_unavailable"] is unavailable
    assert view["position_total"] == 0
    if source in {"disabled", "disabled_leftover", "omitted"}:
        assert next(row for row in brief["source_artifacts"] if row["kind"] == "close_advice")["status"] == "disabled"
    for render in (render_fixed_report_text, render_fixed_report_card_markdown):
        message = render(brief)
        if unavailable:
            assert "暂无法评估（证据不足）" in message
            assert "暂无操作建议" not in message
            assert "汇总｜共 0 条" not in message
        else:
            assert "暂无操作建议" in message


def test_brief_rechecks_ledger_before_rendering_funds(tmp_path, monkeypatch):
    from dataclasses import replace

    from domain.domain.portfolio_scope import portfolio_scope_id
    from src.application import daily_decision_brief_service as service
    from src.application.daily_decision_brief_renderer import select_daily_brief_notification
    from src.application.multi_account_tick import _prepare_tick_notification_sources
    from tests.test_daily_decision_brief_notification_flow import _request
    from src.application.ledger import api, store_resolution
    from src.application.ledger.manual_trades import persist_manual_open_event
    from src.application.trades.close_reason_reconciliation import reconcile_lifecycle_close_reason
    from src.infrastructure import exchange_rates as fx
    from tests import test_settlement_observation as settlement

    code = "HK.TCH260821P320000"
    contract = settlement.ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="0700.HK", option_type="put",
        strike=320, expiration_ymd=settlement.EXPIRATION_YMD,
    )
    event = settlement.TradeEvent(
        event_id="open-1", event_type="open", event_time_ms=1_700_000_000_000,
        contract_key=contract, contracts=1, price=2, currency="HKD", source="test",
        multiplier=100, lot_id="lot-1", raw_payload={"fields": {"side": "short"}},
    )
    repo, case, policy, _ = settlement._repo_with_pending_case(
        tmp_path, symbol="0700.HK", market="HK", option_code=code, opening_event=event,
    )
    persist_manual_open_event(
        repo, broker="富途", account="lx", symbol="0700.HK", option_type="put",
        side="short", contracts=8, currency="HKD", strike=335, multiplier=100,
        expiration_ymd="2027-08-20", premium_per_share=2, opened_at_ms=1_700_000_001_000,
    )
    monkeypatch.setattr(store_resolution, "build_effective_env", lambda: {})
    monkeypatch.setattr(store_resolution, "LEDGER_DB_RELATIVE_PATH", Path("ledger.sqlite3"))
    config = _config(timezone_name="Asia/Hong_Kong")
    config["portfolio"] = {"data_config": "../portfolio.runtime.json"}
    now_ms = int(policy["settlement_deadline_ms"])
    settlement._bootstrap_current_decision_shadow(repo, now_ms=now_ms)
    snapshot = api.decision_state_snapshot(repo, account="lx", portfolio_scope_id=portfolio_scope_id("lx"))
    old = api.build_position_risk_context([], broker="富途", account="lx", decision_snapshot=snapshot)
    assert old["cash_secured_pending_by_symbol_by_ccy"] == {"0700.HK": {"HKD": 32_000}}
    assert old["cash_secured_total_by_ccy"] == {"HKD": 300_000}
    monkeypatch.setattr(fx, "_utc_now", lambda: datetime(2026, 10, 2, 1, 43, tzinfo=timezone.utc))
    old["prepared_authority"] = {"run_fx_snapshot_sha256": "a" * 64}
    old["exchange_rates"] = {"pairs": {
        pair: {"rate": rate, "source": "tencent_quote", "quote_at_utc": "2026-09-30T07:00:00+00:00",
               "observed_at_utc": "2026-09-30T07:01:00+00:00"}
        for pair, rate in (("USDCNY", 7.0), ("HKDCNY", 0.9))
    }}
    state = _write_labeled_put_candidates(tmp_path, header_only=True) / "state"
    (state.parent / "nvda_sell_put_candidates_labeled.csv").rename(state.parent / "0700.hk_sell_put_candidates_labeled.csv")
    path = state / "option_positions_context.json"
    path.write_text(json.dumps(old))
    (state / "portfolio_context.json").write_text(json.dumps(cash_portfolio({
        "as_of_utc": "2026-07-17T13:59:00+00:00", "cash_by_currency": {"HKD": 480_000},
        "fx_snapshot_sha256": "a" * 64,
    })))
    with monkeypatch.context() as unchanged:
        unchanged.setattr(service, "build_position_risk_context", lambda *a, **kw: pytest.fail("redundant refresh"))
        assert service._brief_position_context(base=tmp_path, config={}, account="lx", context=old) is old

    gateway = settlement._Gateway()
    gateway.history_deal_rows[0]["code"] = code
    observation = settlement._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case["case_id"], gateway=gateway, now_ms=now_ms,
    )
    result = reconcile_lifecycle_close_reason(
        repo, case_id=case["case_id"], now_ms=now_ms, observation=observation, apply_changes=True,
    )
    assert result["decision"]["close_reason"] == "expiration_no_settlement"

    _materialize_opening_snapshot_fixture(tmp_path, market="HK")
    _materialize_combo_snapshot_fixture(tmp_path, market="HK")
    _materialize_candidate_bundle_fixture(tmp_path)
    request = _request(tmp_path, run_id="run-1", markets_to_run=("HK",), config=config, no_send=True).request
    request = replace(request, cfg_path=tmp_path / "configs" / "config.hk.json")
    source = _prepare_tick_notification_sources(request, {}).sources[("lx", "HK")]
    brief = source["persisted"]["brief"]
    funds = brief["funds"]
    # Ban pairing stale frozen cash with refreshed ledger positions.
    assert funds["cash_total_by_currency"] == {"HKD": 480_000}
    assert funds["cash_total_reliable"] is True
    assert funds["option_opening_reliable"] is False
    assert funds["reason"] == "cash_position_snapshot_mismatch"
    assert funds["cash_secured_total_cny"] is None
    assert funds["option_opening_available_cny"] is None
    assert funds["option_opening_available_by_currency"] == {}
    assert any(
        gap.get("scope") == "funds" and gap.get("reason") == "cash_position_snapshot_mismatch"
        for gap in brief.get("data_gaps") or []
    )
    assert funds["fx_snapshot_sha256"] == "a" * 64
    assert path.read_text() == json.dumps(old)


@pytest.mark.parametrize("failure", ["read", "untrusted", "mismatch"])
def test_brief_rechecks_ledger_failure_keeps_cash_only(tmp_path, monkeypatch, failure):
    from src.application import daily_decision_brief_service as service

    path = _write_labeled_put_candidates(tmp_path, header_only=True) / "state" / "option_positions_context.json"
    old = json.loads(path.read_text())
    old.update(decision_state_fingerprint="old", filters={"account": "lx", "broker": "富途"},
               open_positions_min=[], cash_secured_pending_by_symbol_by_ccy={"0700.HK": {"HKD": 32_000}})
    path.write_text(json.dumps(old))

    calls = []

    def read(**kwargs):
        calls.append("read")
        if failure == "read":
            raise OSError("unavailable")
        return None, {"lx": {
            "normalized_account": "lx", "snapshot_status": "untrusted" if failure == "untrusted" else "trusted",
            "decision_state_fingerprint": "new", "source_observed_at": old["as_of_utc"],
        }}

    def project(*args, **kwargs):
        calls.append("projection")
        raise AssertionError("stale cash must never pair with rebuilt positions")

    monkeypatch.setattr(service, "read_position_query_ledger", read)
    monkeypatch.setattr(service, "build_position_risk_context", project)
    brief = _assemble(tmp_path)
    assert calls == ["read"]
    funds = brief["funds"]
    assert funds["cash_total_reliable"] is True
    assert funds["option_opening_reliable"] is False
    assert funds["option_opening_available_by_currency"] == {}
    assert funds["cash_secured_total_cny"] is funds["option_opening_available_cny"] is None
    assert funds["cash_secured_pending_by_symbol_by_ccy"] == {}
    expected_reason = "cash_position_snapshot_mismatch" if failure == "mismatch" else "option_cash_secured_unavailable"
    assert funds["reason"] == expected_reason


@pytest.mark.parametrize(
    "direction,field,other_field,raw_value,expected",
    [
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", 0.184, 0.184),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", 0.0, 0.0),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", -0.052, -0.052),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", "0.215", 0.215),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", None, None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", True, None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", False, None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", "bad", None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", float("nan"), None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", float("inf"), None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", float("-inf"), None),
        ("call", "annualized_net_premium_return", "annualized_net_return_on_cash_basis", "inf", None),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", 0.225, 0.225),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", 0.0, 0.0),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", -0.031, -0.031),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", None, None),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", True, None),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", "nan", None),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", float("nan"), None),
        ("put", "annualized_net_return_on_cash_basis", "annualized_net_premium_return", float("inf"), None),
    ],
)
def test_load_wheel_snapshot_forwards_direction_annualized_return_fail_closed(
    monkeypatch,
    direction: str,
    field: str,
    other_field: str,
    raw_value: Any,
    expected: float | None,
) -> None:
    from src.application import daily_decision_brief_service as service

    monkeypatch.setattr(
        service,
        "validate_wheel_candidate_snapshot",
        lambda *_args, **_kwargs: None,
    )
    final_candidate: dict[str, Any] = {
        "candidate_id": f"{direction}-1",
        "sell_limit": 5.3,
        "quote_observed_at_utc": "2026-07-31T14:00:00Z",
        "expiration": "2026-08-21",
        "strike": 100,
        "currency": "HKD",
        other_field: 0.99,  # Opposite-direction field must never leak across directions.
    }
    if raw_value is not None:
        final_candidate[field] = raw_value
    if direction == "call":
        final_candidate["candidate_call_net_premium"] = 5301.0
    else:
        final_candidate["candidate_put_net_premium"] = 5301.0

    batches, candidates, available = service._load_wheel_snapshot_family(
        run_id="run-1",
        account="lx",
        market="HK",
        source_artifacts=[],
        data_gaps=[],
        snapshot={
            "schema_version": "wheel_candidate_snapshot.v3",
            "market": "HK",
            "snapshot_hash": "a" * 64,
            "content_sha256": "b" * 64,
            "batches": [
                {
                    "wheel_branch_id": f"{direction}-branch-1",
                    "stock_lot_id": "lot-1" if direction == "call" else None,
                    "direction": direction,
                    "symbol": "0700.HK",
                    "shares_remaining": 1000 if direction == "call" else None,
                    "remaining_contracts": 10 if direction == "put" else 0,
                    "currency": "HKD",
                    "phase": "ready",
                    "granted_contracts": 10,
                    "final_candidate": final_candidate,
                }
            ],
        },
    )

    assert available is True
    assert len(batches) == 1
    assert len(candidates) == 1
    assert batches[0][field] == expected
    assert batches[0][other_field] is None


def test_load_wheel_snapshot_without_final_candidate_sets_annualized_none(monkeypatch) -> None:
    from src.application import daily_decision_brief_service as service

    monkeypatch.setattr(
        service,
        "validate_wheel_candidate_snapshot",
        lambda *_args, **_kwargs: None,
    )
    batches, candidates, available = service._load_wheel_snapshot_family(
        run_id="run-1",
        account="lx",
        market="US",
        source_artifacts=[],
        data_gaps=[],
        snapshot={
            "schema_version": "wheel_candidate_snapshot.v3",
            "market": "US",
            "snapshot_hash": "a" * 64,
            "content_sha256": "b" * 64,
            "batches": [
                {
                    "wheel_branch_id": "call-branch-none",
                    "stock_lot_id": "lot-none",
                    "direction": "call",
                    "symbol": "NVDA",
                    "shares_remaining": 100,
                    "currency": "USD",
                    "phase": "ready",
                    "granted_contracts": 0,
                    "final_candidate": None,
                }
            ],
        },
    )

    assert available is True
    assert candidates == []
    assert batches[0]["annualized_net_premium_return"] is None
    assert batches[0]["annualized_net_return_on_cash_basis"] is None


def _real_opening_candidate_for_brief(
    *,
    mode: str,
    contract_symbol: str,
    expiration: str,
    dte: int,
    strike: float,
    bid: float = 2.0,
    ask: float = 2.2,
    earnings_evidence: dict[str, Any] | None = None,
    max_spread_ratio: float = 0.40,
    require_earnings_evidence: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from domain.domain.engine.candidate_engine import (
        calculate_opening_candidate_metrics,
        evaluate_opening_candidate_policy,
    )

    now = datetime(2026, 7, 17, 14, 0, 0, tzinfo=timezone.utc)
    raw: dict[str, Any] = {
        "symbol": "NVDA",
        "market": "US",
        "currency": "USD",
        "option_type": mode,
        "contract_symbol": contract_symbol,
        "expiration": expiration,
        "dte": dte,
        "strike": strike,
        "spot": 120.0,
        "bid": bid,
        "ask": ask,
        "price_tick": 0.01,
        "multiplier": 100,
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "delta": -0.20 if mode == "put" else 0.20,
        "delta_source": "opend_market_snapshot.option_delta",
        "delta_unit": "fraction",
        "implied_volatility": 0.42,
        "term_matched_rv": 0.30,
        "term_matched_rv_status": "ok",
        "open_interest": 500,
        "volume": 50,
        "underlier_observation_status": "ready",
        "opening_contract_status": "ready",
        "option_standard_type": "STANDARD",
        "stock_owner": "US.NVDA",
        "spot_observed_at_utc": "2026-07-17T13:59:30+00:00",
        "snapshot_received_at_utc": "2026-07-17T13:59:40+00:00",
        "decision_now_utc": now.isoformat(),
        **(
            {"cash_required_cny": 10_000.0, "cash_free_cny": 30_000.0, "max_new_contracts": 3}
            if mode == "put"
            else {
                "avg_cost": 100.0,
                "shares_total": 300,
                "shares_can_sell": 300,
                "shares_locked": 0,
                "shares_available_for_cover": 300,
                "covered_contracts_available": 3,
                "max_new_contracts": 3,
                "is_fully_covered_available": True,
            }
        ),
    }
    metrics = calculate_opening_candidate_metrics(
        raw,
        mode=mode,
        avg_cost=100.0 if mode == "call" else None,
        cny_per_currency_unit=7.2,
        now_utc=now,
    )
    row = {**raw, **metrics}
    if earnings_evidence is not None:
        row.update(earnings_evidence)
    else:
        row.update(_earnings_evidence(expiration=expiration), earnings_snapshot_hash="e" * 64)
    decision = evaluate_opening_candidate_policy(
        row,
        mode=mode,
        min_dte=1,
        max_dte=60,
        min_strike=80.0 if mode == "put" else 102.0,
        max_strike=120.0 if mode == "put" else 160.0,
        min_annualized_return=0.05,
        min_net_premium_cny=50.0,
        min_iv_rv_ratio=1.05,
        min_iv_minus_rv=0.02,
        max_spread_ratio=max_spread_ratio,
        max_abs_delta=0.35,
        require_earnings_evidence=require_earnings_evidence,
        reject_known_earnings=require_earnings_evidence,
    )
    return row, decision


def _seal_real_opening_brief(
    base: Path,
    *,
    mode: str,
    rows_and_decisions: list[tuple[dict[str, Any], dict[str, Any]]],
) -> dict[str, Any]:
    _account_dir(base)
    accepted = [row for row, decision in rows_and_decisions if decision["accepted"]]
    seal_opening_candidate_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market="US",
        physical_account={
            "status": "available",
            "logical_account": "lx",
            "futu_account_id": "12345",
            "trd_env": "REAL",
            "market": "US",
            "source": "opend",
        },
        account_config_sha256="f" * 64,
        strategy_policy_sha256="1" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[
            {
                "symbol": "NVDA",
                "strategy_mode": mode,
                "status": "completed",
                "reason": None if accepted else "no_candidate",
            }
        ],
        final_candidates={mode: accepted},
        candidate_evaluations={
            mode: [
                {"normalized_input": row, "opening_decision": decision}
                for row, decision in rows_and_decisions
            ]
        },
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at="2026-07-17T13:59:59Z",
    )
    return _assemble(base)


def _real_earnings_rows(
    tmp_path: Path,
    *,
    expirations: list[str],
    event_date: str | None,
    fail_first_interval: bool,
) -> dict[str, dict[str, Any]]:
    from src.adapters.futu.earnings_calendar import fetch_market_earnings_calendar
    from src.application.earnings_calendar import annotate_candidates_with_earnings_evidence

    scan_day = date(2026, 7, 17)
    observed = datetime(2026, 7, 17, 13, 55, 0, tzinfo=timezone.utc)

    class _Gateway:
        def get_earnings_calendar(self, *, begin_date: str, end_date: str, **kwargs: Any):
            if fail_first_interval and begin_date == scan_day.isoformat():
                raise RuntimeError("isolated soft interval unavailable")
            if event_date is not None and begin_date <= event_date <= end_date:
                return [{"security": "US.NVDA", "earnings_date": event_date}]
            return []

    snapshot = fetch_market_earnings_calendar(
        gateway=_Gateway(),
        market="US",
        scan_date=scan_day,
        scan_at_utc=observed,
        expirations_by_underlier={"US.NVDA": sorted(expirations)},
        now_fn=lambda: observed,
    )
    cal_dir = tmp_path / "earnings_input"
    cal_path = cal_dir / "earnings_calendar" / "US.json"
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    cal_path.write_text(json.dumps(snapshot), encoding="utf-8")
    annotated = annotate_candidates_with_earnings_evidence(
        pd.DataFrame([{"market": "US", "symbol": "NVDA", "expiration": exp} for exp in expirations]),
        input_root=cal_dir,
    )
    return {
        str(rec["expiration"]): {k: v for k, v in rec.items() if k.startswith("earnings_")}
        for rec in annotated.to_dict("records")
    }


def _brief_renderers():
    from src.application.daily_decision_brief_renderer import (
        render_fixed_report_card_markdown,
        render_fixed_report_text,
        render_full_brief,
    )

    return (render_full_brief, render_fixed_report_card_markdown, render_fixed_report_text)


@pytest.mark.parametrize("family,mode", [("sell_put", "put"), ("covered_call", "call")])
def test_soft_partial_earlier_expiry_not_endorsed_as_non_earnings_alternative(
    tmp_path: Path,
    family: str,
    mode: str,
) -> None:
    ev_by_exp = _real_earnings_rows(
        tmp_path,
        expirations=["2026-08-03", "2026-08-21"],
        event_date="2026-08-05",
        fail_first_interval=True,
    )
    assert ev_by_exp["2026-08-03"]["earnings_evidence_status"] == "ready"
    assert ev_by_exp["2026-08-03"]["earnings_hard_coverage_status"] == "complete"
    assert ev_by_exp["2026-08-03"]["earnings_soft_coverage_status"] == "partial"
    assert ev_by_exp["2026-08-03"]["earnings_has_event"] is False

    strike = 100.0 if mode == "put" else 135.0
    code_type = "P" if mode == "put" else "C"
    top1_row, top1_dec = _real_opening_candidate_for_brief(
        mode=mode,
        contract_symbol=f"US.NVDA260821{code_type}{int(strike * 1000)}",
        expiration="2026-08-21",
        dte=35,
        strike=strike,
        bid=5.4,
        ask=5.6,
        earnings_evidence=ev_by_exp["2026-08-21"],
    )
    alt_row, alt_dec = _real_opening_candidate_for_brief(
        mode=mode,
        contract_symbol=f"US.NVDA260803{code_type}{int(strike * 1000)}",
        expiration="2026-08-03",
        dte=17,
        strike=strike,
        bid=1.5,
        ask=1.6,
        earnings_evidence=ev_by_exp["2026-08-03"],
    )
    assert top1_dec["accepted"] is True and alt_dec["accepted"] is True

    brief = _seal_real_opening_brief(
        tmp_path, mode=mode, rows_and_decisions=[(top1_row, top1_dec), (alt_row, alt_dec)],
    )
    cands = brief["candidates"][family]
    assert [c["expiration"] for c in cands] == ["2026-08-21", "2026-08-03"]
    assert cands[0]["event_risk"]["user_state"] == "confirmed_event"
    assert cands[0]["event_risk"]["reliable"] is True
    assert "non_earnings_alternative" not in cands[0]

    alt_ev = cands[1]["event_risk"]
    assert alt_ev["user_state"] == "unknown"
    assert alt_ev["reliable"] is False
    assert alt_ev["reason_code"] == "earnings_soft_coverage_partial"
    assert alt_ev["evidence_chain_id"] == ""
    assert alt_ev["evidence_snapshot_hash"] == ev_by_exp["2026-08-03"]["earnings_snapshot_hash"]
    assert alt_ev["coverage"] == {
        "earnings": "partial",
        "earnings_hard": "complete",
        "earnings_soft": "partial",
    }

    for render in _brief_renderers():
        rendered = render(brief)
        assert "跨财报事件溢价提示（2026-08-05）" in rendered
        assert "无财报备选" not in rendered

    solo_brief = _seal_real_opening_brief(
        tmp_path / "solo", mode=mode, rows_and_decisions=[(alt_row, alt_dec)],
    )
    for render in _brief_renderers():
        rendered_solo = render(solo_brief)
        assert "已确认当前期权到期前没有近期重要事件" not in rendered_solo
        assert "已确认到期前无近期重要事件" not in rendered_solo


@pytest.mark.parametrize(
    "case_name,alt_overrides,expected_reason",
    [
        (
            "unknown_unavailable",
            {
                "earnings_evidence_status": "data_unavailable",
                "earnings_reason_code": "earnings_evidence_unavailable",
                "earnings_hard_coverage_status": "unavailable",
                "earnings_soft_coverage_status": "unavailable",
                "earnings_has_event": None,
                "earnings_blocking_has_event": None,
                "earnings_events": [],
                "earnings_blocking_events": [],
                "earnings_nonblocking_events": [],
            },
            "earnings_evidence_unavailable",
        ),
        (
            "unreliable_legacy_policy",
            {"earnings_policy_version": "legacy"},
            "earnings_policy_evidence_legacy_or_invalid",
        ),
    ],
)
def test_unknown_or_unreliable_earlier_expiry_end_to_end_never_endorsed(
    tmp_path: Path,
    case_name: str,
    alt_overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    ev_by_exp = _real_earnings_rows(
        tmp_path,
        expirations=["2026-08-03", "2026-08-21"],
        event_date="2026-08-05",
        fail_first_interval=False,
    )
    top1_row, top1_dec = _real_opening_candidate_for_brief(
        mode="put",
        contract_symbol="US.NVDA260821P100000",
        expiration="2026-08-21",
        dte=35,
        strike=100.0,
        bid=5.4,
        ask=5.6,
        earnings_evidence=ev_by_exp["2026-08-21"],
    )
    alt_row, alt_dec = _real_opening_candidate_for_brief(
        mode="put",
        contract_symbol="US.NVDA260803P100000",
        expiration="2026-08-03",
        dte=17,
        strike=100.0,
        bid=1.5,
        ask=1.6,
        earnings_evidence={**ev_by_exp["2026-08-03"], **alt_overrides},
        require_earnings_evidence=False,
    )
    assert top1_dec["accepted"] is True and alt_dec["accepted"] is True

    brief = _seal_real_opening_brief(
        tmp_path / case_name,
        mode="put",
        rows_and_decisions=[(top1_row, top1_dec), (alt_row, alt_dec)],
    )
    cands = brief["candidates"]["sell_put"]
    assert [c["expiration"] for c in cands] == ["2026-08-21", "2026-08-03"]
    assert "non_earnings_alternative" not in cands[0]
    assert cands[1]["event_risk"]["user_state"] == "unknown"
    assert cands[1]["event_risk"]["reliable"] is False
    assert cands[1]["event_risk"]["reason_code"] == expected_reason
    for render in _brief_renderers():
        rendered = render(brief)
        assert "跨财报事件溢价提示（2026-08-05）" in rendered
        assert "无财报备选" not in rendered


@pytest.mark.parametrize(
    "case_name,alt_exp,alt_dte,expected_soft",
    [("complete", "2026-08-03", 17, "complete"), ("soft_na", "2026-07-21", 4, "not_applicable")],
)
def test_non_earnings_alternative_preserved_for_complete_or_soft_not_applicable(
    tmp_path: Path,
    case_name: str,
    alt_exp: str,
    alt_dte: int,
    expected_soft: str,
) -> None:
    case_dir = tmp_path / case_name
    ev_by_exp = _real_earnings_rows(
        case_dir,
        expirations=[alt_exp, "2026-08-21"],
        event_date="2026-08-05",
        fail_first_interval=False,
    )
    assert ev_by_exp[alt_exp]["earnings_soft_coverage_status"] == expected_soft

    top1_row, top1_dec = _real_opening_candidate_for_brief(
        mode="put",
        contract_symbol="US.NVDA260821P100000",
        expiration="2026-08-21",
        dte=35,
        strike=100.0,
        bid=5.4,
        ask=5.6,
        earnings_evidence=ev_by_exp["2026-08-21"],
    )
    alt_contract = f"US.NVDA{alt_exp.replace('-', '')[2:]}P100000"
    alt_row, alt_dec = _real_opening_candidate_for_brief(
        mode="put",
        contract_symbol=alt_contract,
        expiration=alt_exp,
        dte=alt_dte,
        strike=100.0,
        bid=0.6 if alt_dte <= 6 else 1.5,
        ask=0.65 if alt_dte <= 6 else 1.6,
        earnings_evidence=ev_by_exp[alt_exp],
    )
    assert top1_dec["accepted"] is True and alt_dec["accepted"] is True

    brief = _seal_real_opening_brief(
        case_dir, mode="put", rows_and_decisions=[(top1_row, top1_dec), (alt_row, alt_dec)],
    )
    cands = brief["candidates"]["sell_put"]
    assert cands[1]["event_risk"]["user_state"] == "confirmed_none"
    assert cands[1]["event_risk"]["reliable"] is True
    assert cands[0]["non_earnings_alternative"]["contract_symbol"] == alt_contract
    for render in _brief_renderers():
        assert f"同标的无财报备选：{alt_contract}" in render(brief)


@pytest.mark.parametrize("family,mode", [("sell_put", "put"), ("covered_call", "call")])
def test_ordinary_csp_and_cc_wide_spread_warning_end_to_end_from_frozen_snapshot(
    tmp_path: Path,
    family: str,
    mode: str,
) -> None:
    strike = 100.0 if mode == "put" else 135.0
    code_type = "P" if mode == "put" else "C"
    contract = f"US.NVDA260821{code_type}{int(strike * 1000)}"

    # 20% spread -> accepted, projected, NO warning; 25% spread -> warning + $25.00 half spread.
    for tag, bid, ask, exp_ratio, exp_cost, expect_warn in (
        ("20", 1.80, 2.20, 0.20, 20.0, False),
        ("25", 1.75, 2.25, 0.25, 25.0, True),
    ):
        row, dec = _real_opening_candidate_for_brief(
            mode=mode,
            contract_symbol=contract,
            expiration="2026-08-21",
            dte=35,
            strike=strike,
            bid=bid,
            ask=ask,
            max_spread_ratio=0.40,
        )
        assert dec["accepted"] is True
        brief = _seal_real_opening_brief(
            tmp_path / f"{mode}_{tag}", mode=mode, rows_and_decisions=[(row, dec)],
        )
        metrics = brief["candidates"][family][0]["metrics"]
        assert metrics["spread_ratio"] == pytest.approx(exp_ratio)
        assert metrics["half_spread_cost"] == pytest.approx(exp_cost)
        for render in _brief_renderers():
            rendered = render(brief)
            if expect_warn:
                assert "盘口偏宽（价差 25.0%，半价差约 $25.00）" in rendered
            else:
                assert "盘口偏宽" not in rendered

    # >40% spread -> still rejected by hard policy.
    row_50, dec_50 = _real_opening_candidate_for_brief(
        mode=mode,
        contract_symbol=contract,
        expiration="2026-08-21",
        dte=35,
        strike=strike,
        bid=1.50,
        ask=2.50,
        max_spread_ratio=0.40,
    )
    assert row_50["spread_ratio"] == pytest.approx(0.50)
    assert dec_50["accepted"] is False
    assert [item["reason"] for item in dec_50["rejects"]] == ["risk_spread"]
    assert dec_50["rejects"][0]["threshold"] == pytest.approx(0.40)


def test_spread_metrics_missing_values_not_disguised_as_zero() -> None:
    from src.application.daily_decision_brief_renderer import _candidate_metric_details
    from src.application.daily_decision_brief_service import _candidate_metrics

    for missing in (None, float("nan"), float("inf"), "", True):
        projected = _candidate_metrics(
            {"symbol": "NVDA", "currency": "USD", "spread_ratio": missing, "half_spread_cost": missing},
            rank=1,
        )
        assert "spread_ratio" not in projected
        assert "half_spread_cost" not in projected
        lines = _candidate_metric_details({"metrics": projected}, family="sell_put", market="US")
        assert all("盘口偏宽" not in line and "半价差" not in line for line in lines)

    projected_no_cost = _candidate_metrics(
        {"symbol": "NVDA", "currency": "USD", "spread_ratio": 0.25, "half_spread_cost": float("nan")},
        rank=1,
    )
    assert projected_no_cost["spread_ratio"] == pytest.approx(0.25)
    assert "half_spread_cost" not in projected_no_cost
    lines = _candidate_metric_details({"metrics": projected_no_cost}, family="covered_call", market="US")
    assert any("盘口偏宽（价差 25.0%）" in line and "半价差" not in line for line in lines)
