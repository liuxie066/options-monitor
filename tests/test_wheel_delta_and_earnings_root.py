from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from conftest import phase2_opening_row
from domain.domain.engine import calculate_opening_candidate_metrics, evaluate_opening_candidate_policy
from src.adapters.futu.earnings_calendar import fetch_market_earnings_calendar
from src.application.candidate_models import CandidateBaseValues, CandidateContractInput
from src.application.candidate_scanning import (
    CandidateScanConfig,
    CandidateScanDependencies,
    _load_required_data_rows,
    run_candidate_scan,
)
from src.application.opend_symbol_outputs import (
    finalize_required_data_quote_candidate,
    save_outputs,
)
from src.application.opening_quote_evidence import (
    normalize_option_observation,
    normalize_underlier_observation,
)
from src.application.required_data_plan_identity import (
    build_required_data_expected_fetch_contract,
    required_data_plan_id,
)
from src.application.required_data_snapshot import (
    resolve_frozen_required_data_csv_bytes_batch,
    seal_required_data_snapshot,
)
from src.application.wheel.candidate_snapshot import load_wheel_candidate_snapshot
from src.application.wheel.capacity import finalize_wheel_capacity, finalize_wheel_put_capacity
from src.application.wheel.config import resolve_wheel_config
from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates
from tests import test_required_data_output_integrity as rd_fixture
from tests.cash_evidence_helpers import cash_portfolio


AS_OF = datetime(2026, 8, 4, 15, 0, tzinfo=timezone.utc)
EXPIRATION_1692 = "2026-09-11"  # 38 DTE from 2026-08-04, inside [30, 45]
EXPIRATION_1693 = "2026-08-21"  # 17 DTE from 2026-08-04


def _converter() -> CurrencyConverter:
    return CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.92))


def _ready_underlier(*, symbol: str, market: str, currency: str, spot: float = 100.0):
    owner = f"{market}.{symbol}" if not symbol.startswith(f"{market}.") else symbol
    update_time = (AS_OF - timedelta(seconds=10)).isoformat()
    obs = normalize_underlier_observation(
        code=owner,
        market=market,
        snapshot_row={
            "code": owner,
            "last_price": spot,
            "update_time": update_time,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": owner, "market_state": "MORNING" if market == "US" else "AFTERNOON"},
        now_utc=AS_OF,
    )
    assert obs.status == "ready", obs
    return obs


def _quote_observed_required_data_frame(
    tmp_path: Path,
    *,
    symbol: str,
    market: str,
    currency: str,
    direction: str,
    contracts: list[dict[str, Any]],
) -> tuple[pd.DataFrame, list[Any]]:
    """Run real opening_quote_evidence -> save_outputs -> _load_required_data_rows."""
    owner = f"HK.00700" if market == "HK" else f"US.{symbol}"
    underlier = _ready_underlier(symbol=owner, market=market, currency=currency, spot=100.0)
    rows: list[dict[str, Any]] = []
    observations: list[Any] = []
    for item in contracts:
        strike = float(item["strike"])
        contract_code = str(item["contract_symbol"])
        chain_row = {
            "code": contract_code,
            "stock_owner": owner,
            "stock_type": "DRVT",
            "option_type": direction.upper(),
            "option_standard_type": "STANDARD",
            "lot_size": 100,
            "suspension": False,
        }
        snapshot_row: dict[str, Any] = {
            "code": contract_code,
            "stock_owner": owner,
            "stock_type": "DRVT",
            "option_standard_type": "STANDARD",
            "option_contract_size": 100,
            "option_contract_multiplier": "N/A",
            "sec_status": "NORMAL",
            "suspension": False,
            "bid_price": float(item.get("bid", 2.0)),
            "ask_price": float(item.get("ask", 2.1)),
            "bid_vol": 20,
            "ask_vol": 20,
            "last_price": float(item.get("last_price", 2.05)),
            "update_time": (AS_OF - timedelta(seconds=10)).isoformat(),
            "price_spread": 0.01,
            "option_implied_volatility": 35.0,
            "option_open_interest": 500,
            "volume": 50,
        }
        if item.get("alias_only_delta"):
            snapshot_row["delta"] = item["option_delta"]
        else:
            snapshot_row["option_delta"] = item["option_delta"]

        obs = normalize_option_observation(
            expected_owner=owner,
            market=market,
            currency=currency,
            chain_row=chain_row,
            snapshot_row=snapshot_row,
            underlier_observation=underlier,
            snapshot_requested_at_utc=(AS_OF - timedelta(seconds=5)).isoformat(),
            snapshot_received_at_utc=(AS_OF - timedelta(seconds=2)).isoformat(),
            now_utc=AS_OF,
        )
        observations.append(obs)
        obs_dict = obs.to_dict()
        row = phase2_opening_row(
            {
                "symbol": symbol,
                "market": market,
                "option_type": direction,
                "expiration": EXPIRATION_1692,
                "dte": 38,
                "contract_symbol": obs_dict["contract_symbol"],
                "currency": obs_dict["currency"],
                "strike": strike,
                "spot": 100.0,
                "bid": obs_dict["bid"],
                "ask": obs_dict["ask"],
                "last_price": obs_dict["last_price"],
                "mid": round((float(obs_dict["bid"]) + float(obs_dict["ask"])) / 2.0, 6),
                "open_interest": obs_dict["open_interest"],
                "volume": obs_dict["volume"],
                "implied_volatility": obs_dict["implied_volatility"],
                "term_matched_rv": 0.20,
                "delta": obs_dict["delta"],
                "delta_source": obs_dict["delta_source"],
                "delta_unit": obs_dict["delta_unit"],
                "delta_reason_code": obs_dict["delta_reason_code"],
                "option_standard_type": obs_dict["option_standard_type"],
                "stock_owner": obs_dict["stock_owner"],
                "stock_type": obs_dict["stock_type"],
                "option_sec_status": obs_dict["sec_status"],
                "option_suspension": obs_dict["suspension"],
                "chain_multiplier": obs_dict["chain_multiplier"],
                "snapshot_multiplier": obs_dict["snapshot_multiplier"],
                "multiplier": obs_dict["multiplier"],
                "opening_contract_status": obs_dict["status"],
                "opening_contract_reason_codes": obs_dict["reason_codes"],
                "snapshot_requested_at_utc": obs_dict["snapshot_requested_at_utc"],
                "snapshot_received_at_utc": obs_dict["snapshot_received_at_utc"],
                "spot_observed_at_utc": underlier.observed_at_utc,
                "quote_observed_at_utc": obs_dict["snapshot_received_at_utc"],
            }
        )
        rows.append(row)

    out_dir = tmp_path / f"quote_{market}_{direction}"
    save_outputs(out_dir, symbol, {"rows": rows, "meta": {}}, output_root=out_dir, publish_cache_metadata=False)
    loaded = _load_required_data_rows(input_root=out_dir, symbol=symbol, mode=direction)
    return loaded, observations


def _wheel_call_model(*, symbol: str, currency: str) -> dict[str, Any]:
    return {
        "account": "lx",
        "batches": [
            {
                "account": "lx",
                "symbol": symbol,
                "stock_lot_id": "lot-1",
                "wheel_branch_id": "lot-1",
                "direction": "call",
                "lifecycle_status": "active",
                "integrity_status": "trusted",
                "phase": "ready",
                "monitoring_gate": "enabled",
                "shares_remaining": 100,
                "multiplier": 100,
                "currency": currency,
                "batch_generation_hash": "a" * 64,
                "projection_hash": "b" * 64,
            }
        ],
        "assigned_stock_projection": {
            "_all_assigned_stock_lots": [
                {
                    "stock_lot_id": "lot-1",
                    "account": "lx",
                    "broker": "富途",
                    "symbol": symbol,
                    "currency": currency,
                    "assigned_at_ms": 1_000,
                    "assignment_price": 100.0,
                    "remaining_stock_cost_basis": 10_010.0,
                    "option_premium_attribution": 250.0,
                    "covered_call_realized_pnl": 100.0,
                    "assigned_stock_realized_pnl": 0.0,
                    "fee_evidence": [
                        {"component": "put_open_option_fee", "basis": "actual", "amount": 10.0},
                        {"component": "put_assignment_stock_fee", "basis": "estimated", "amount": 10.0},
                        {"component": "covered_call_open_option_fee", "basis": "actual", "amount": 5.0},
                    ],
                }
            ]
        },
    }


def _wheel_put_model(*, symbol: str, currency: str, principal_anchor: float = 10_010.0) -> dict[str, Any]:
    return {
        "account": "lx",
        "wheel_branches": [
            {
                "account": "lx",
                "symbol": symbol,
                "wheel_branch_id": "branch-put-1",
                "direction": "put",
                "lifecycle_status": "active",
                "integrity_status": "trusted",
                "phase": "ready",
                "monitoring_gate": "enabled",
                "remaining_contracts": 1,
                "multiplier": 100,
                "principal_anchor": principal_anchor,
                "realized_put_net_pnl_in_current_stage": 0.0,
                "currency": currency,
                "batch_generation_hash": "a" * 64,
                "projection_hash": "b" * 64,
            }
        ],
    }


def _wheel_policy(market: str) -> dict[str, Any]:
    return resolve_wheel_config(
        {
            "wheel": {
                "call": {
                    "min_dte": 30,
                    "max_dte": 45,
                    "min_abs_delta": 0.25,
                    "max_abs_delta": 0.35,
                    "min_annualized_net_premium_return": 0.05,
                    "min_net_premium_cny": 50.0,
                    "min_iv_rv_ratio": 1.0,
                    "min_iv_minus_rv": 0.0,
                    "max_spread_ratio": 0.3,
                    "min_open_interest": 10,
                    "min_volume": 1,
                },
                "put": {
                    "min_dte": 30,
                    "max_dte": 45,
                    "min_abs_delta": 0.25,
                    "max_abs_delta": 0.35,
                    "min_annualized_net_premium_return": 0.05,
                    "min_net_premium_cny": 50.0,
                    "min_iv_rv_ratio": 1.0,
                    "min_iv_minus_rv": 0.0,
                    "max_spread_ratio": 0.3,
                    "min_open_interest": 10,
                    "min_volume": 1,
                },
            }
        },
        "lx",
        market=market.lower(),
    )


def _finalize_scan(
    *,
    direction: str,
    model: dict[str, Any],
    symbol: str,
    currency: str,
    scan: dict[str, Any],
) -> dict[str, Any]:
    if direction == "call":
        return finalize_wheel_capacity(
            account="lx",
            wheel_read_model=model,
            wheel_scan=scan,
            opening_call_candidates=[],
            coverage_facts=[
                {
                    "account": "lx",
                    "symbol": symbol,
                    "status": "available",
                    "shares_eligible": 100,
                    "shares_locked": 0,
                    "shares_reserved": 0,
                    "shares_available_for_cover": 100,
                    "capacity_identity_hash": "c" * 64,
                }
            ],
        )
    return finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=scan,
        opening_put_candidates=[],
        cash_capacity_fact=cash_portfolio(
            {
                "account": "lx",
                "status": "available",
                "cash_authority": {"status": "available", "logical_account": "lx"},
                "cash_authority_hash": "authority-1",
                "cash_by_currency": {currency: 100_000.0},
                "cash_secured_by_currency": {},
                "wheel_intent_reservations": [],
                "fx_snapshot": {"rates": {}},
                "capacity_identity_hash": "c" * 64,
            }
        ),
        exchange_rate_converter=_converter(),
    )


@pytest.mark.parametrize(
    ("market", "symbol", "currency", "direction", "option_delta", "outcome", "expected_reason"),
    [
        # US Call: invalid negative delta vs legal controls and US [0.25, 0.35] bounds
        ("US", "NVDA", "USD", "call", -0.30, "unavailable", "delta_sign_invalid"),
        ("US", "NVDA", "USD", "call", 0.30, "accepted", None),
        ("US", "NVDA", "USD", "call", 0.12, "rejected", "wheel_call_abs_delta_below_min"),
        ("US", "NVDA", "USD", "call", 0.36, "rejected", "wheel_call_abs_delta_above_max"),
        # US Put: invalid positive delta vs legal controls and US [0.25, 0.35] bounds
        ("US", "NVDA", "USD", "put", 0.30, "unavailable", "delta_sign_invalid"),
        ("US", "NVDA", "USD", "put", -0.30, "accepted", None),
        ("US", "NVDA", "USD", "put", -0.12, "rejected", "wheel_put_abs_delta_below_min"),
        ("US", "NVDA", "USD", "put", -0.36, "rejected", "wheel_put_abs_delta_above_max"),
        # HK Call: invalid negative delta vs legal controls (no HK floor, cap preserved)
        ("HK", "0700.HK", "HKD", "call", -0.30, "unavailable", "delta_sign_invalid"),
        ("HK", "0700.HK", "HKD", "call", -0.12, "unavailable", "delta_sign_invalid"),
        ("HK", "0700.HK", "HKD", "call", 0.30, "accepted", None),
        ("HK", "0700.HK", "HKD", "call", 0.12, "accepted", None),
        ("HK", "0700.HK", "HKD", "call", 0.36, "rejected", "wheel_call_abs_delta_above_max"),
        # HK Put: invalid positive delta vs legal controls (no HK floor, cap preserved)
        ("HK", "0700.HK", "HKD", "put", 0.30, "unavailable", "delta_sign_invalid"),
        ("HK", "0700.HK", "HKD", "put", 0.12, "unavailable", "delta_sign_invalid"),
        ("HK", "0700.HK", "HKD", "put", -0.30, "accepted", None),
        ("HK", "0700.HK", "HKD", "put", -0.12, "accepted", None),
        ("HK", "0700.HK", "HKD", "put", -0.36, "rejected", "wheel_put_abs_delta_above_max"),
    ],
)
def test_issue1692_quote_delta_sign_flows_through_wheel_scan_and_batch(
    tmp_path: Path,
    market: str,
    symbol: str,
    currency: str,
    direction: str,
    option_delta: float,
    outcome: str,
    expected_reason: str | None,
) -> None:
    strike = 105.0 if direction == "call" else 98.0
    contract_code = f"{'HK.TCH' if market == 'HK' else 'US.NVDA'}260911{'C' if direction == 'call' else 'P'}{int(strike * 1000):08d}"
    frame, observations = _quote_observed_required_data_frame(
        tmp_path,
        symbol=symbol,
        market=market,
        currency=currency,
        direction=direction,
        contracts=[{"contract_symbol": contract_code, "strike": strike, "option_delta": option_delta}],
    )
    obs = observations[0]
    assert obs.status == "ready"
    assert obs.delta == option_delta
    if outcome == "unavailable":
        assert obs.delta_reason_code == expected_reason
    else:
        assert obs.delta_reason_code is None

    policy = _wheel_policy(market)
    fees = {
        "exchange_rate_converter": _converter(),
        "stock_exit_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
        "stock_assignment_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
    }
    if direction == "call":
        model = _wheel_call_model(symbol=symbol, currency=currency)
        scan = run_wheel_call_scan(
            model, policy, {"frames": {symbol: frame}}, {}, fees,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
        branch_id = "lot-1"
    else:
        model = _wheel_put_model(symbol=symbol, currency=currency)
        scan = run_wheel_put_scan(
            model, policy, {"frames": {symbol: frame}}, fees,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
        branch_id = "branch-put-1"

    captured = _finalize_scan(direction=direction, model=model, symbol=symbol, currency=currency, scan=scan)
    batch = captured["batches"][0]
    scope = scan["scope_results"][0]

    if outcome == "unavailable":
        assert scan["raw_candidates"][branch_id] == []
        assert scan["capacity_claims"] == []
        assert scope["status"] == "unavailable"
        assert scope["reason_code"] == "wheel_candidate_data_unavailable"
        assert scope["candidate_diagnostics"] == [
            {
                "outcome": "unavailable",
                "reason_code": expected_reason,
                "expiration": EXPIRATION_1692,
                "contract_count": 1,
            }
        ]
        assert batch["candidate_status"] == "unavailable"
        assert batch["reason_code"] == "wheel_candidate_data_unavailable"
        assert batch["candidate_evidence_reason"] == "wheel_candidate_data_unavailable"
        assert batch["raw_candidates"] == []
        assert batch["granted_contracts"] == 0
        assert batch["final_candidate"] is None
        assert batch["candidate_diagnostics"] == scope["candidate_diagnostics"]
    elif outcome == "accepted":
        assert len(scan["raw_candidates"][branch_id]) == 1
        assert len(scan["capacity_claims"]) == 1
        assert scope["status"] == "completed"
        assert scope["reason_code"] == "candidates_found"
        assert batch["candidate_status"] == "completed"
        assert batch["granted_contracts"] == 1
        assert batch["final_candidate"] is not None
        assert batch["final_candidate"]["contract_symbol"] == contract_code
        assert batch["final_candidate"]["delta"] == option_delta
    else:
        assert scan["raw_candidates"][branch_id] == []
        assert scan["capacity_claims"] == []
        assert scope["status"] == "completed"
        assert scope["reason_code"] == "no_candidate"
        assert batch["candidate_status"] == "completed"
        assert batch["reason_code"] == "no_candidate"
        assert batch["granted_contracts"] == 0
        assert batch["final_candidate"] is None
        assert any(
            item["stage"] == 2 and item["rule"] == expected_reason
            for item in batch["policy_rejections"]
        )


@pytest.mark.parametrize("direction", ["call", "put"])
def test_issue1692_us_wheel_alias_unverified_and_mixed_invalid_sign_diagnostics(
    tmp_path: Path,
    direction: str,
) -> None:
    strike = 105.0 if direction == "call" else 98.0
    valid_delta = 0.30 if direction == "call" else -0.30
    invalid_delta = -valid_delta
    policy = _wheel_policy("US")
    fees = {
        "exchange_rate_converter": _converter(),
        "stock_exit_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
        "stock_assignment_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
    }
    model = (
        _wheel_call_model(symbol="NVDA", currency="USD")
        if direction == "call"
        else _wheel_put_model(symbol="NVDA", currency="USD")
    )

    # 1) Alias-only delta without canonical option_delta -> delta_source_unverified preserved
    alias_frame, alias_obs = _quote_observed_required_data_frame(
        tmp_path / "alias",
        symbol="NVDA",
        market="US",
        currency="USD",
        direction=direction,
        contracts=[
            {
                "contract_symbol": f"US.NVDA260911{'C' if direction == 'call' else 'P'}00105000",
                "strike": strike,
                "option_delta": valid_delta,
                "alias_only_delta": True,
            }
        ],
    )
    assert alias_obs[0].delta_reason_code == "delta_source_unverified"
    alias_scan = (
        run_wheel_call_scan(model, policy, {"frames": {"NVDA": alias_frame}}, {}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
        if direction == "call"
        else run_wheel_put_scan(model, policy, {"frames": {"NVDA": alias_frame}}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
    )
    alias_captured = _finalize_scan(direction=direction, model=model, symbol="NVDA", currency="USD", scan=alias_scan)
    assert alias_captured["batches"][0]["final_candidate"] is None
    assert alias_captured["batches"][0]["candidate_status"] == "unavailable"
    assert alias_captured["batches"][0]["candidate_diagnostics"] == [
        {
            "outcome": "unavailable",
            "reason_code": "delta_source_unverified",
            "expiration": EXPIRATION_1692,
            "contract_count": 1,
        }
    ]

    # 2) Mixed batch: higher-premium invalid-sign contract must be excluded while valid contract wins with partial_data
    valid_code = f"US.NVDA260911{'C' if direction == 'call' else 'P'}00104000"
    invalid_code = f"US.NVDA260911{'C' if direction == 'call' else 'P'}00106000"
    mixed_frame, mixed_obs = _quote_observed_required_data_frame(
        tmp_path / "mixed",
        symbol="NVDA",
        market="US",
        currency="USD",
        direction=direction,
        contracts=[
            {
                "contract_symbol": invalid_code,
                "strike": strike + (1.0 if direction == "call" else -1.0),
                "option_delta": invalid_delta,
                "bid": 4.0,
                "ask": 4.1,
                "last_price": 4.05,
            },
            {
                "contract_symbol": valid_code,
                "strike": strike,
                "option_delta": valid_delta,
                "bid": 2.0,
                "ask": 2.1,
                "last_price": 2.05,
            },
        ],
    )
    assert mixed_obs[0].delta_reason_code == "delta_sign_invalid"
    assert mixed_obs[1].delta_reason_code is None
    mixed_scan = (
        run_wheel_call_scan(model, policy, {"frames": {"NVDA": mixed_frame}}, {}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
        if direction == "call"
        else run_wheel_put_scan(model, policy, {"frames": {"NVDA": mixed_frame}}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
    )
    mixed_captured = _finalize_scan(direction=direction, model=model, symbol="NVDA", currency="USD", scan=mixed_scan)
    mixed_batch = mixed_captured["batches"][0]
    assert mixed_batch["candidate_status"] == "completed"
    assert mixed_batch["candidate_evidence_reason"] == "partial_data"
    assert mixed_batch["granted_contracts"] == 1
    assert mixed_batch["final_candidate"]["contract_symbol"] == valid_code
    assert mixed_batch["candidate_diagnostics"] == [
        {
            "outcome": "unavailable",
            "reason_code": "delta_sign_invalid",
            "expiration": EXPIRATION_1692,
            "contract_count": 1,
        }
    ]


# ---------------------------------------------------------------------------
# Issue #1693: Wheel scan must read earnings snapshot from this round's
# frozen required_data root, never from process cwd.
# ---------------------------------------------------------------------------


class _FakeEarningsGateway:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = list(rows)

    def get_earnings_calendar(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(self._rows)

    def close(self) -> None:
        return None


def _write_us_earnings_snapshot(
    root: Path,
    *,
    expiration: str,
    event_date: str | None,
) -> dict[str, Any]:
    rows = (
        [{"security": "US.NVDA", "earnings_date": event_date}]
        if event_date is not None
        else []
    )
    snapshot = fetch_market_earnings_calendar(
        gateway=_FakeEarningsGateway(rows),
        market="US",
        scan_date=date(2026, 8, 4),
        scan_at_utc=datetime(2026, 8, 4, 15, 0, tzinfo=timezone.utc),
        expirations_by_underlier={"US.NVDA": [expiration]},
        now_fn=lambda: datetime(2026, 8, 4, 15, 1, tzinfo=timezone.utc),
    )
    target = root / "earnings_calendar" / "US.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
    return snapshot


def _build_sealed_wheel_frozen_batch(tmp_path: Path) -> tuple[Path, Path, Any, list[dict[str, Any]]]:
    """Seal a real FrozenRequiredDataBatch in an isolated round directory with 2 Calls + 2 Puts."""
    run_id = "run-1693-round-a"
    run_root = tmp_path / "output_runs" / run_id
    required_root = run_root / "required_data"
    now = rd_fixture.NOW

    plan = rd_fixture._fetch_plan(request_count=2)
    put_side = deepcopy(plan["side_plans"][0])
    put_side["strike_window"].update(
        {"min_strike": 95.0, "max_strike": 100.0, "base_min_strike": 95.0, "base_max_strike": 100.0}
    )
    put_side.update(
        {
            "min_strike": 95.0,
            "max_strike": 100.0,
            "required_exact_strikes_by_expiration": {EXPIRATION_1693: [95.0, 100.0]},
        }
    )
    call_side = deepcopy(plan["side_plans"][1])
    call_side["strike_window"].update(
        {"min_strike": 115.0, "max_strike": 120.0, "base_min_strike": 115.0, "base_max_strike": 120.0}
    )
    call_side.update(
        {
            "min_strike": 115.0,
            "max_strike": 120.0,
            "required_exact_strikes_by_expiration": {EXPIRATION_1693: [115.0, 120.0]},
        }
    )
    merged_request = deepcopy(plan["merged_requests"][0])
    merged_request.update(
        {
            "option_types": ["put", "call"],
            "side_strike_windows": {
                "put": {"min_strike": 95.0, "max_strike": 100.0},
                "call": {"min_strike": 115.0, "max_strike": 120.0},
            },
            "side_plans": [deepcopy(put_side), deepcopy(call_side)],
        }
    )
    plan["side_plans"] = [put_side, call_side]
    plan["merged_requests"] = [merged_request]

    contract = build_required_data_expected_fetch_contract(
        symbol="NVDA", fetch_plan=plan, source="opend", host=rd_fixture.HOST, port=rd_fixture.PORT,
    )

    payload = rd_fixture._payload()
    base_row = deepcopy(payload["rows"][0])
    contract_specs = [
        # Two puts: 95 has higher replenishment cash remainder than 100 -> deterministic rank 1 = 95, rank 2 = 100
        ("put", "NVDA260821P00095000", 95.0, -0.28, 2.0, 2.1, 2.05),
        ("put", "NVDA260821P00100000", 100.0, -0.32, 2.2, 2.3, 2.25),
        # Two calls: 120 has higher lifecycle pnl than 115 -> deterministic rank 1 = 120, rank 2 = 115
        ("call", "NVDA260821C00115000", 115.0, 0.32, 2.5, 2.6, 2.55),
        ("call", "NVDA260821C00120000", 120.0, 0.28, 2.0, 2.1, 2.05),
    ]
    rows: list[dict[str, Any]] = []
    for opt_type, code, strike, delta, bid, ask, mid in contract_specs:
        row = phase2_opening_row(
            {
                **base_row,
                "symbol": "NVDA",
                "market": "US",
                "option_type": opt_type,
                "expiration": EXPIRATION_1693,
                "dte": 17,
                "contract_symbol": code,
                "strike": strike,
                "spot": 110.0,
                "bid": bid,
                "ask": ask,
                "last_price": mid,
                "mid": mid,
                "volume": 50,
                "open_interest": 500,
                "implied_volatility": 0.35,
                "term_matched_rv": 0.183,
                "delta": delta,
                "delta_source": "opend_market_snapshot.option_delta",
                "delta_unit": "fraction",
                "delta_reason_code": None,
                "currency": "USD",
                "multiplier": 100,
                "chain_multiplier": 100,
                "snapshot_multiplier": 100,
                "snapshot_requested_at_utc": (now - timedelta(seconds=2)).isoformat(),
                "snapshot_received_at_utc": now.isoformat(),
                "spot_observed_at_utc": now.isoformat(),
                "quote_observed_at_utc": now.isoformat(),
            }
        )
        rows.append(row)
    codes = [row["contract_symbol"] for row in rows]
    payload["rows"] = rows
    payload["meta"].update(
        {
            "snapshot_requested_codes": len(codes),
            "snapshot_returned_codes": len(codes),
            "snapshot_requested_code_set": codes,
            "snapshot_returned_code_set": codes,
        }
    )

    finalize_required_data_quote_candidate(
        base=tmp_path,
        producer_root=required_root,
        producer_run_id=run_id,
        symbol="NVDA",
        expected_fetch_contract=contract,
        fetch_policy=rd_fixture._policy(),
        mode="fresh",
        payload=payload,
        now=rd_fixture.COMPLETED_AT,
    )
    item = {
        "symbol": "NVDA",
        "source": "opend",
        "fetch_binding": contract["fetch_binding"],
        "fetch_plan": contract["fetch_plan"],
        "expected_fetch_contract": contract,
        "projection_outcome": "success_rows",
        "discovery_status": "complete",
    }
    summary = {
        "global_required_data_plan": {
            "plan_id": required_data_plan_id([item]),
            "symbols": [item],
            "symbols_count": 1,
            "discovery_complete": True,
        }
    }
    manifest_path = run_root / "state" / "required_data_snapshot_manifest.json"
    seal_required_data_snapshot(
        manifest_path=manifest_path,
        required_data_root=required_root,
        run_id=run_id,
        prefetch_summary=summary,
        sealed_at=now,
    )
    batch = resolve_frozen_required_data_csv_bytes_batch(
        manifest_path=manifest_path,
        expected_run_id=run_id,
        required_data_root=required_root,
        require_fresh=False,
    )
    return required_root, manifest_path, batch, rows


def _wheel_policy_1693() -> dict[str, Any]:
    return {
        "min_dte": 10,
        "max_dte": 30,
        "min_abs_delta": 0.25,
        "max_abs_delta": 0.35,
        "min_annualized_net_premium_return": 0.05,
        "min_net_premium_cny": 50.0,
        "min_iv_rv_ratio": 1.0,
        "min_iv_minus_rv": 0.0,
        "max_spread_ratio": 0.3,
        "min_open_interest": 10,
        "min_volume": 1,
    }


@pytest.mark.parametrize("direction", ["call", "put"])
def test_issue1693_wheel_scan_reads_frozen_round_earnings_across_empty_and_other_round_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    round_a_root, _manifest_path, batch, _rows = _build_sealed_wheel_frozen_batch(tmp_path)
    round_a_snapshot = _write_us_earnings_snapshot(
        round_a_root, expiration=EXPIRATION_1693, event_date="2026-08-20",
    )
    round_a_hash = round_a_snapshot["snapshot_hash"]
    expected_artifact = (round_a_root / "earnings_calendar" / "US.json").resolve().as_posix()

    empty_cwd = tmp_path / "cwd_empty"
    empty_cwd.mkdir()
    other_round_cwd = tmp_path / "cwd_other_round"
    other_round_snapshot = _write_us_earnings_snapshot(
        other_round_cwd, expiration=EXPIRATION_1693, event_date=None,
    )
    assert other_round_snapshot["snapshot_hash"] != round_a_hash

    policy = _wheel_policy_1693()
    fees = {
        "exchange_rate_converter": _converter(),
        "stock_exit_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
        "stock_assignment_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
    }
    decision_ms = int(rd_fixture.NOW.timestamp() * 1000)

    def run_once(cwd: Path) -> dict[str, Any]:
        monkeypatch.chdir(cwd)
        if direction == "call":
            model = _wheel_call_model(symbol="NVDA", currency="USD")
            scan = run_wheel_call_scan(model, policy, batch, {}, fees, decision_time_ms=decision_ms)
        else:
            model = _wheel_put_model(symbol="NVDA", currency="USD", principal_anchor=10_100.0)
            scan = run_wheel_put_scan(model, policy, batch, fees, decision_time_ms=decision_ms)
        return _finalize_scan(direction=direction, model=model, symbol="NVDA", currency="USD", scan=scan)

    # Side 1: Empty cwd (no earnings_calendar/US.json in cwd) -> still uses Round A frozen snapshot
    res_empty_cwd = run_once(empty_cwd)
    # Side 2: Other-round cwd (different valid earnings_calendar/US.json in cwd) -> still uses Round A frozen snapshot
    res_other_cwd = run_once(other_round_cwd)

    expected_order = (
        ["NVDA260821C00120000", "NVDA260821C00115000"]
        if direction == "call"
        else ["NVDA260821P00095000", "NVDA260821P00100000"]
    )
    for captured in (res_empty_cwd, res_other_cwd):
        b = captured["batches"][0]
        assert b["candidate_status"] == "completed"
        assert b["granted_contracts"] == 1
        assert [row["contract_symbol"] for row in b["raw_candidates"]] == expected_order
        assert b["final_candidate"]["contract_symbol"] == expected_order[0]
        for candidate in [*b["raw_candidates"], b["final_candidate"]]:
            assert candidate["earnings_evidence_status"] == "ready"
            assert candidate["earnings_reason_code"] is None
            assert candidate["earnings_snapshot_hash"] == round_a_hash
            assert candidate["earnings_artifact_path"] == expected_artifact
            assert candidate["earnings_has_event"] is True
            assert candidate["earnings_blocking_has_event"] is True
            assert candidate["earnings_event_dates"] == "2026-08-20"

    # Side 3: Missing Round A earnings under other-round cwd -> must report missing from Round A,
    # NEVER leak other_round_cwd's file, while keeping Wheel selection/ranking/final capacity identical!
    (round_a_root / "earnings_calendar" / "US.json").unlink()
    res_missing_round_a = run_once(other_round_cwd)
    b_missing = res_missing_round_a["batches"][0]
    b_present = res_empty_cwd["batches"][0]
    assert b_missing["candidate_status"] == "completed"
    assert b_missing["granted_contracts"] == b_present["granted_contracts"] == 1
    assert [row["contract_symbol"] for row in b_missing["raw_candidates"]] == expected_order
    assert [row["rank_key"] for row in b_missing["raw_candidates"]] == [
        row["rank_key"] for row in b_present["raw_candidates"]
    ]
    assert b_missing["final_candidate"]["contract_symbol"] == b_present["final_candidate"]["contract_symbol"]
    for candidate in [*b_missing["raw_candidates"], b_missing["final_candidate"]]:
        assert candidate["earnings_evidence_status"] == "data_unavailable"
        assert candidate["earnings_reason_code"] == "earnings_calendar_snapshot_missing"
        assert candidate["earnings_snapshot_hash"] is None
        assert candidate["earnings_artifact_path"] == expected_artifact


@pytest.mark.parametrize("direction", ["call", "put"])
def test_issue1693_pipeline_watchlist_passes_required_data_dir_regardless_of_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    from src.application import pipeline_context, pipeline_symbol, pipeline_watchlist as pipeline

    round_a_root = tmp_path / "output_runs" / f"run-pl-{direction}" / "required_data"
    round_a_snapshot = _write_us_earnings_snapshot(
        round_a_root, expiration=EXPIRATION_1693, event_date="2026-08-20",
    )
    round_a_hash = round_a_snapshot["snapshot_hash"]
    expected_artifact = (round_a_root / "earnings_calendar" / "US.json").resolve().as_posix()

    empty_cwd = tmp_path / "pl_empty_cwd"
    empty_cwd.mkdir()
    other_round_cwd = tmp_path / "pl_other_cwd"
    _write_us_earnings_snapshot(other_round_cwd, expiration=EXPIRATION_1693, event_date=None)

    now = datetime.now(timezone.utc) - timedelta(seconds=2)
    row = phase2_opening_row(
        {
            "symbol": "NVDA",
            "market": "US",
            "option_type": direction,
            "expiration": EXPIRATION_1693,
            "dte": 17,
            "contract_symbol": "NVDA260821C00115000" if direction == "call" else "NVDA260821P00095000",
            "multiplier": 100,
            "currency": "USD",
            "strike": 115.0 if direction == "call" else 95.0,
            "spot": 110.0,
            "bid": 2.5,
            "ask": 2.6,
            "last_price": 2.55,
            "mid": 2.55,
            "open_interest": 500,
            "volume": 50,
            "implied_volatility": 0.35,
            "term_matched_rv": 0.183,
            "delta": 0.30 if direction == "call" else -0.30,
            "delta_source": "opend_market_snapshot.option_delta",
            "delta_unit": "fraction",
            "delta_reason_code": None,
            "quote_observed_at_utc": now.isoformat(),
            "spot_observed_at_utc": now.isoformat(),
            "snapshot_received_at_utc": now.isoformat(),
        }
    )

    wheel_model = (
        _wheel_call_model(symbol="NVDA", currency="USD")
        if direction == "call"
        else _wheel_put_model(symbol="NVDA", currency="USD", principal_anchor=10_100.0)
    )
    wheel_model["account"] = "acct_a"
    if direction == "call":
        wheel_model["batches"][0]["account"] = "acct_a"
        wheel_model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]["account"] = "acct_a"
    else:
        wheel_model["wheel_branches"][0]["account"] = "acct_a"

    runtime_config = {
        "portfolio": {"account": "acct_a", "broker": "富途"},
        "wheel": {
            "accounts": ["acct_a"],
            "call": _wheel_policy_1693(),
            "put": _wheel_policy_1693(),
        },
        "symbols": [
            {
                "symbol": "NVDA",
                "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111},
                "sell_put": {"enabled": False},
                "sell_call": {"enabled": False},
            }
        ],
    }

    snapshots: list[dict[str, Any]] = []
    for idx, cwd in enumerate((empty_cwd, other_round_cwd)):
        run_id = f"run-pl-{direction}-{idx}"
        report_dir = tmp_path / "output_runs" / run_id / "accounts" / "acct_a"
        report_dir.mkdir(parents=True, exist_ok=True)
        required_manifest = report_dir / "required_data_manifest.json"
        portfolio_manifest = report_dir / "prepared_portfolio_context.json"
        option_manifest = report_dir / "prepared_option_positions_context.json"
        for manifest in (required_manifest, portfolio_manifest, option_manifest):
            manifest.write_text("{}\n", encoding="utf-8")

        monkeypatch.setattr(
            pipeline_context,
            "build_pipeline_context",
            lambda **_kwargs: (
                cash_portfolio(
                    {
                        "stocks_by_symbol": {"NVDA": {"shares": 100, "can_sell_qty": 100}},
                        "cash_by_currency": {"USD": 100_000.0},
                    },
                    account="acct_a",
                ),
                {
                    "decision_snapshot_status": "trusted",
                    "decision_state_fingerprint": "f" * 64,
                    "locked_shares_status": "available",
                    "locked_shares_by_symbol": {},
                    "locked_shares_unavailable_by_symbol": {},
                    "cash_secured_total_by_ccy": {},
                    "cash_secured_unavailable_by_symbol": {},
                    "exchange_rates": {"rates": {"USDCNY": 7.2, "HKDCNY": 0.92}},
                    "wheel_read_model": deepcopy(wheel_model),
                },
                1 / 7.2,
                0.92,
            ),
        )
        monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
        monkeypatch.setattr(
            "src.application.ledger.reserve_verification.verify_current_futu_reserves_readonly",
            lambda **_kwargs: None,
        )
        monkeypatch.setattr(pipeline_symbol, "process_symbol", lambda *_args, **_kwargs: [])
        monkeypatch.setattr(
            pipeline,
            "resolve_frozen_required_data_csv_bytes_batch",
            lambda **_kwargs: {"frames": {"NVDA": pd.DataFrame([row])}},
        )

        monkeypatch.chdir(cwd)
        pipeline.run_watchlist_pipeline_default(
            py="python3",
            base=tmp_path,
            cfg=runtime_config,
            report_dir=report_dir,
            state_dir=report_dir / "state",
            shared_state_dir=tmp_path / "output_shared" / "state",
            required_data_dir=round_a_root,
            is_scheduled=True,
            top_n=3,
            symbol_timeout_sec=10,
            portfolio_timeout_sec=10,
            want_scan=True,
            no_context=False,
            symbols_arg=None,
            log=lambda _msg: None,
            want_fn=lambda name: name == "scan",
            source_account_run_id=run_id,
            required_data_snapshot_manifest=required_manifest,
            prepared_portfolio_context_manifest=portfolio_manifest,
            prepared_option_positions_context_manifest=option_manifest,
            account_config_sha256="e" * 64,
        )
        snapshots.append(load_wheel_candidate_snapshot(base=tmp_path, run_id=run_id, account="acct_a"))

    for snap in snapshots:
        batch_entry = snap["batches"][0]
        assert batch_entry["granted_contracts"] == 1, (batch_entry.get("reason_code"), batch_entry.get("candidate_status"))
        final = batch_entry["final_candidate"]
        assert final is not None
        assert final["earnings_evidence_status"] == "ready"
        assert final["earnings_reason_code"] is None
        assert final["earnings_snapshot_hash"] == round_a_hash
        assert final["earnings_artifact_path"] == expected_artifact
        assert final["earnings_event_dates"] == "2026-08-20"
    assert (
        snapshots[0]["batches"][0]["final_candidate"]["contract_symbol"]
        == snapshots[1]["batches"][0]["final_candidate"]["contract_symbol"]
    )


@pytest.mark.parametrize("direction", ["call", "put"])
def test_issue1693_in_memory_wheel_scan_without_input_root_never_reads_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
) -> None:
    other_round_cwd = tmp_path / "other_round_cwd"
    _write_us_earnings_snapshot(other_round_cwd, expiration=EXPIRATION_1693, event_date="2026-08-20")
    monkeypatch.chdir(other_round_cwd)

    now = rd_fixture.NOW
    row = phase2_opening_row(
        {
            "symbol": "NVDA",
            "market": "US",
            "option_type": direction,
            "expiration": EXPIRATION_1693,
            "dte": 17,
            "contract_symbol": "NVDA260821C00115000" if direction == "call" else "NVDA260821P00095000",
            "multiplier": 100,
            "currency": "USD",
            "strike": 115.0 if direction == "call" else 95.0,
            "spot": 110.0,
            "bid": 2.5,
            "ask": 2.6,
            "last_price": 2.55,
            "mid": 2.55,
            "open_interest": 500,
            "volume": 50,
            "implied_volatility": 0.35,
            "term_matched_rv": 0.183,
            "delta": 0.30 if direction == "call" else -0.30,
            "delta_source": "opend_market_snapshot.option_delta",
            "delta_unit": "fraction",
            "delta_reason_code": None,
            "quote_observed_at_utc": now.isoformat(),
            "spot_observed_at_utc": now.isoformat(),
            "snapshot_received_at_utc": now.isoformat(),
        }
    )
    policy = _wheel_policy_1693()
    fees = {
        "exchange_rate_converter": _converter(),
        "stock_exit_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
        "stock_assignment_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10.0},
    }
    if direction == "call":
        model = _wheel_call_model(symbol="NVDA", currency="USD")
        scan = run_wheel_call_scan(
            model, policy, {"frames": {"NVDA": pd.DataFrame([row])}}, {}, fees,
            decision_time_ms=int(now.timestamp() * 1000),
        )
        candidate = scan["raw_candidates"]["lot-1"][0]
    else:
        model = _wheel_put_model(symbol="NVDA", currency="USD", principal_anchor=10_100.0)
        scan = run_wheel_put_scan(
            model, policy, {"frames": {"NVDA": pd.DataFrame([row])}}, fees,
            decision_time_ms=int(now.timestamp() * 1000),
        )
        candidate = scan["raw_candidates"]["branch-put-1"][0]

    assert candidate["earnings_evidence_status"] == "data_unavailable"
    assert candidate["earnings_reason_code"] == "earnings_calendar_input_root_unavailable"
    assert candidate["earnings_snapshot_hash"] is None
    assert candidate["earnings_artifact_path"] is None


@pytest.mark.parametrize("mode", ["put", "call"])
def test_issue1693_ordinary_csp_and_cc_preserve_earnings_coverage_and_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    round_a_root, _manifest_path, _batch, rows = _build_sealed_wheel_frozen_batch(tmp_path)
    _write_us_earnings_snapshot(round_a_root, expiration=EXPIRATION_1693, event_date="2026-08-20")
    other_round_cwd = tmp_path / "ordinary_other_cwd"
    _write_us_earnings_snapshot(other_round_cwd, expiration=EXPIRATION_1693, event_date=None)
    monkeypatch.chdir(other_round_cwd)

    frame = pd.DataFrame(rows)

    def scan_and_evaluate() -> list[dict[str, Any]]:
        universe = run_candidate_scan(
            config=CandidateScanConfig(
                mode=mode,
                symbols=["NVDA"],
                input_root=round_a_root,
                min_dte=10,
                max_dte=30,
                min_strike=None,
                max_strike=None,
                min_open_interest=10,
                min_volume=1,
                max_spread_ratio=None,
                min_annualized_net_return=None,
                min_net_income=0,
                required_data_frames={"NVDA": frame},
                decision_now_utc=rd_fixture.NOW.isoformat(),
            ),
            deps=CandidateScanDependencies(
                compute_metrics_fn=lambda contract: calculate_opening_candidate_metrics(
                    contract.to_gate_payload(), mode=mode, avg_cost=None, now_utc=rd_fixture.NOW,
                ),
                build_row_fn=lambda contract, base, metrics: {
                    **contract.to_gate_payload(),
                    **metrics,
                    "net_income_cny": float(metrics["net_income"]) * 7.2,
                    "dte": base.dte,
                    "strike": base.strike,
                    "open_interest": base.open_interest,
                    "volume": base.volume,
                    "covered_contracts_available": 1,
                    "max_new_contracts": 1,
                },
            ),
        )
        return [
            evaluate_opening_candidate_policy(
                row,
                mode=mode,
                min_dte=10,
                max_dte=30,
                min_annualized_return=0.05,
                min_net_premium_cny=50.0,
                min_iv_rv_ratio=1.0,
                min_iv_minus_rv=0.0,
                max_spread_ratio=0.3,
                max_abs_delta=0.35,
                require_earnings_evidence=True,
                reject_known_earnings=True,
            )
            for row in universe.to_dict("records")
        ]

    # 1) Round A has blocking earnings event -> ordinary CSP/CC rejects on risk_earnings_event
    decisions_event = scan_and_evaluate()
    assert decisions_event
    assert all(not item["accepted"] for item in decisions_event)
    assert all(
        any(rej["reason"] == "risk_earnings_event" for rej in item["rejects"])
        for item in decisions_event
    )

    # 2) Round A earnings snapshot missing (even with valid file in cwd) -> ordinary CSP/CC fails closed
    (round_a_root / "earnings_calendar" / "US.json").unlink()
    decisions_missing = scan_and_evaluate()
    assert decisions_missing
    assert all(not item["accepted"] for item in decisions_missing)
    assert all(
        any(rej["reason"] == "risk_earnings_unavailable" for rej in item["rejects"])
        for item in decisions_missing
    )
