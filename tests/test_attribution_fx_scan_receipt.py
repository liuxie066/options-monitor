"""Comprehensive regression tests for Issues #1564, #1566 (Option B), and #1565."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cash_evidence_helpers import cash_portfolio
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.fee_calc import calc_futu_stock_fee
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.strategy_membership import resolve_trade_attribution
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.wheel import (
    build_wheel_event,
    evaluate_wheel_call_candidate,
    evaluate_wheel_call_cost_floor,
    project_wheel_linkage_candidates,
)
from notification_format_assertions import assert_mobile_flat_markdown
from src.application.futu_portfolio_context import build_futu_position_snapshot
from src.application.ledger import trade_attribution as ledger_attribution
from src.application.ledger.api import read_trade_attribution_facts, read_trade_attribution_snapshot
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import persist_trade_event_objects_atomically
from src.application.trades import attribution
from src.application.trades.auto_intake import _process_payload
from src.application.trades.receipt import build_trade_intake_receipt_message
from src.application.wheel import (
    build_wheel_read_model,
    capacity,
    finalize_wheel_capacity,
    load_wheel_scan_recommendation_evidence,
    run_wheel_call_scan,
    seal_wheel_candidate_snapshot,
)
from src.application.wheel.config import resolve_wheel_activation_descriptor
from src.infrastructure import exchange_rates as fx
from tests.candidate_snapshot_test_support import snapshot_dependency_rows as _snapshot_dependencies


_CN = ZoneInfo("Asia/Shanghai")


def _utc_ms(iso_text: str) -> int:
    return int(datetime.fromisoformat(iso_text.replace("Z", "+00:00")).timestamp() * 1000)


def _fx_row(rate: float, quoted: datetime, *, source: str = "tencent_quote") -> dict:
    return {
        "rate": rate,
        "source": source,
        "quote_at_utc": quoted.isoformat(),
        "observed_at_utc": quoted.isoformat(),
    }


def _multi_branch_call_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    market: str = "hk",
    branch_costs: tuple[float, ...] = (380.0, 450.0),
    call_strike: float = 400.0,
    call_expiration: str = "2027-01-28",
    call_contracts: int = 1,
    fill_at_iso: str = "2026-09-30T04:00:00Z",
    enable_v2_rules: bool = True,
    add_call_fill: bool = True,
) -> tuple[SQLiteOptionPositionsRepository, dict, list[str], str | None]:
    symbol = "0700.HK" if market == "hk" else "NVDA"
    currency = "HKD" if market == "hk" else "USD"
    multiplier = 100
    broker = "富途"
    ledger = tmp_path / "output_shared" / "state" / "option_positions.sqlite3"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(ledger)
    opened_ms = _utc_ms("2026-09-01T01:00:00Z")
    assign_ms = _utc_ms("2026-09-25T08:00:00Z")
    fill_ms = _utc_ms(fill_at_iso)
    config = {
        "market": market,
        "_resolved": {"market": market},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "wheel": {
            "accounts": ["lx"],
            "activation_by_account": {
                "lx": {"generation": 1, "activated_at_ms": opened_ms - 10_000, "deactivated_at_ms": None},
            },
        },
    }
    descriptor = resolve_wheel_activation_descriptor(config, market=market, account="lx")
    monkeypatch.setattr("src.application.ledger.repository_assigned_stock.now_ms", lambda: opened_ms - 10_000)
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.open_wheel_activation_window(
            market=market, account="lx", expected_current_generation=0,
            policy_hash=descriptor["policy_hash"], request_id=f"{market}-win",
            request_hash="b" * 64, conn=conn,
        )
        if enable_v2_rules:
            conn.execute(
                """INSERT INTO trade_attribution_policy_enablings
                (broker, physical_account_id, environment, account, market, policy_version,
                 effective_from_ms, created_at_ms, actor, request_id, request_hash)
                VALUES ('futu', '1001', 'REAL', 'lx', ?, 'trade_attribution.v2', ?, ?, 'fixture', ?, ?)""",
                (market, opened_ms, opened_ms, f"{market}-v2", "a" * 64),
            )
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    for idx, cost in enumerate(branch_costs):
        put_id = f"{market}-put-{idx}"
        put_contract = ContractKey.from_values(
            broker=broker, account="lx", underlying_symbol=symbol,
            option_type="put", strike=cost, expiration_ymd="2026-09-25",
        )
        put_exec = {"external_id_namespace": "futu.deal", "external_execution_id": put_id, "broker_account_ref": ref}
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=put_id, event_type="open", event_time_ms=opened_ms + idx * 1000,
            contract_key=put_contract, contracts=1, price=5, multiplier=multiplier, currency=currency,
            source="test", lot_id=f"lot-{put_id}",
            raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": put_id,
                         "external_event_key": f"futu:{put_id}", "execution_input": put_exec,
                         "execution_id": execution_identity_from_input(put_exec), "multiplier_source": "payload"},
        )])
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=f"{market}-assign-{idx}", event_type="assignment", event_time_ms=assign_ms + idx * 1000,
            contract_key=put_contract, contracts=1, price=0, multiplier=multiplier, currency=currency,
            source="test", target_lot_id=f"lot-{put_id}",
            raw_payload={"side": "buy", "target_lot_id": f"lot-{put_id}",
                         "stock_settlement": {"side": "buy", "shares": multiplier, "price": cost, "fees": 0,
                                              "currency": currency, "fee_provenance": {"basis": "actual", "source": "test"}}},
        )], wheel_start_enabled=True)
    branches = build_wheel_read_model(repo, "lx", fill_ms - 1000, market=market)["wheel_branches"]
    branch_ids = [b["wheel_branch_id"] for b in sorted(branches, key=lambda r: r["source_assignment_event_id"])]
    call_exec_key = None
    if add_call_fill:
        call_id = f"{market}-call-open"
        call_exec = {"external_id_namespace": "futu.deal", "external_execution_id": call_id, "broker_account_ref": ref}
        call_exec_key = execution_identity_from_input(call_exec)
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=call_id, event_type="open", event_time_ms=fill_ms,
            contract_key=ContractKey.from_values(
                broker=broker, account="lx", underlying_symbol=symbol,
                option_type="call", strike=call_strike, expiration_ymd=call_expiration,
            ),
            contracts=call_contracts, price=15.0, multiplier=multiplier, currency=currency,
            source="test", lot_id=f"lot-{call_id}",
            raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": call_id,
                         "external_event_key": f"futu:{call_id}", "execution_input": call_exec,
                         "execution_id": call_exec_key, "multiplier_source": "payload"},
        )])
    return repo, config, branch_ids, call_exec_key


def _call_observation(
    repo: SQLiteOptionPositionsRepository,
    *,
    market: str,
    now_ms: int,
    stock_qty: int = 200,
    usdcny: float = 7.2001,
    hkdcny: float = 0.9201,
    cash_by_currency: dict[str, float] | None = None,
    fx_status: str = "ready",
    authority_account_id: str = "1001",
    cash_ttl: int = 300,
) -> dict:
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    observed_iso = datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat()
    symbol_code = "HK.00700" if market == "hk" else "US.NVDA"
    positions = [{"code": symbol_code, "sec_type": "STOCK", "qty": stock_qty, "can_sell_qty": stock_qty}]
    for fact in read_trade_attribution_facts(repo, account="lx"):
        if fact["contracts_open"] <= 0:
            continue
        c = fact["contract_key"]
        expiry = c["expiration_ymd"]
        strike = float(c["strike"])
        positions.append({
            "code": f"{symbol_code}{expiry.replace('-', '')[2:]}C{int(strike * 1000):08d}",
            "stock_owner": symbol_code,
            "sec_type": "OPTION",
            "qty": -fact["contracts_open"],
            "option_type": "CALL",
            "option_strike_price": strike,
            "strike_time": expiry,
            "multiplier": int(fact["multiplier"]),
        })
    snapshot = build_futu_position_snapshot(
        rows=positions,
        broker_account_ref={**ref, "account_label": "lx", "broker_account_id": "futu:REAL:1001"},
        markets=[market.upper()],
        asset_types=["stock", "option"],
        completeness="complete",
        observed_at_utc=observed_iso,
    )
    portfolio = cash_portfolio({
        "cash_source_observed_at": observed_iso,
        "capacity_authority": {
            "status": "available",
            "logical_account": "lx",
            "futu_account_id": authority_account_id,
            "trd_env": "REAL",
            "market": market,
        },
        "position_snapshot_input": snapshot,
        "cash_by_currency": cash_by_currency or ({"HKD": 50_000.0} if market == "hk" else {"USD": 50_000.0}),
        "exchange_rates": {
            "rates": {"USDCNY": usdcny, "HKDCNY": hkdcny},
            "pairs": {
                "USDCNY": {"rate": usdcny, "source": "tencent_quote", "quote_at_utc": observed_iso, "observed_at_utc": observed_iso},
                "HKDCNY": {"rate": hkdcny, "source": "tencent_quote", "quote_at_utc": observed_iso, "observed_at_utc": observed_iso},
            },
        },
        "exchange_rate_status": fx_status,
    }, account_id="1001")
    portfolio["cash_snapshot"]["max_age_sec"] = cash_ttl
    return {"portfolio": portfolio}


def _seal_call_snapshot_via_real_pipeline(
    *,
    base: Path,
    run_id: str,
    repo: SQLiteOptionPositionsRepository,
    market: str,
    sealed_at_iso: str,
    strike: float = 400.0,
    spot: float = 390.0,
    expiration: str = "2027-01-28",
    stock_qty: int = 200,
) -> dict:
    """Produce a genuine wheel_candidate_snapshot.v3 via run_wheel_call_scan -> finalize_wheel_capacity -> seal."""
    from conftest import phase2_opening_row

    decision_ms = _utc_ms(sealed_at_iso)
    symbol = "0700.HK" if market == "hk" else "NVDA"
    currency = "HKD" if market == "hk" else "USD"
    model = build_wheel_read_model(repo, "lx", decision_ms, market=market)
    for b in model["wheel_branches"]:
        b["monitoring_gate"] = "enabled"
    row = phase2_opening_row({
        "symbol": symbol,
        "option_type": "call",
        "currency": currency,
        "multiplier": 100,
        "contract_symbol": f"{symbol}-{expiration}-{int(strike)}C",
        "expiration": expiration,
        "dte": 120,
        "strike": strike,
        "spot": spot,
        "bid": 15.0,
        "ask": 15.4,
        "mid": 15.2,
        "delta": 0.25,
        "implied_volatility": 0.40,
        "realized_volatility_estimate": 0.25,
        "open_interest": 500,
        "volume": 200,
        "snapshot_received_at_utc": sealed_at_iso,
        "spot_observed_at_utc": sealed_at_iso,
    })
    frame = pd.DataFrame([row])
    coverage_fact = {
        "account": "lx",
        "symbol": symbol,
        "status": "available",
        "reason": None,
        "shares_total": stock_qty,
        "shares_can_sell": stock_qty,
        "shares_eligible": stock_qty,
        "shares_locked": 0,
        "shares_reserved": 0,
        "shares_available_for_cover": stock_qty,
        "capacity_identity_hash": "c" * 64,
    }
    policy = {
        "min_dte": 14,
        "max_dte": 180,
        "min_abs_delta": 0.10,
        "max_abs_delta": 0.40,
        "min_annualized_net_premium_return": 0.01,
        "min_net_premium_cny": 10.0,
        "min_iv_rv_ratio": 0.5,
        "min_iv_minus_rv": 0.0,
        "max_spread_ratio": 0.5,
        "min_open_interest": 1,
        "min_volume": 1,
    }
    from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates

    converter = CurrencyConverter(
        ExchangeRates(
            usd_per_cny=1.0 / 7.2,
            cny_per_hkd=0.92,
        )
    )
    scan = run_wheel_call_scan(
        model, policy, {symbol: frame}, {symbol: coverage_fact},
        {"exchange_rate_converter": converter}, decision_time_ms=decision_ms,
    )
    finalized = finalize_wheel_capacity(
        account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_call_candidates=[], coverage_facts=[coverage_fact],
    )
    return seal_wheel_candidate_snapshot(
        base=base,
        run_id=run_id,
        account="lx",
        market=market,
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=_snapshot_dependencies(),
        scope_results=finalized["scope_results"],
        batches=finalized["batches"],
        capacity_allocations=finalized["allocations"],
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at=sealed_at_iso,
    )


# ---------------------------------------------------------------------------
# Issue #1564 Layer 1 (Call) & Layer 2 (Put + FX cache reuse)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("market", ["hk", "us"])
@pytest.mark.parametrize("noise", ["fx_rates", "fx_status", "cash", "cash_ttl"])
def test_1564_layer1_call_confirmation_ignores_fx_and_cash_jitter(tmp_path, monkeypatch, market, noise):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 1000
    repo, config, _branches, _exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market=market, branch_costs=(380.0,), call_strike=400.0,
        call_expiration="2027-01-28", fill_at_iso=fill_iso,
    )
    obs1 = _call_observation(repo, market=market, now_ms=now_ms - 500, stock_qty=100, usdcny=7.2001, hkdcny=0.9201)
    obs2 = _call_observation(
        repo, market=market, now_ms=now_ms, stock_qty=100,
        usdcny=7.2099 if noise == "fx_rates" else 7.2001,
        hkdcny=0.9299 if noise == "fx_rates" else 0.9201,
        fx_status="unavailable_stale" if noise == "fx_status" else "ready",
        cash_by_currency=({"HKD": 12_345.0} if market == "hk" else {"USD": 12_345.0}) if noise == "cash" else None,
        cash_ttl=60 if noise == "cash_ttl" else 300,
    )
    obs_iter = iter([obs1, obs2])
    monkeypatch.setattr(attribution, "attribution_runtime", lambda **_: (repo, config, {"runtime_root": str(tmp_path), "config_path": str(tmp_path / "c.json")}, {}))
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: next(obs_iter))
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)

    prepared, _, _ = attribution.trade_attribution_read({"account": "lx", "config_key": market, "prepare_confirmation": True})
    call_row = next(r for r in prepared["rows"] if r["contract_key"]["option_type"] == "call")
    model = build_wheel_read_model(repo, "lx", now_ms, market=market)
    linkage = next(r for r in model["linkage_candidates"] if r["call_record_id"] == call_row["lot_id"])
    res = attribution.confirm_wheel_linkage(
        repo, account="lx", option_lot_id=call_row["lot_id"],
        wheel_branch_id=linkage["wheel_branch_id"], direction="call",
        linkage_candidate_id=linkage["linkage_candidate_id"],
        expected_input_hash=call_row["input_hash"],
        expected_batch_generation_hash=linkage["batch_generation_hash"],
        request_id=f"confirm-{market}-{noise}", actor="operator",
        config=config, runtime_root=tmp_path, apply_changes=True,
    )
    assert res["status"] == "confirmed"


@pytest.mark.parametrize("market", ["hk", "us"])
@pytest.mark.parametrize("change", ["positions", "authority"])
def test_1564_layer1_call_still_rejects_position_or_authority_change(tmp_path, monkeypatch, market, change):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 1000
    repo, config, _branches, _exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market=market, branch_costs=(380.0,), call_strike=400.0, fill_at_iso=fill_iso,
    )
    obs1 = _call_observation(repo, market=market, now_ms=now_ms - 500, stock_qty=100)
    obs2 = _call_observation(
        repo, market=market, now_ms=now_ms,
        stock_qty=0 if change == "positions" else 100,
        authority_account_id="9999" if change == "authority" else "1001",
    )
    obs_iter = iter([obs1, obs2])
    monkeypatch.setattr(attribution, "attribution_runtime", lambda **_: (repo, config, {"runtime_root": str(tmp_path), "config_path": str(tmp_path / "c.json")}, {}))
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: next(obs_iter))
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)

    prepared, _, _ = attribution.trade_attribution_read({"account": "lx", "config_key": market, "prepare_confirmation": True})
    call_row = next(r for r in prepared["rows"] if r["contract_key"]["option_type"] == "call")
    model = build_wheel_read_model(repo, "lx", now_ms, market=market)
    linkage = next(r for r in model["linkage_candidates"] if r["call_record_id"] == call_row["lot_id"])
    before = repo.list_trade_events()
    with pytest.raises(ValueError, match="attribution evidence changed"):
        attribution.confirm_wheel_linkage(
            repo, account="lx", option_lot_id=call_row["lot_id"],
            wheel_branch_id=linkage["wheel_branch_id"], direction="call",
            linkage_candidate_id=linkage["linkage_candidate_id"],
            expected_input_hash=call_row["input_hash"],
            expected_batch_generation_hash=linkage["batch_generation_hash"],
            request_id=f"reject-{market}-{change}", actor="operator",
            config=config, runtime_root=tmp_path, apply_changes=True,
        )
    assert repo.list_trade_events() == before


@pytest.mark.parametrize("mode", ["fresh", "holiday_carried"])
def test_1564_layer2_reuse_fresh_cache_skips_http_and_writes(tmp_path, monkeypatch, mode):
    path = tmp_path / "rate_cache.json"
    quoted = datetime(2026, 9, 30, 14, 0, tzinfo=_CN).astimezone(timezone.utc)
    now = (
        datetime(2026, 9, 30, 14, 5, tzinfo=_CN).astimezone(timezone.utc)
        if mode == "fresh"
        else datetime(2026, 10, 2, 10, 0, tzinfo=_CN).astimezone(timezone.utc)
    )
    path.write_text(json.dumps({
        "schema_version": 2,
        "pairs": {"USDCNY": _fx_row(7.2, quoted), "HKDCNY": _fx_row(0.92, quoted)},
    }), encoding="utf-8")
    before = path.read_bytes()

    def forbidden_fetch(**kwargs):
        raise AssertionError("fresh cache must not invoke live FX fetch")

    monkeypatch.setattr(fx, "fetch_market_exchange_rates", forbidden_fetch)
    snap1 = fx.current_exchange_rate_snapshot(cache_path=path, now=now, write_cache=False, reuse_fresh_cache=True)
    snap2 = fx.current_exchange_rate_snapshot(cache_path=path, now=now, write_cache=False, reuse_fresh_cache=True)
    assert snap1["rates"] == snap2["rates"] == {"USDCNY": 7.2, "HKDCNY": 0.92}
    assert {row["quality"] for row in snap1["pairs"].values()} == {mode}
    assert path.read_bytes() == before
    assert not path.with_suffix(".json.lock").exists()


def test_1564_layer2_cold_cache_resamples_evaluated_after_fetch(tmp_path, monkeypatch):
    """Medium-1: live fetch returning a quote newer than pre-fetch clock must not be dropped."""
    path = tmp_path / "rate_cache.json"
    t0 = datetime(2026, 9, 30, 10, 0, 0, tzinfo=_CN).astimezone(timezone.utc)
    t1 = t0 + timedelta(seconds=3)
    clock = [t0]

    def fake_utc_now():
        return clock[0]

    def slow_fetch(**kwargs):
        clock[0] = t1
        return {"pairs": {"USDCNY": _fx_row(7.21, t1), "HKDCNY": _fx_row(0.921, t1)}}

    monkeypatch.setattr(fx, "_utc_now", fake_utc_now)
    monkeypatch.setattr(fx, "fetch_market_exchange_rates", slow_fetch)
    snap = fx.current_exchange_rate_snapshot(cache_path=path, write_cache=False, reuse_fresh_cache=True)
    assert snap["rates"] == {"USDCNY": 7.21, "HKDCNY": 0.921}
    assert not path.exists()


@pytest.mark.parametrize("market", ["hk", "us"])
def test_1564_layer2_put_confirmation_tolerates_fx_tick_but_enforces_risk_gates(tmp_path, monkeypatch, market):
    from test_attribution_capacity_evidence import _CASH_NOW, _cross_market_cash_observation, _cross_market_put_scope

    repo, configs, fills, branches = _cross_market_put_scope(tmp_path, monkeypatch)
    # Add a fresh unlinked Put fill on the same market so we can test prepare_confirmation -> confirm
    config = configs[(market, "lx", "REAL")]
    symbol, currency = ("0700.HK", "HKD") if market == "hk" else ("NVDA", "USD")
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    # Build a second independent Put branch or inspect input_hash directly on existing & fresh Put
    obs_base = _cross_market_cash_observation(repo, market=market, cash_hkd=200_000)
    obs_tick = deepcopy(obs_base)
    obs_tick["portfolio"]["exchange_rates"]["rates"] = {"USDCNY": 7.0005, "HKDCNY": 0.9005}
    for pair, rate in (("USDCNY", 7.0005), ("HKDCNY", 0.9005)):
        obs_tick["portfolio"]["exchange_rates"]["pairs"][pair]["rate"] = rate

    snap = read_trade_attribution_snapshot(repo, account="lx", market=market)
    v1 = attribution.build_trade_attribution_view(snap, config=config, account="lx", market=market, now_ms=_CASH_NOW, capacity_observation=obs_base)
    v2 = attribution.build_trade_attribution_view(snap, config=config, account="lx", market=market, now_ms=_CASH_NOW, capacity_observation=obs_tick)
    key = fills[f"{market}-lx-REAL"]
    r1 = next(r for r in v1["rows"] if r["execution_key"] == key)
    r2 = next(r for r in v2["rows"] if r["execution_key"] == key)
    assert r1["input_hash"] == r2["input_hash"]

    # Risk gate 1: FX stale/unavailable must change input_hash
    obs_stale = deepcopy(obs_base)
    obs_stale["portfolio"]["exchange_rate_status"] = "unavailable_stale"
    v_stale = attribution.build_trade_attribution_view(snap, config=config, account="lx", market=market, now_ms=_CASH_NOW, capacity_observation=obs_stale)
    r_stale = next(r for r in v_stale["rows"] if r["execution_key"] == key)
    assert r_stale["input_hash"] != r1["input_hash"]

    # Risk gate 2: FX crash making cross-currency cash insufficient must change candidate reason_codes & input_hash
    if market == "us":
        obs_crash = _cross_market_cash_observation(repo, market="us", cash_hkd=200_000)
        v_ok = attribution.build_trade_attribution_view(snap, config=config, account="lx", market="us", now_ms=_CASH_NOW, capacity_observation=obs_crash)
        r_ok = next(r for r in v_ok["rows"] if r["execution_key"] == key)
        assert r_ok["candidates"][0]["eligible"] is True
        obs_crashed = deepcopy(obs_crash)
        obs_crashed["portfolio"]["exchange_rates"]["pairs"]["HKDCNY"]["rate"] = 0.5
        if isinstance(obs_crashed["portfolio"]["exchange_rates"].get("rates"), dict):
            obs_crashed["portfolio"]["exchange_rates"]["rates"]["HKDCNY"] = 0.5
        v_bad = attribution.build_trade_attribution_view(snap, config=config, account="lx", market="us", now_ms=_CASH_NOW, capacity_observation=obs_crashed)
        r_bad = next(r for r in v_bad["rows"] if r["execution_key"] == key)
        assert r_bad["input_hash"] != r_ok["input_hash"]
        assert "account_cash_capacity_exceeded" in r_bad["candidates"][0]["reason_codes"]

    # Risk gate 3: cash_by_currency change must still change Put input_hash
    obs_cash = deepcopy(obs_base)
    obs_cash["portfolio"]["cash_by_currency"]["HKD"] = 199_999
    v_cash = attribution.build_trade_attribution_view(snap, config=config, account="lx", market=market, now_ms=_CASH_NOW, capacity_observation=obs_cash)
    r_cash = next(r for r in v_cash["rows"] if r["execution_key"] == key)
    assert r_cash["input_hash"] != r1["input_hash"]


# ---------------------------------------------------------------------------
# Issue #1566 (Cost floor reuse, real snapshot pipeline, narrowing, replay, rebind)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("currency,strike,cost_basis,expected_meets", [
    ("HKD", 400.0, 38_000.0, True),
    ("HKD", 400.0, 40_000.0, False),  # strike*100 - fee < 40_000
    ("USD", 120.0, 11_000.0, True),
    ("USD", 120.0, 12_000.0, False),
])
def test_1566_cost_floor_helper_matches_wheel_evaluation_and_preserves_errors(currency, strike, cost_basis, expected_meets):
    fee = calc_futu_stock_fee(currency, strike, shares=100, is_sell=True)
    helper = evaluate_wheel_call_cost_floor(
        strike=strike, covered_shares=100, shares_remaining=100,
        remaining_stock_cost_basis=cost_basis, stock_exit_fee_amount=fee, stock_exit_fee_basis="estimated",
    )
    assert helper["meets_cost_floor"] is expected_meets
    assert helper["reason_code"] == (None if expected_meets else "wheel_call_strike_below_cost_floor")

    batch = {
        "symbol": "0700.HK" if currency == "HKD" else "NVDA",
        "currency": currency,
        "shares_remaining": 100,
        "remaining_stock_cost_basis": cost_basis,
        "realized_sell_put_net_pnl": 500.0,
        "realized_prior_call_net_pnl": 0.0,
        "realized_prior_stock_sale_net_pnl": 0.0,
    }
    cand = {"currency": currency, "multiplier": 100, "delta": 0.25, "strike": strike, "spot": strike - 10, "net_income": 200.0}
    policy = {"min_abs_delta": 0.1, "max_abs_delta": 0.4}
    full = evaluate_wheel_call_candidate(batch, cand, policy, {"amount": fee, "basis": "estimated"}, 1)
    assert ("wheel_call_strike_below_cost_floor" in full["reason_codes"]) is (not expected_meets)

    # Error fidelity check (Medium-3): negative cost basis preserves data_unavailable + exact reason code
    bad = evaluate_wheel_call_candidate({**batch, "remaining_stock_cost_basis": -1}, cand, policy, {"amount": fee, "basis": "estimated"}, 1)
    assert bad["wheel_candidate_status"] == "data_unavailable"
    assert "remaining_stock_cost_basis_unavailable" in bad["reason_codes"]


@pytest.mark.parametrize("market,scan_iso,fill_iso,post_scan_iso", [
    ("hk", "2026-09-30T02:00:00Z", "2026-09-30T04:00:00Z", "2026-09-30T05:00:00Z"),
    # US EDT: 2026-09-30T14:30Z = 10:30 EDT; fill 2026-09-30T19:30Z = 15:30 EDT (2026-10-01 03:30 HKT!)
    ("us", "2026-09-30T14:30:00Z", "2026-09-30T19:30:00Z", "2026-09-30T20:00:00Z"),
])
def test_1566_real_sealed_snapshot_pipeline_auto_narrows_and_replays_after_cleanup(
    tmp_path, monkeypatch, market, scan_iso, fill_iso, post_scan_iso,
):
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market=market, branch_costs=(380.0, 450.0),
        call_strike=400.0, call_expiration="2027-01-28", fill_at_iso=fill_iso,
    )
    low_branch, high_branch = branches
    # Seal genuine wheel_candidate_snapshot.v3 via real scanning + capacity pipeline (uses "expiration", not "expiration_ymd")
    snap = _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T020000Z-real", repo=repo, market=market,
        sealed_at_iso=scan_iso, strike=400.0, spot=390.0, expiration="2027-01-28", stock_qty=200,
    )
    # Confirm real snapshot final_candidate uses "expiration" and NOT "expiration_ymd"
    low_batch = next(b for b in snap["batches"] if b["wheel_branch_id"] == low_branch)
    assert low_batch["final_candidate"] is not None
    assert "expiration" in low_batch["final_candidate"] and "expiration_ymd" not in low_batch["final_candidate"]

    # Also seal a post-fill scan (must be ignored by causality sealed_at_ms <= fill_time_ms)
    _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T200000Z-post", repo=repo, market=market,
        sealed_at_iso=post_scan_iso, strike=420.0, spot=410.0, expiration="2027-01-28", stock_qty=200,
    )

    now_ms = _utc_ms(fill_iso) + 5000
    obs = _call_observation(repo, market=market, now_ms=now_ms, stock_qty=200)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs)
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)

    # Verify view ranking, objective evidence, and stability before & after post-fill scan
    rows = read_trade_attribution_snapshot(repo, account="lx", market=market)
    facts = ledger_attribution.trade_attribution_facts_from_events(rows["trade_events"], account="lx")
    evidence = load_wheel_scan_recommendation_evidence(runtime_root=tmp_path, account="lx", market=market, facts=facts)
    view = attribution.build_trade_attribution_view(
        rows, config=config, account="lx", market=market, now_ms=now_ms,
        capacity_observation=obs, wheel_scan_evidence=evidence,
    )
    call_row = next(r for r in view["rows"] if r["execution_key"] == exec_key)
    assert call_row["candidate_ids"] == [f"wheel:{low_branch}", f"wheel:{high_branch}"]
    assert call_row["candidates"][0]["meets_cost_floor"] is True
    assert call_row["candidates"][0]["scan_recommendation_matched"] is True
    assert call_row["candidates"][1]["meets_cost_floor"] is False
    assert call_row["candidates"][1]["cost_floor_reason_code"] == "wheel_call_strike_below_cost_floor"
    assert "wheel_call_strike_below_cost_floor" not in call_row["candidates"][1]["reason_codes"]
    assert call_row["selected_candidate_id"] == f"wheel:{low_branch}"
    assert "wheel_call_narrowed_by_cost_floor_and_scan" in call_row["reason_codes"]

    # Reconcile auto-commits to low_branch with narrowing_basis audit record
    rec = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market=market,
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert rec["linked"] == 1 and rec["conflicts"] == 0 and rec["errors"] == [], rec
    linked = next(r for r in read_trade_attribution_facts(repo, account="lx") if r["execution_key"] == exec_key)
    assert linked["status"] == "linked" and linked["origin"] == "rule" and linked["wheel_branch_id"] == low_branch
    assert linked["narrowing_basis"]["wheel_branch_id"] == low_branch
    assert set(linked["acknowledged_candidate_ids"]) == {f"wheel:{low_branch}", f"wheel:{high_branch}"}

    # Delete output_runs/ completely (simulating 14-day cleanup) and replay -> MUST stay linked with zero conflict!
    shutil.rmtree(tmp_path / "output_runs")
    after_cleanup = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market=market,
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert after_cleanup["linked"] == 0 and after_cleanup["conflicts"] == 0 and after_cleanup["errors"] == []
    next_day_ms = now_ms + 86_400_000
    obs_next_day = _call_observation(repo, market=market, now_ms=next_day_ms, stock_qty=200)
    replay_view = attribution.build_trade_attribution_view(
        read_trade_attribution_snapshot(repo, account="lx", market=market),
        config=config, account="lx", market=market, now_ms=next_day_ms,
        capacity_observation=obs_next_day, wheel_scan_evidence=None,
    )
    replayed = next(r for r in replay_view["rows"] if r["execution_key"] == exec_key)
    assert replayed["status"] == "linked" and replayed["reason_codes"] == ["existing_attribution_preserved"]

    # Manual override / rebind of the rule-narrowed link to high_branch (below cost floor) succeeds!
    monkeypatch.setattr(attribution.time, "time", lambda: next_day_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: next_day_ms / 1000)
    rebound = attribution.apply_trade_attribution(
        repo, account="lx", market=market, config=config, execution_key=exec_key,
        candidate_id=f"wheel:{high_branch}", expected_input_hash=replayed["input_hash"],
        request_id="manual-rebind-high", actor="wechat:operator", manual=True,
        capacity_observation=obs_next_day,
    )
    assert rebound["status"] == "linked" and rebound["origin"] == "manual" and rebound["wheel_branch_id"] == high_branch
    assert "narrowing_basis" not in rebound


def test_1566_manual_rebind_to_ordinary_requires_complete_evidence(tmp_path, monkeypatch):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0), call_strike=400.0, fill_at_iso=fill_iso,
    )
    _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T020000Z-real", repo=repo, market="hk",
        sealed_at_iso="2026-09-30T02:00:00Z", strike=400.0, spot=390.0, stock_qty=200,
    )
    obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs)
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)
    rec = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market="hk",
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert rec["linked"] == 1
    snap = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    # Missing history (combo_evidence complete=False) must still reject release to ordinary
    incomplete_view = attribution.build_trade_attribution_view(
        snap, config=config, account="lx", market="hk", now_ms=now_ms,
        combo_evidence={"complete": False}, capacity_observation=obs,
    )
    row_inc = next(r for r in incomplete_view["rows"] if r["execution_key"] == exec_key)
    with pytest.raises(ValueError, match="identity or dependencies changed"):
        attribution.apply_trade_attribution(
            repo, account="lx", market="hk", config=config, execution_key=exec_key,
            candidate_id="ordinary", expected_input_hash=row_inc["input_hash"],
            request_id="rebind-ordinary-incomplete", actor="wechat:op", manual=True,
            combo_evidence={"complete": False}, capacity_observation=obs,
        )
    # With complete evidence, manual rebind of rule-narrowed link to ordinary succeeds
    complete_view = attribution.build_trade_attribution_view(
        snap, config=config, account="lx", market="hk", now_ms=now_ms,
        combo_evidence={"complete": True}, capacity_observation=obs,
    )
    row_ok = next(r for r in complete_view["rows"] if r["execution_key"] == exec_key)
    rebound = attribution.apply_trade_attribution(
        repo, account="lx", market="hk", config=config, execution_key=exec_key,
        candidate_id="ordinary", expected_input_hash=row_ok["input_hash"],
        request_id="rebind-ordinary-ok", actor="wechat:op", manual=True,
        combo_evidence={"complete": True}, capacity_observation=obs,
    )
    assert rebound["status"] == "ordinary" and rebound["origin"] == "manual"


def test_1566_blocker1_and_note1_new_or_not_applicable_branch_blocks_auto_narrowing(tmp_path, monkeypatch):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0), call_strike=400.0, fill_at_iso=fill_iso,
    )
    low_branch, high_branch = branches
    obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
    rows = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    base_snap = {
        "run_id": "20260930T020000Z-s1",
        "snapshot_hash": "d" * 64,
        "sealed_at_utc": "2026-09-30T02:00:00+00:00",
        "sealed_at_ms": _utc_ms("2026-09-30T02:00:00Z"),
        "sealed_local_date": "2026-09-30",
        "market": "hk",
        "account": "lx",
        "scopes": {"0700.HK": {"status": "completed", "reason_code": "candidates_found"}},
        "recommendations": [{
            "wheel_branch_id": low_branch, "stock_lot_id": low_branch, "symbol": "0700.HK",
            "expiration_ymd": "2027-01-28", "strike": "400", "multiplier": 100,
            "candidate_id": "wheel:cand-1", "granted_contracts": 1,
        }],
    }
    # Case 1 (Blocker-1): high_branch was activated after 10:00 scan (absent from scanned_branches)
    ev_missing = {"snapshots": [{**base_snap, "scanned_branches": {
        low_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
    }}]}
    # Case 2 (Note-1): high_branch existed at 10:00 scan but was not_applicable (e.g. covered then released before fill)
    ev_not_applicable = {"snapshots": [{**base_snap, "scanned_branches": {
        low_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
        high_branch: {"symbol": "0700.HK", "candidate_status": "not_applicable", "reason_code": "wheel_call_open", "candidate_evidence_reason": None},
    }}]}
    # Case 3: partial_data scope blocks auto-narrowing even when both branches completed
    ev_partial = {"snapshots": [{
        **base_snap,
        "scopes": {"0700.HK": {"status": "completed", "reason_code": "partial_data"}},
        "scanned_branches": {
            low_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
            high_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
        },
    }]}
    for evidence in (ev_missing, ev_not_applicable, ev_partial):
        view = attribution.build_trade_attribution_view(
            rows, config=config, account="lx", market="hk", now_ms=now_ms,
            capacity_observation=obs, wheel_scan_evidence=evidence,
        )
        call_row = next(r for r in view["rows"] if r["execution_key"] == exec_key)
        assert call_row["selected_candidate_id"] is None
        assert call_row["reason_codes"] == ["multiple_strategy_candidates"]
        # Recommendation still sorts low_branch first for operator visibility
        assert call_row["candidates"][0]["wheel_branch_id"] == low_branch
        assert call_row["candidates"][0]["scan_recommendation_matched"] is True


def test_1566_high2_over_recommended_contracts_blocks_auto_narrowing(tmp_path, monkeypatch):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0),
        call_strike=400.0, call_contracts=2, fill_at_iso=fill_iso,
    )
    low_branch, high_branch = branches
    obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
    rows = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    ev = {"snapshots": [{
        "run_id": "20260930T020000Z-s1", "snapshot_hash": "d" * 64,
        "sealed_at_utc": "2026-09-30T02:00:00+00:00", "sealed_at_ms": _utc_ms("2026-09-30T02:00:00Z"),
        "sealed_local_date": "2026-09-30", "market": "hk", "account": "lx",
        "scopes": {"0700.HK": {"status": "completed", "reason_code": "candidates_found"}},
        "scanned_branches": {
            low_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
            high_branch: {"symbol": "0700.HK", "candidate_status": "completed", "reason_code": None, "candidate_evidence_reason": None},
        },
        "recommendations": [{
            "wheel_branch_id": low_branch, "stock_lot_id": low_branch, "symbol": "0700.HK",
            "expiration_ymd": "2027-01-28", "strike": "400", "multiplier": 100,
            "candidate_id": "wheel:cand-1", "granted_contracts": 1,  # < fill contracts (2)
        }],
    }]}
    view = attribution.build_trade_attribution_view(
        rows, config=config, account="lx", market="hk", now_ms=now_ms,
        capacity_observation=obs, wheel_scan_evidence=ev,
    )
    call_row = next(r for r in view["rows"] if r["execution_key"] == exec_key)
    assert call_row["selected_candidate_id"] is None
    assert call_row["reason_codes"] == ["multiple_strategy_candidates"]
    assert call_row["candidates"][0]["scan_recommendation"]["covers_fill"] is False


def test_1566_high4_scandir_pruning_and_lazy_validation_stops_on_first_hit(tmp_path, monkeypatch):
    from src.application.wheel import candidate_snapshot as snap_mod

    fill_iso = "2026-09-30T04:00:00Z"
    repo, _config, _branches, _exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0), call_strike=400.0, fill_at_iso=fill_iso,
    )
    # Create an old-date run directory (must be pruned without opening) + two same-day runs + one corrupt newer run
    old_dir = tmp_path / "output_runs" / "20260901T020000Z-old" / "accounts" / "lx" / "state"
    old_dir.mkdir(parents=True)
    (old_dir / snap_mod.WHEEL_CANDIDATE_SNAPSHOT_FILE).write_text("{not-json", encoding="utf-8")

    _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T010000Z-earlier", repo=repo, market="hk",
        sealed_at_iso="2026-09-30T01:00:00Z", strike=400.0, spot=390.0, stock_qty=200,
    )
    _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T020000Z-latest", repo=repo, market="hk",
        sealed_at_iso="2026-09-30T02:00:00Z", strike=400.0, spot=390.0, stock_qty=200,
    )
    # Corrupt run sealed at 03:00 (must be skipped safely so 02:00 wins, and 01:00 is NEVER validated)
    corrupt_snap = _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T030000Z-corrupt", repo=repo, market="hk",
        sealed_at_iso="2026-09-30T03:00:00Z", strike=400.0, spot=390.0, stock_qty=200,
    )
    corrupt_path = tmp_path / "output_runs" / "20260930T030000Z-corrupt" / "accounts" / "lx" / "state" / snap_mod.WHEEL_CANDIDATE_SNAPSHOT_FILE
    tampered = deepcopy(corrupt_snap)
    tampered["opening_status"] = "no_candidate"
    corrupt_path.write_text(json.dumps(tampered), encoding="utf-8")

    validated_runs: list[str] = []
    original_load = snap_mod.load_wheel_candidate_snapshot

    def tracked_load(*, base: Path, run_id: str, account: str):
        validated_runs.append(run_id)
        return original_load(base=base, run_id=run_id, account=account)

    monkeypatch.setattr(snap_mod, "load_wheel_candidate_snapshot", tracked_load)
    rows = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    facts = ledger_attribution.trade_attribution_facts_from_events(rows["trade_events"], account="lx")
    evidence = snap_mod.load_wheel_scan_recommendation_evidence(
        runtime_root=tmp_path, account="lx", market="hk", facts=facts,
    )
    assert validated_runs == ["20260930T030000Z-corrupt", "20260930T020000Z-latest"]
    assert [s["run_id"] for s in evidence["snapshots"]] == ["20260930T020000Z-latest"]


def test_1566_manual_confirm_below_cost_floor_remains_admissible(tmp_path, monkeypatch):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0), call_strike=400.0, fill_at_iso=fill_iso,
    )
    _low_branch, high_branch = branches
    obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
    monkeypatch.setattr(attribution, "attribution_runtime", lambda **_: (repo, config, {"runtime_root": str(tmp_path), "config_path": str(tmp_path / "c.json")}, {}))
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs)
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)

    prepared, _, _ = attribution.trade_attribution_read({"account": "lx", "config_key": "hk", "prepare_confirmation": True})
    call_row = next(r for r in prepared["rows"] if r["execution_key"] == exec_key)
    model = build_wheel_read_model(repo, "lx", now_ms, market="hk")
    linkage = next(
        r for r in model["linkage_candidates"]
        if r["call_record_id"] == call_row["lot_id"] and r["wheel_branch_id"] == high_branch
    )
    confirmed = attribution.confirm_wheel_linkage(
        repo, account="lx", option_lot_id=call_row["lot_id"],
        wheel_branch_id=high_branch, direction="call",
        linkage_candidate_id=linkage["linkage_candidate_id"],
        expected_input_hash=call_row["input_hash"],
        expected_batch_generation_hash=linkage["batch_generation_hash"],
        request_id="confirm-below-floor", actor="operator",
        config=config, runtime_root=tmp_path, apply_changes=True,
    )
    assert confirmed["status"] == "confirmed"
    fact = next(r for r in read_trade_attribution_facts(repo, account="lx") if r["execution_key"] == exec_key)
    assert fact["status"] == "linked" and fact["wheel_branch_id"] == high_branch and fact["origin"] == "manual"


def test_1566_unaccepted_narrowing_basis_is_ignored_and_conflict_passthrough_stable(tmp_path, monkeypatch):
    fill_iso = "2026-09-30T04:00:00Z"
    now_ms = _utc_ms(fill_iso) + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0), call_strike=400.0, fill_at_iso=fill_iso,
    )
    low_branch, high_branch = branches
    # Inject a non-proof adjust carrying a forged attribution_narrowing_basis -> must NOT be trusted
    opening = next(e for e in repo.list_trade_events() if e["event_id"] == "hk-call-open")
    forged = TradeEvent(
        event_id="forged-adjust", event_type="adjust", event_time_ms=now_ms - 100,
        contract_key=ContractKey.from_values(**opening["contract_key"]), contracts=0, price=0,
        currency="HKD", multiplier=100, source="wheel_linkage", target_lot_id="lot-hk-call-open",
        raw_payload={
            "patch": {"strategy": "wheel", "leg_role": "wheel_call",
                      "source_wheel_branch_id": low_branch, "source_stock_lot_id": low_branch},
            "adjust_target_source_event_id": "hk-call-open",
            "attribution_origin": "rule",
            "attribution_request_id": "forged-req",
            "attribution_candidate_ids": [f"wheel:{low_branch}", f"wheel:{high_branch}"],
            "attribution_narrowing_basis": {"reason": "forged"},
        },
    )
    persist_trade_event_objects_atomically(repo, [forged])
    facts = read_trade_attribution_facts(repo, account="lx")
    call_fact = next(r for r in facts if r["execution_key"] == exec_key)
    assert "narrowing_basis" not in call_fact
    assert call_fact["acknowledged_candidate_ids"] == []


# ---------------------------------------------------------------------------
# Issue #1565 (Trade receipt candidate summaries & real _trade_attribution_diagnosis)
# ---------------------------------------------------------------------------

def test_1565_receipt_renders_top4_overflow_units_and_short_id_collision_handling():
    # 6 Call candidates -> show top 4 + overflow 2, disambiguate colliding suffix IDs
    summaries = [
        {"wheel_branch_id": f"stock:0700.HK:batch{i}:branch", "strategy": "wheel", "direction": "call",
         "currency": "HKD", "cost_per_share": 380.0 + i * 15.0, "available_shares": 100 * (i + 1),
         "meets_cost_floor": i < 3, "scan_recommendation_matched": i == 0}
        for i in range(6)
    ]
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied", "reason": "applied_open", "account": "lx", "action": "open", "deal_id": "deal-6",
            "attribution_result": {
                "status": "pending", "rules_enabled": True, "direction": "call",
                "reason_codes": ["multiple_strategy_candidates"],
                "candidate_ids": [f"wheel:{s['wheel_branch_id']}" for s in summaries],
                "candidate_summaries": summaries,
                "execution_key": "execution:v1:" + "f" * 64,
            },
        },
        payload={"symbol": "0700.HK", "option_type": "call", "expiration_ymd": "2027-01-28",
                 "strike": 400, "qty": 1, "price": 15.0, "side": "sell", "multiplier": 100, "currency": "HKD"},
    )
    assert_mobile_flat_markdown(msg)
    assert "## 待归属候选" in msg
    assert "策略｜成交已入账，归属待确认，OM Bot 查看（6 个候选）" in msg
    assert "命中今日推荐" in msg
    assert "符合成本底线" in msg
    assert "低于成本底线" in msg
    assert "成本 HK$380.00/股 · 空闲 100 股" in msg
    assert "余量｜另有 2 个候选，请在 OM Bot 查看全部并确认" in msg
    assert "查询入口｜OM Bot：查看成交归属" in msg
    assert "编号｜`deal-6`" in msg
    assert "execution:v1:" not in msg
    # Rendered 4 candidate lines must have distinct short branch labels despite identical ":branch" suffix
    cand_lines = [line for line in msg.splitlines() if line.startswith(("1｜", "2｜", "3｜", "4｜"))]
    assert len(cand_lines) == 4
    branch_tokens = [line.split("｜", 1)[1].split(" · ", 1)[0] for line in cand_lines]
    assert len(set(branch_tokens)) == 4

    # Put multi-candidate receipt must show "张", never "股"
    put_msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied", "reason": "applied_open", "account": "lx", "action": "open", "deal_id": "deal-put",
            "attribution_result": {
                "status": "pending", "rules_enabled": True, "direction": "put",
                "reason_codes": ["multiple_strategy_candidates"],
                "candidate_ids": ["wheel:put-a", "wheel:put-b"],
                "candidate_summaries": [
                    {"wheel_branch_id": "put-a", "strategy": "wheel", "direction": "put", "available_contracts": 2},
                    {"wheel_branch_id": "put-b", "strategy": "wheel", "direction": "put", "available_contracts": 1},
                ],
            },
        },
        payload={"symbol": "NVDA", "option_type": "put", "expiration_ymd": "2027-01-28",
                 "strike": 100, "qty": 1, "price": 5.0, "side": "sell", "multiplier": 100, "currency": "USD"},
    )
    assert_mobile_flat_markdown(put_msg)
    assert "空闲 2 张" in put_msg and "空闲 1 张" in put_msg
    assert "股" not in put_msg.split("## 待归属候选", 1)[1]


@pytest.mark.parametrize("rules_enabled,has_scan,expect_section", [
    (True, False, True),   # truly ambiguous multi-candidate -> shows ## 待归属候选
    (True, True, False),   # High-5: uniquely narrowed at ingress (capacity_observation=None) -> 归属待核对, no misleading prompt
    (False, True, True),   # rules_enabled=False -> won't auto-commit, so shows ## 待归属候选 with 命中今日推荐
])
def test_1565_high5_real_auto_intake_diagnosis_without_capacity_observation(
    tmp_path, monkeypatch, rules_enabled, has_scan, expect_section,
):
    fill_iso = "2026-09-30T04:00:00Z"
    repo, config, _branches, _ = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0),
        call_strike=400.0, fill_at_iso=fill_iso, enable_v2_rules=rules_enabled, add_call_fill=False,
    )
    if has_scan:
        _seal_call_snapshot_via_real_pipeline(
            base=tmp_path, run_id="20260930T020000Z-real", repo=repo, market="hk",
            sealed_at_iso="2026-09-30T02:00:00Z", strike=400.0, spot=390.0, stock_qty=200,
        )
    payload = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL",
                               "broker_account_id": "futu:REAL:1001", "account_label": "lx"},
        "instrument_ref": {"asset_type": "option", "market": "HK", "symbol": "0700.HK", "currency": "HKD",
                           "option_type": "call", "strike": "400", "expiration_ymd": "2027-01-28", "multiplier": "100"},
        "external_id_namespace": "futu.deal", "external_execution_id": "intake-call-1",
        "external_order_namespace": "futu.order", "external_order_id": "order-intake-1",
        "side": "sell", "position_effect": "open", "quantity": "1", "price": "15.0", "currency": "HKD",
        "occurred_at_utc": fill_iso, "status": "OK",
    }
    monkeypatch.setattr("src.application.trades.auto_intake.time.time", lambda: (_utc_ms(fill_iso) + 2000) / 1000)
    result = _process_payload(
        payload, repo=repo, state_path=tmp_path / "state.json", audit_path=tmp_path / "audit.jsonl",
        account_mapping={"1001": "lx"}, futu_account_ids=["1001"], apply_changes=True,
        host="127.0.0.1", port=11111, allow_external_lookup=False, config=config, runtime_root=tmp_path,
    )
    assert result["status"] == "applied", result
    msg = build_trade_intake_receipt_message(deal=None, result=result, payload=payload)
    assert_mobile_flat_markdown(msg)
    if expect_section:
        assert "## 待归属候选" in msg
        assert "归属待确认，OM Bot 查看（2 个候选）" in msg
        if has_scan:
            assert "命中今日推荐" in msg
            assert "低于成本底线" in msg
    else:
        assert "策略｜成交已入账，归属待核对" in msg
        assert "## 待归属候选" not in msg
        assert "（2 个候选）" not in msg
        # Confirm background reconcile immediately auto-links once live capacity is observed
        now_ms = _utc_ms(fill_iso) + 5000
        obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
        monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs)
        monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
        monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)
        rec = attribution.reconcile_trade_attribution_account(
            repo, config=config, account="lx", market="hk",
            runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
        )
        assert rec["linked"] == 1 and rec["conflicts"] == 0 and rec["errors"] == []


def test_1565_degradation_for_conflict_and_missing_attribution():
    conflict_msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied", "reason": "applied_open", "account": "lx", "action": "open", "deal_id": "d-conf",
            "attribution_result": {
                "status": "conflict", "rules_enabled": True, "reason_codes": ["unresolved_attribution_conflict"],
                "candidate_ids": ["wheel:a", "wheel:b"],
                "candidate_summaries": [
                    {"wheel_branch_id": "a", "strategy": "wheel", "direction": "call", "available_shares": 100},
                    {"wheel_branch_id": "b", "strategy": "wheel", "direction": "call", "available_shares": 100},
                ],
            },
        },
        payload={"symbol": "0700.HK"},
    )
    assert_mobile_flat_markdown(conflict_msg)
    assert "归属冲突，需核对" in conflict_msg
    assert "## 待归属候选" not in conflict_msg

    missing_msg = build_trade_intake_receipt_message(
        deal=None,
        result={"status": "applied", "reason": "applied_open", "account": "lx", "action": "open", "deal_id": "d-miss"},
        payload={"symbol": "0700.HK"},
    )
    assert_mobile_flat_markdown(missing_msg)
    assert "策略｜归属尚未核实；已记录成交不代表已关联 Wheel。" in missing_msg
    assert "## 待归属候选" not in missing_msg


def test_1566_high1_intent_backed_auto_narrowing_stays_linked_and_flags_unacknowledged_third_branch(
    tmp_path, monkeypatch,
):
    from domain.domain.wheel import build_wheel_event

    scan_iso = "2026-09-30T02:00:00Z"
    fill_iso = "2026-09-30T04:00:00Z"
    scan_ms = _utc_ms(scan_iso)
    fill_ms = _utc_ms(fill_iso)
    now_ms = fill_ms + 5000
    repo, config, branches, exec_key = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0, 450.0),
        call_strike=400.0, call_expiration="2027-01-28", fill_at_iso=fill_iso,
    )
    low_branch, high_branch = branches
    _seal_call_snapshot_via_real_pipeline(
        base=tmp_path, run_id="20260930T020000Z-real", repo=repo, market="hk",
        sealed_at_iso=scan_iso, strike=400.0, spot=390.0, expiration="2027-01-28", stock_qty=200,
    )
    intent_event = build_wheel_event(
        event_id="intent-created-low-1",
        account="lx",
        wheel_branch_id=low_branch,
        lot_id=low_branch,
        event_type="wheel_call_intent_created",
        occurred_at_ms=scan_ms + 60_000,
        recorded_at_ms=scan_ms + 60_001,
        intent_id="intent-low-1",
        payload={
            "contracts": 1,
            "multiplier": 100,
            "symbol": "0700.HK",
            "option_type": "call",
            "expiration_ymd": "2027-01-28",
            "strike": 400.0,
            "expires_at_ms": fill_ms + 3_600_000,
            "capacity_identity_hash": "c" * 64,
        },
    )
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.append_wheel_event_once(intent_event, conn=conn)

    obs = _call_observation(repo, market="hk", now_ms=now_ms, stock_qty=200)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs)
    monkeypatch.setattr(attribution.time, "time", lambda: now_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: now_ms / 1000)

    first = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market="hk",
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert first["linked"] == 1 and first["conflicts"] == 0 and first["errors"] == [], first
    fact = next(r for r in read_trade_attribution_facts(repo, account="lx") if r["execution_key"] == exec_key)
    assert fact["status"] == "linked"
    assert fact["origin"] == "intent"
    assert fact["wheel_branch_id"] == low_branch
    assert fact["narrowing_basis"]["wheel_branch_id"] == low_branch
    assert set(fact["acknowledged_candidate_ids"]) == {f"wheel:{low_branch}", f"wheel:{high_branch}"}

    # Immediate view re-evaluation and second reconcile must remain linked with zero conflicts
    rows = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    immediate = attribution.build_trade_attribution_view(
        rows, config=config, account="lx", market="hk", now_ms=now_ms, capacity_observation=obs,
    )
    imm_row = next(r for r in immediate["rows"] if r["execution_key"] == exec_key)
    assert imm_row["status"] == "linked" and imm_row["reason_codes"] == ["existing_attribution_preserved"]

    second = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market="hk",
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert second["linked"] == 0 and second["conflicts"] == 0 and second["errors"] == [], second

    # Deleting output_runs/ and replaying next day must still stay linked and not freeze branches
    shutil.rmtree(tmp_path / "output_runs")
    next_day_ms = now_ms + 86_400_000
    obs_next_day = _call_observation(repo, market="hk", now_ms=next_day_ms, stock_qty=200)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **kw: obs_next_day)
    monkeypatch.setattr(attribution.time, "time", lambda: next_day_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: next_day_ms / 1000)
    after_cleanup = attribution.reconcile_trade_attribution_account(
        repo, config=config, account="lx", market="hk",
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert after_cleanup["linked"] == 0 and after_cleanup["conflicts"] == 0 and after_cleanup["errors"] == []

    # Introducing an unacknowledged third active branch must still flag late_competing_evidence
    opened_ms = _utc_ms("2026-09-01T01:00:00Z")
    assign_ms = _utc_ms("2026-09-25T08:00:00Z")
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    monkeypatch.setattr("src.application.ledger.repository_assigned_stock.now_ms", lambda: opened_ms - 10_000)
    put_contract = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="0700.HK",
        option_type="put", strike=410.0, expiration_ymd="2026-09-25",
    )
    put_exec = {"external_id_namespace": "futu.deal", "external_execution_id": "hk-put-2", "broker_account_ref": ref}
    persist_trade_event_objects_atomically(repo, [TradeEvent(
        event_id="hk-put-2", event_type="open", event_time_ms=opened_ms + 2000,
        contract_key=put_contract, contracts=1, price=5, multiplier=100, currency="HKD",
        source="test", lot_id="lot-hk-put-2",
        raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": "hk-put-2",
                     "external_event_key": "futu:hk-put-2", "execution_input": put_exec,
                     "execution_id": execution_identity_from_input(put_exec), "multiplier_source": "payload"},
    )])
    persist_trade_event_objects_atomically(repo, [TradeEvent(
        event_id="hk-assign-2", event_type="assignment", event_time_ms=assign_ms + 2000,
        contract_key=put_contract, contracts=1, price=0, multiplier=100, currency="HKD",
        source="test", target_lot_id="lot-hk-put-2",
        raw_payload={"side": "buy", "target_lot_id": "lot-hk-put-2",
                     "stock_settlement": {"side": "buy", "shares": 100, "price": 410.0, "fees": 0,
                                          "currency": "HKD", "fee_provenance": {"basis": "actual", "source": "test"}}},
    )], wheel_start_enabled=True)
    obs_three = _call_observation(repo, market="hk", now_ms=next_day_ms, stock_qty=300)
    rows_three = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    view_three = attribution.build_trade_attribution_view(
        rows_three, config=config, account="lx", market="hk", now_ms=next_day_ms, capacity_observation=obs_three,
    )
    row_three = next(r for r in view_three["rows"] if r["execution_key"] == exec_key)
    assert row_three["status"] == "conflict" and "late_competing_evidence" in row_three["reason_codes"]


@pytest.mark.parametrize("rules_enabled,expect_section", [
    (True, False),   # Medium-2: single-branch real auto_intake (capacity_observation=None) suppresses ## 待归属候选
    (False, True),   # rules_enabled=False -> still shows ## 待归属候选
])
def test_1565_medium2_single_branch_real_auto_intake_suppresses_candidate_section(
    tmp_path, monkeypatch, rules_enabled, expect_section,
):
    fill_iso = "2026-09-30T04:00:00Z"
    repo, config, _branches, _ = _multi_branch_call_repo(
        tmp_path, monkeypatch, market="hk", branch_costs=(380.0,),
        call_strike=400.0, fill_at_iso=fill_iso, enable_v2_rules=rules_enabled, add_call_fill=False,
    )
    payload = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL",
                               "broker_account_id": "futu:REAL:1001", "account_label": "lx"},
        "instrument_ref": {"asset_type": "option", "market": "HK", "symbol": "0700.HK", "currency": "HKD",
                           "option_type": "call", "strike": "400", "expiration_ymd": "2027-01-28", "multiplier": "100"},
        "external_id_namespace": "futu.deal", "external_execution_id": "intake-single-call-1",
        "external_order_namespace": "futu.order", "external_order_id": "order-single-1",
        "side": "sell", "position_effect": "open", "quantity": "1", "price": "15.0", "currency": "HKD",
        "occurred_at_utc": fill_iso, "status": "OK",
    }
    monkeypatch.setattr("src.application.trades.auto_intake.time.time", lambda: (_utc_ms(fill_iso) + 2000) / 1000)
    result = _process_payload(
        payload, repo=repo, state_path=tmp_path / "state.json", audit_path=tmp_path / "audit.jsonl",
        account_mapping={"1001": "lx"}, futu_account_ids=["1001"], apply_changes=True,
        host="127.0.0.1", port=11111, allow_external_lookup=False, config=config, runtime_root=tmp_path,
    )
    assert result["status"] == "applied", result
    msg = build_trade_intake_receipt_message(deal=None, result=result, payload=payload)
    assert_mobile_flat_markdown(msg)
    if expect_section:
        assert "## 待归属候选" in msg
    else:
        assert "策略｜成交已入账，归属暂受阻，需核对" in msg
        assert "## 待归属候选" not in msg

    # Non-observation blocking error on a single candidate must STILL display ## 待归属候选
    blocked_msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied", "reason": "applied_open", "account": "lx", "action": "open", "deal_id": "d-blk",
            "attribution_result": {
                "status": "pending", "rules_enabled": True, "direction": "call",
                "reason_codes": ["capacity_authority_unavailable", "wheel_branch_capacity_exceeded"],
                "candidate_ids": ["wheel:branch-0"],
                "candidate_summaries": [
                    {"wheel_branch_id": "branch-0", "strategy": "wheel", "direction": "call",
                     "currency": "HKD", "cost_per_share": 380.0, "available_shares": 0, "meets_cost_floor": True},
                ],
            },
        },
        payload={"symbol": "0700.HK"},
    )
    assert_mobile_flat_markdown(blocked_msg)
    assert "## 待归属候选" in blocked_msg


def test_1565_medium3_short_branch_labels_4way_shared_prefix_and_suffix():
    from src.application.trades.receipt import _format_short_branch_labels

    items = [
        {"wheel_branch_id": f"stock:0700.HK:20260925-alpha-{i}:branch"}
        for i in range(1, 5)
    ]
    labels = _format_short_branch_labels(items)
    assert len(set(labels)) == 4, labels
    assert "a-4" in labels[3] or "alpha-4" in labels[3], labels
