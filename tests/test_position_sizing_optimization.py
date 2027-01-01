"""End-to-end and adversarial tests for OM Position Sizing Optimization (Scheme B: B1 + B2 + B3 + D4-1)."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

_MARKET_TZ = {
    "HK": ZoneInfo("Asia/Hong_Kong"),
    "US": ZoneInfo("America/New_York"),
    "CN": ZoneInfo("Asia/Shanghai"),
}


def _market_update_time(dt_utc: datetime, market: str) -> str:
    tz = _MARKET_TZ.get(str(market).upper(), timezone.utc)
    return dt_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")

import pandas as pd
import pytest

from domain.domain.daily_decision_brief import diff_daily_decision_briefs
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.portfolio_assignment_scenario import project_assignment_scenario
from domain.domain.short_vol_assessment import (
    CANDIDATE_POSITION_SIZING_BASIS,
    ShortVolPortfolioContext,
    portfolio_concentration_fields,
)


def project_candidate_position_sizing(
    *,
    account: str,
    symbol: str,
    option_type: str,
    strike: float,
    multiplier: int,
    currency: str,
    net_income_cny: float,
    broker: str,
    portfolio_evidence: dict[str, Any],
    option_positions: list[dict[str, Any]],
    options_known: bool,
) -> dict[str, Any]:
    risk_ctx = ShortVolPortfolioContext(
        nav_cny=None,
        stock_value_cny_by_symbol={},
        short_put_assignment_cny_by_symbol={},
        short_put_assignment_total_cny=None,
        account=account,
        portfolio_evidence=portfolio_evidence,
        assignment_positions=tuple(option_positions) if options_known else None,
    )
    return portfolio_concentration_fields(
        {
            "symbol": symbol,
            "strike": strike,
            "multiplier": multiplier,
            "currency": currency,
            "net_income_cny": net_income_cny,
            "broker": broker,
        },
        mode=option_type,  # type: ignore[arg-type]
        risk_ctx=risk_ctx,
    )
import src.application.portfolio_assignment_scenario as app
from src.application.daily_decision_brief_renderer import (
    _Block,
    _attach_optional_sizing_explanations,
    _fit_blocks,
    render_full_brief,
    render_query_brief,
    select_daily_brief_notification,
)
from src.application.opening_candidate_snapshot import seal_opening_candidate_snapshot
from src.application.opend_market_snapshot_fetching import OpenDUnderlierObservation
from src.application.opening_quote_evidence import OPENING_UNDERLIER_OBSERVATION_SCHEMA
from src.application.portfolio_assignment_scenario import (
    collect_assignment_portfolio_evidence,
    prepare_position_sizing_evidence,
    recover_position_sizing_quotes,
)
from src.application.prepared_portfolio_context import (
    PREPARED_PORTFOLIO_CONTEXT_SCHEMA,
    load_prepared_portfolio_context,
)
from src.application.source_receipts import sha256_bytes
from src.application.required_data_snapshot import (
    FrozenRequiredDataBatch,
    resolve_frozen_required_data_csv_bytes_batch,
    seal_required_data_snapshot,
)
from src.application.sell_put_strategy_risk import enrich_and_filter_sell_put_underwriting
from src.infrastructure.exchange_rates import (
    CurrencyConverter,
    ExchangeRates,
    calendar_evidence,
    quote_session_start,
)
from cash_evidence_helpers import cash_portfolio
from tests.test_daily_decision_brief_service import (
    _earnings_evidence,
    _fixture_dependencies,
)
from tests import test_required_data_snapshot as rds_tests
from tests.test_sell_put_strategy_risk import _candidate


def _fx_observation(
    *, hkd: float | None = 0.9, usd: float | None = 7.2, now: datetime | None = None
) -> dict[str, Any]:
    now_dt = now if now is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None or now_dt.utcoffset() is None:
        raise ValueError(f"FX observation timestamp must be timezone-aware: {now_dt!r}")
    now_dt = now_dt.astimezone(timezone.utc)
    cal = calendar_evidence()
    supported_years = set(cal.get("years") or ())
    cn_tz = _MARKET_TZ["CN"]
    local_dt = now_dt.astimezone(cn_tz)
    if local_dt.year not in supported_years:
        raise ValueError(f"no verified FX calendar evidence for {now_dt.isoformat()}")

    if quote_session_start(now_dt) is not None:
        quote_dt = now_dt
        quality = "fresh"
    else:
        quote_dt = None
        local_day = local_dt.date()
        has_full_closure = (
            quote_session_start(datetime(local_day.year, local_day.month, local_day.day, 12, 0, tzinfo=cn_tz)) is None
        )
        for offset in range(1, 32):
            day = local_day - timedelta(days=offset)
            if day.year not in supported_years:
                break
            candidate = quote_session_start(datetime(day.year, day.month, day.day, 12, 0, tzinfo=cn_tz))
            if candidate is not None and candidate <= local_dt:
                quote_dt = candidate.astimezone(timezone.utc)
                break
            has_full_closure = True
        if quote_dt is None:
            raise ValueError(f"no verified FX trading session found within 31 days before {now_dt.isoformat()}")
        quality = "holiday_carried" if has_full_closure else "fresh"

    quote_ts = quote_dt.isoformat()
    obs_ts = now_dt.isoformat()
    pairs: dict[str, Any] = {}
    rates: dict[str, float] = {}
    if hkd is not None:
        pairs["HKDCNY"] = {
            "rate": hkd,
            "source": "tencent_quote",
            "quote_at_utc": quote_ts,
            "observed_at_utc": obs_ts,
            "quality": quality,
            "display_eligible": True,
            "capacity_eligible": True,
        }
        rates["HKDCNY"] = hkd
    if usd is not None:
        pairs["USDCNY"] = {
            "rate": usd,
            "source": "tencent_quote",
            "quote_at_utc": quote_ts,
            "observed_at_utc": obs_ts,
            "quality": quality,
            "display_eligible": True,
            "capacity_eligible": True,
        }
        rates["USDCNY"] = usd
    return {
        "schema_version": 2,
        "source": "tencent_quote",
        "timestamp": quote_ts if pairs else "",
        "observed_at": obs_ts,
        "evaluated_at_utc": obs_ts,
        "calendar": cal,
        "pairs": pairs,
        "rates": rates,
    }


def _futu_context(
    *,
    account: str = "acct_a",
    cash_by_currency: dict[str, float] | None = None,
    stock_positions: list[dict[str, Any]] | None = None,
    observed_at: datetime | None = None,
    market: str = "hk",
) -> dict[str, Any]:
    obs = (observed_at or datetime.now(timezone.utc)).isoformat()
    cash = dict(cash_by_currency or {"CNY": 1_000_000.0})
    fx = _fx_observation(now=observed_at)
    ctx = cash_portfolio(
        {
            "cash_by_currency": cash,
            "cash_gross_by_currency": dict(cash),
            "source_observed_at": obs,
            "cash_source_observed_at": obs,
            "as_of_utc": obs,
            "exchange_rates": fx,
            "position_snapshot_input": {
                "rows": list(stock_positions or []),
                "observed_at_utc": obs,
            },
        },
        account=account,
        account_id="1001",
        evaluated_at=observed_at or datetime.now(timezone.utc),
        market=market,
    )
    return ctx


def _pm_evidence(
    *,
    accounts: list[str],
    status: str = "complete",
    holdings: list[dict[str, Any]] | None = None,
    quotes: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
    freshness: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    ts = (now or datetime.now(timezone.utc)).isoformat()
    fresh = {
        "status": "fresh",
        "trust_status": "trusted",
        "observed_at_utc": ts,
        "dataset_ids": ["pm.holdings_quantity", "pm.prices", "pm.fx"],
        "reason_codes": [],
        **(freshness or {}),
    }
    return {
        "schema_version": "portfolio.valuation_evidence.v1",
        "success": True,
        "status": status,
        "freshness": fresh,
        "retrieved_at_utc": ts,
        "scope": {
            "accounts": list(accounts),
            "reporting_currency": "CNY",
            "holdings_scope": "non_futu",
            "broker_inventory": {
                a: {"source": "sqlite", "source_rows": len(holdings or []), "read_at_utc": ts, "brokers": []}
                for a in accounts
            },
            "holding_counts": {
                a: {
                    "source_rows": len(holdings or []),
                    "included": len(holdings or []),
                    "zero_quantity": 0,
                    "excluded_futu": 0,
                    "excluded_unknown_broker": 0,
                    "unsupported": 0,
                }
                for a in accounts
            },
        },
        "snapshot": {"snapshot_id": "pm-snap-1", "observed_at": ts},
        "holdings": list(holdings or []),
        "quotes": list(quotes or []),
        "account_status": [{"account": a, "status": status} for a in accounts],
        "warnings": list(warnings or []),
    }


def _quote_batch(
    *,
    run_id: str,
    symbols: Mapping[str, Mapping[str, Any]],
    now: datetime | None = None,
    host: str = "127.0.0.1",
    port: int = 11111,
    source: str = "opend",
    require_fresh: bool = True,
) -> FrozenRequiredDataBatch:
    now_dt = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    entries: dict[str, tuple[dict[str, Any], bytes]] = {}
    for sym, spec in symbols.items():
        age = int(spec.get("age_seconds", 5))
        obs_dt = (now_dt - timedelta(seconds=age)).replace(microsecond=0)
        raw_obs = {
            "schema_version": OPENING_UNDERLIER_OBSERVATION_SCHEMA,
            "code": spec["code"],
            "market": spec["market"],
            "status": spec.get("status", "ready"),
            "last_price": spec["last_price"],
            "update_time": _market_update_time(obs_dt, spec["market"]),
            "observed_at_utc": obs_dt.isoformat(),
            "age_seconds": float(age),
            "market_state": spec.get("market_state", "MORNING"),
            "sec_status": spec.get("sec_status", "NORMAL"),
            "suspension": spec.get("suspension", False),
        }
        entry = {
            "snapshot_id": f"snap-{sym}",
            "receipt_relpath": f"source_receipts/quotes/{sym}/receipt.json",
            "receipt_hash": "r" * 64,
            "payload_sha256": "p" * 64,
            "source_observed_at": now_dt.isoformat(),
            "expires_at": (now_dt + timedelta(seconds=300)).isoformat(),
            "expected_fetch_contract": {
                "fetch_binding": {"source": source, "host": host, "port": port},
                "fetch_plan": {"underlier_observation": raw_obs},
            },
        }
        entries[sym.upper()] = (entry, b"")
    manifest = {"run_id": run_id, "symbols": {k: {"status": "ready"} for k in entries}}
    return FrozenRequiredDataBatch(
        manifest=manifest,
        manifest_bytes=b"{}",
        entries=entries,
        unavailable={},
        require_fresh=require_fresh,
    )


SIZING_KEYS = (
    "symbol_concentration_current",
    "symbol_concentration_after_existing_assignments",
    "symbol_concentration_after",
)


def _runtime_config(
    *,
    symbols: list[str] | dict[str, Any],
    account: str = "acct_a",
    pm_enabled: bool = False,
    host: str = "127.0.0.1",
    port: int = 11111,
) -> dict[str, Any]:
    symbol_names = list(symbols) if isinstance(symbols, (list, dict)) else []
    watchlist = [
        {"symbol": sym, "fetch": {"source": "opend", "host": host, "port": port}}
        for sym in symbol_names
    ]
    return {
        "accounts": [account],
        "symbols": watchlist,
        "fetch": {"source": "opend", "host": host, "port": port},
        "portfolio": {
            "account": account,
            "holdings": {"enabled": pm_enabled},
        },
        "futu": {
            "accounts": {
                account: {"host": host, "port": port, "trd_env": "REAL", "acc_id": 1001}
            }
        },
    }


def _stock_position(
    symbol: str, quantity: float, *, currency: str = "HKD", side: str = "long", market: str | None = None
) -> dict[str, Any]:
    resolved_market = market or ("HK" if currency == "HKD" else "US")
    return {
        "instrument_ref": {
            "asset_type": "stock",
            "symbol": symbol,
            "market": resolved_market,
            "currency": currency,
        },
        "quantity": quantity,
        "position_side": side,
        "source_row": {"stock_name": symbol},
    }


def _make_obs(
    code: str,
    *,
    market: str = "HK",
    price: float | None = 100.0,
    age_seconds: int = 10,
    now_utc: datetime | None = None,
    sec_status: str = "NORMAL",
    suspension: bool = False,
    market_state: str = "MORNING",
    status: str = "ready",
    fetch_diagnostics: list[dict[str, Any]] | None = None,
) -> OpenDUnderlierObservation:
    now = (now_utc or datetime.now(timezone.utc)).replace(microsecond=0)
    obs_dt = (now - timedelta(seconds=age_seconds)).replace(microsecond=0)
    from src.application.opening_quote_evidence import normalize_underlier_observation

    if price is None:
        return OpenDUnderlierObservation(
            schema_version=OPENING_UNDERLIER_OBSERVATION_SCHEMA,
            code=code,
            market=market,
            status="data_unavailable",
            reason_code="quote_price_invalid",
            last_price=None,
            update_time=None,
            observed_at_utc=None,
            age_seconds=None,
            market_state=market_state,
            sec_status=sec_status,
            suspension=suspension,
            snapshot_requested_at_utc=now.isoformat(),
            snapshot_received_at_utc=now.isoformat(),
            fetch_diagnostics=list(fetch_diagnostics or []),
        )
    base = normalize_underlier_observation(
        code=code,
        market=market,
        snapshot_row={
            "code": code,
            "last_price": price,
            "update_time": _market_update_time(obs_dt, market),
            "sec_status": sec_status,
            "suspension": suspension,
        },
        market_state_row={"code": code, "market_state": market_state},
        now_utc=now,
    )
    return OpenDUnderlierObservation(
        **base.to_dict(),
        snapshot_requested_at_utc=now.isoformat(),
        snapshot_received_at_utc=now.isoformat(),
        fetch_diagnostics=list(fetch_diagnostics or []),
    )


class _DummyGateway:
    def __init__(self, calendars_by_market: Mapping[str, dict[str, Any]] | None = None) -> None:
        self._calendars = dict(calendars_by_market or {})

    def get_trading_days_with_receipt(self, *, market: str, **_kwargs) -> dict[str, Any]:
        if market in self._calendars:
            return self._calendars[market]
        return {"retcode": 0, "coverage_complete": False, "pagination_complete": False, "page_count": 0, "rows": []}

    def close(self) -> None:
        return None


def _patch_real_adapter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    obs_by_provider_code: Mapping[str, OpenDUnderlierObservation | None],
    calendars_by_market: Mapping[str, dict[str, Any]] | None = None,
) -> None:
    """Patch only gateway I/O so real _read_futu_quotes + get_stock_valuation_quote + revalidation run."""
    monkeypatch.setattr("src.infrastructure.futu_gateway.build_ready_futu_quote_gateway", lambda **kwargs: _DummyGateway(calendars_by_market))

    def _fake_obs(_gw, codes, *, market, **kwargs):
        out = {}
        for code in codes:
            if code in obs_by_provider_code and obs_by_provider_code[code] is not None:
                out[code] = obs_by_provider_code[code]
        return out

    monkeypatch.setattr("src.application.opend_market_snapshot_fetching.get_underlier_observations_opend", _fake_obs)


def _hk_lunch_calendar(day: str = "2026-07-17") -> dict[str, Any]:
    return {
        "retcode": 0,
        "coverage_complete": True,
        "pagination_complete": True,
        "page_count": 1,
        "rows": [{"time": day, "trade_date_type": "WHOLE"}],
    }


def _short_option(
    *,
    account: str = "acct_a",
    broker: str = "富途",
    symbol: str = "0700.HK",
    option_type: str = "put",
    strike: float = 100.0,
    multiplier: int = 100,
    currency: str = "HKD",
    contracts_open: int = 1,
    record_id: str = "opt-1",
    state_warning: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "record_id": record_id,
        "account": account,
        "broker": broker,
        "symbol": symbol,
        "option_type": option_type,
        "side": "short",
        "status": "open",
        "strike": strike,
        "multiplier": multiplier,
        "expiration_ymd": "2026-08-21",
        "currency": currency,
        "contracts_open": contracts_open,
    }
    if state_warning is not None:
        row["state_warning"] = state_warning
    return row


def _sample_brief(
    *,
    account: str = "acct_a",
    market: str = "HK",
    sell_put: list[dict[str, Any]] | None = None,
    covered_call: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sell_put = list(sell_put or [])
    covered_call = list(covered_call or [])
    candidate_index = []
    for fam, rows in (("sell_put", sell_put), ("covered_call", covered_call)):
        for row in rows:
            candidate_index.append(
                {
                    "identity": f"{fam}:{row['symbol']}:{row['contract_symbol']}",
                    "symbol": row["symbol"],
                    "strategy_family": fam,
                    "representative": row,
                }
            )
    return {
        "schema_version": "daily_decision_brief.v1",
        "run_id": "run-demo-1",
        "account": account,
        "market": market,
        "market_trading_date": "2026-07-17",
        "generated_at_utc": "2026-07-17T06:00:00Z",
        "data_as_of_utc": "2026-07-17T05:59:00Z",
        "actionability": "actionable",
        "candidates": {
            "sell_put": sell_put,
            "covered_call": covered_call,
            "combo_yield": [],
        },
        "candidate_index": candidate_index,
        "positions": [],
        "wheel_batches": [],
        "account_summary": {
            "cash_free_cny": 1_000_000.0,
            "cash_free_by_currency": {"CNY": 1_000_000.0},
            "status": "complete",
        },
        "reminders": [],
    }


def _brief_candidate(
    *,
    symbol: str = "0700.HK",
    contract_symbol: str = "HK.TCH260821P350000",
    option_type: str = "put",
    strike: float = 350.0,
    dte: int = 35,
    delta: float = -0.22,
    annualized: float = 0.145,
    net_income_cny: float = 2800.0,
    contracts_available: int | None = 3,
    sizing_current: float | None = None,
    sizing_existing: float | None = None,
    sizing_after: float | None = None,
    nav_cur: float | None = None,
    nav_ex: float | None = None,
    nav_after: float | None = None,
    reason: str | None = None,
    basis: str | None = CANDIDATE_POSITION_SIZING_BASIS,
    legacy_existing_puts: float | None = None,
) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "dte": dte,
        "delta": delta,
        "annualized_yield": annualized,
        "net_income_cny": net_income_cny,
        "bid": 6.5,
        "ask": 6.8,
        "symbol_concentration_current": sizing_current,
        "symbol_concentration_after": sizing_after,
        "portfolio_nav_cny": nav_cur,
        "portfolio_nav_after_existing_assignments_cny": nav_ex,
        "portfolio_nav_after_candidate_assignment_cny": nav_after,
        "concentration_unavailable_reason": reason,
    }
    if basis is not None:
        metrics["position_sizing_basis"] = basis
        metrics["symbol_concentration_after_existing_assignments"] = sizing_existing
    else:
        metrics["symbol_concentration_after_existing_puts"] = legacy_existing_puts
    return {
        "symbol": symbol,
        "contract_symbol": contract_symbol,
        "option_type": option_type,
        "strike": strike,
        "expiration": "2026-08-21",
        "currency": "HKD",
        "priority": "P1",
        "selection_tier": "B",
        "selection_rank": 1,
        "metrics": metrics,
        "capacity": (
            {"contracts_available": contracts_available, "status": "available"}
            if contracts_available is not None
            else {"contracts_available": None, "status": "unavailable"}
        ),
        "events": {"status": "clear", "summary": []},
    }


# =============================================================================
# 1. B1 Real Adapter Penetration & Non-Recoverable Gates (AC-02, AC-05, CE-4a/b/d)
# =============================================================================


@pytest.mark.parametrize(
    "reject_case",
    ["stale_normal", "observation_missing", "transport_price_none"],
)
def test_b1_real_adapter_whitelisted_rejections_recover(monkeypatch: pytest.MonkeyPatch, reject_case: str) -> None:
    now = datetime.now(timezone.utc)
    if reject_case == "stale_normal":
        obs_map = {
            "HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now),
        }
    elif reject_case == "observation_missing":
        obs_map = {"HK.00700": None}
    else:
        obs_map = {
            "HK.00700": _make_obs(
                "HK.00700",
                market="HK",
                price=None,
                age_seconds=5,
                now_utc=now,
                fetch_diagnostics=[
                    {"endpoint": "get_snapshot", "symbol": "HK.00700", "stop_reason": "time_budget", "attempts": 2},
                    {"endpoint": "get_market_state", "symbol": "HK.00700", "stop_reason": "success", "attempts": 1},
                ],
            ),
        }

    _patch_real_adapter(monkeypatch, obs_by_provider_code=obs_map)
    cfg = _runtime_config(symbols=["0700.HK"])
    base_ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 1000, currency="HKD")],
        observed_at=now,
    )
    prepared = prepare_position_sizing_evidence(
        context=base_ctx,
        runtime_config=cfg,
        account="acct_a",
        fx_observation=_fx_observation(hkd=0.9),
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    assert len(ev["rejected_quotes"]) == 1
    assert ev["rejected_quotes"][0]["scope"] == "held_baseline"

    before_copy = deepcopy(prepared)
    batch = _quote_batch(
        run_id="run-b1",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5}},
        now=now,
    )
    recovered = recover_position_sizing_quotes(
        context=prepared,
        runtime_config=cfg,
        account="acct_a",
        run_id="run-b1",
        quotes=batch,
    )
    assert prepared == before_copy  # immutable input
    rec_ev = recovered["position_sizing_evidence"]
    assert rec_ev["status"] == "complete"
    assert rec_ev["warnings"] == []
    assert rec_ev["rejected_quotes"] == []
    proof = rec_ev["quote_recovery"]
    assert proof["recovered_scopes"] == {"held_baseline": ["0700.HK"], "supplemental_unheld": []}
    assert proof["quotes"][0]["price_native"] == "400.0"

    sizing = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=350.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=2000.0,
        broker="富途",
        portfolio_evidence=rec_ev,
        option_positions=[],
        options_known=True,
    )
    # 1000 shares * 400 HKD * 0.9 = 360,000 CNY; cash = 1,000,000; NAV = 1,360,000
    assert sizing["portfolio_nav_cny"] == pytest.approx(1_360_000.0)
    assert sizing["symbol_concentration_current"] == pytest.approx(360_000.0 / 1_360_000.0, abs=1e-6)
    assert sizing["symbol_concentration_after_existing_assignments"] == sizing["symbol_concentration_current"]
    assert sizing["symbol_concentration_after"] is not None


@pytest.mark.parametrize(
    "failure_mode",
    [
        "rejected_suspended",
        "rejected_halt",
        "rejected_real_zero_price",
        "batch_suspended",
        "batch_halt",
        "batch_stale_301s",
        "batch_non_monotonic",
        "wrong_port",
        "wrong_run_id",
        "wrong_account_context",
        "pm_partial_mixed",
        "dual_held_missing_one",
    ],
)
def test_b1_non_recoverable_rejections_fail_closed(monkeypatch: pytest.MonkeyPatch, failure_mode: str) -> None:
    now = datetime.now(timezone.utc)
    obs_map: dict[str, OpenDUnderlierObservation | None] = {
        "HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now),
    }
    stocks = [_stock_position("0700.HK", 1000, currency="HKD")]
    symbols = ["0700.HK"]
    pm_enabled = False
    if failure_mode == "rejected_suspended":
        obs_map["HK.00700"] = _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now, suspension=True)
    elif failure_mode == "rejected_halt":
        obs_map["HK.00700"] = _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now, sec_status="HALT")
    elif failure_mode == "rejected_real_zero_price":
        obs_map["HK.00700"] = _make_obs(
            "HK.00700",
            market="HK",
            price=0.0,
            age_seconds=5,
            now_utc=now,
            fetch_diagnostics=[{"stop_reason": "time_budget"}],
        )
    elif failure_mode == "dual_held_missing_one":
        stocks.append(_stock_position("0941.HK", 500, currency="HKD"))
        symbols.append("0941.HK")
        obs_map["HK.00941"] = _make_obs("HK.00941", market="HK", price=70.0, age_seconds=450, now_utc=now)
    elif failure_mode == "pm_partial_mixed":
        pm_enabled = True
        monkeypatch.setattr(
            app,
            "read_portfolio_valuation_evidence",
            lambda **kwargs: _pm_evidence(
                accounts=["acct_a"],
                status="partial",
                warnings=["DEMO_US: 价格获取异常: TypeError"],
                freshness={"status": "fresh", "trust_status": "partial"},
            ),
        )

    _patch_real_adapter(monkeypatch, obs_by_provider_code=obs_map)
    cfg = _runtime_config(symbols=symbols, pm_enabled=pm_enabled)
    base_ctx = _futu_context(account="acct_a", cash_by_currency={"CNY": 1_000_000.0}, stock_positions=stocks)
    prepared = prepare_position_sizing_evidence(
        context=base_ctx,
        runtime_config=cfg,
        account="acct_a",
        fx_observation=_fx_observation(hkd=0.9),
    )

    batch_kwargs: dict[str, Any] = {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5}
    batch_run_id = "run-neg"
    batch_port = 11111
    target_account = "acct_a"
    if failure_mode == "batch_suspended":
        batch_kwargs["suspension"] = True
    elif failure_mode == "batch_halt":
        batch_kwargs["sec_status"] = "HALT"
    elif failure_mode == "batch_stale_301s":
        batch_kwargs["age_seconds"] = 301
    elif failure_mode == "batch_non_monotonic":
        batch_kwargs["age_seconds"] = 450  # <= rejected age 450
    elif failure_mode == "wrong_port":
        batch_port = 22222
    elif failure_mode == "wrong_run_id":
        batch_run_id = "run-other"
    elif failure_mode == "wrong_account_context":
        target_account = "acct_b"

    batch = _quote_batch(
        run_id=batch_run_id,
        symbols={"0700.HK": batch_kwargs},
        port=batch_port,
        now=now,
    )
    out = recover_position_sizing_quotes(
        context=prepared,
        runtime_config=cfg,
        account=target_account,
        run_id="run-neg",
        quotes=batch,
    )
    assert out is prepared
    assert "quote_recovery" not in out["position_sizing_evidence"]
    assert out["position_sizing_evidence"]["status"] == "partial"


def test_multi_account_shared_batch_and_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """CE-4b & AC-09: two accounts share one FrozenRequiredDataBatch cleanly while cross-account context is rejected."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now)},
    )
    cfg_a = _runtime_config(symbols=["0700.HK"], account="acct_a")
    cfg_b = _runtime_config(symbols=["0700.HK"], account="acct_b")
    prep_a = prepare_position_sizing_evidence(
        context=_futu_context(account="acct_a", cash_by_currency={"CNY": 1_000_000.0}, stock_positions=[_stock_position("0700.HK", 1000)]),
        runtime_config=cfg_a,
        account="acct_a",
        fx_observation=_fx_observation(hkd=0.9),
    )
    prep_b = prepare_position_sizing_evidence(
        context=_futu_context(account="acct_b", cash_by_currency={"CNY": 500_000.0}, stock_positions=[_stock_position("0700.HK", 500)]),
        runtime_config=cfg_b,
        account="acct_b",
        fx_observation=_fx_observation(hkd=0.9),
    )
    shared_batch = _quote_batch(
        run_id="run-shared",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5}},
        now=now,
    )
    rec_a = recover_position_sizing_quotes(context=prep_a, runtime_config=cfg_a, account="acct_a", run_id="run-shared", quotes=shared_batch)
    rec_b = recover_position_sizing_quotes(context=prep_b, runtime_config=cfg_b, account="acct_b", run_id="run-shared", quotes=shared_batch)
    wrong = recover_position_sizing_quotes(context=prep_a, runtime_config=cfg_b, account="acct_b", run_id="run-shared", quotes=shared_batch)
    assert rec_a["position_sizing_evidence"]["status"] == "complete"
    assert rec_b["position_sizing_evidence"]["status"] == "complete"
    assert wrong is prep_a


# =============================================================================
# 2. Dual-Source Override & PM-Only Held Boundaries (CE-3a, CE-3b, AC-08)
# =============================================================================


def test_ce3a_dual_held_no_pm_borrowing_and_unique_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Direct + PM both hold 0700.HK: direct rejected -> no PM=80 borrow; recovers uniquely to 100."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=80.0, age_seconds=450, now_utc=now)},
    )
    pm_payload = _pm_evidence(
        accounts=["acct_a"],
        holdings=[
            {
                "account": "acct_a",
                "broker": "ib",
                "code": "0700.HK",
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "8000",
            }
        ],
        quotes=[
            {
                "code": "0700.HK",
                "currency": "HKD",
                "price_native": "80",
                "price_cny": "80",
                "exchange_rate_to_cny": "1",
                "source": "pm_non_futu_cache",
                "observed_at": now.isoformat(),
            }
        ],
    )
    monkeypatch.setattr(app, "read_portfolio_valuation_evidence", lambda **kwargs: pm_payload)
    cfg = _runtime_config(symbols=["0700.HK"], pm_enabled=True)
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 100_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx,
        runtime_config=cfg,
        account="acct_a",
        fx_observation=_fx_observation(hkd=1.0),
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    assert ev["rejected_quotes"][0]["scope"] == "held_baseline"

    # Before recovery: direct holding must NOT borrow PM=80
    pre_sizing = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=90.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=500.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert pre_sizing["portfolio_nav_cny"] is None
    assert [pre_sizing[k] for k in SIZING_KEYS] == [None, None, None]

    # Recover direct quote to 100.0 -> uniquely overrides PM=80 in quotes AND holdings
    batch = _quote_batch(
        run_id="run-3a",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 100.0, "age_seconds": 5}},
        now=now,
    )
    recovered = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-3a", quotes=batch
    )
    rec_ev = recovered["position_sizing_evidence"]
    matching_quotes = [q for q in rec_ev["quotes"] if q["code"] == "0700.HK"]
    assert len(matching_quotes) == 1
    assert matching_quotes[0]["price_native"] == "100.0"

    post_sizing = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=90.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=500.0,
        broker="富途",
        portfolio_evidence=rec_ev,
        option_positions=[],
        options_known=True,
    )
    # 100 (Futu) + 100 (PM) = 200 shares * 100 = 20,000; cash = 100,000; NAV = 120,000 (NOT 80!)
    assert post_sizing["portfolio_nav_cny"] == pytest.approx(120_000.0)
    assert post_sizing["symbol_concentration_current"] == pytest.approx(20_000.0 / 120_000.0, abs=1e-6)
    # Per design §6.1, non-direct PM row retains its original PM receipt value while domain explicit_rates revalues at 100.
    pm_rows = [h for h in rec_ev["holdings"] if h.get("broker") == "ib" and h.get("code") == "0700.HK"]
    assert Decimal(pm_rows[0]["market_value_cny"]) == Decimal("8000")


def test_ce3b_pm_only_held_direct_rejected_not_recovered_and_no_pm_borrow_for_direct_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM holds 0941.HK @ 80 (+ Longbridge mirror deduplicated); direct holds 0700.HK @ 100; 0941.HK direct rejected."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=10, now_utc=now),
            "HK.00941": _make_obs("HK.00941", market="HK", price=80.0, age_seconds=450, now_utc=now),
        },
    )
    pm_payload = _pm_evidence(
        accounts=["acct_a"],
        holdings=[
            {
                "account": "acct_a",
                "broker": "ib",
                "code": "0941.HK",
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "8000",
            },
            # Mirror of direct broker should be excluded cleanly
            {
                "account": "acct_a",
                "broker": "富途",
                "code": "0700.HK",
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "10000",
            },
        ],
        quotes=[
            {
                "code": "0941.HK",
                "currency": "HKD",
                "price_native": "80",
                "price_cny": "80",
                "exchange_rate_to_cny": "1",
                "source": "pm_non_futu_cache",
                "observed_at": now.isoformat(),
            }
        ],
    )
    monkeypatch.setattr(app, "read_portfolio_valuation_evidence", lambda **kwargs: pm_payload)
    cfg = _runtime_config(symbols=["0700.HK", "0941.HK"], pm_enabled=True)
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 100_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "complete"
    assert ev["warnings"] == []
    assert [r["scope"] for r in ev["rejected_quotes"]] == ["pm_only_held_direct_unquoted"]
    assert ev["pm_supplement"]["excluded_direct_broker_rows"] == 1

    # Even if batch contains fresh 0941.HK @ 100, pm_only_held_direct_unquoted is NOT recovered
    batch = _quote_batch(
        run_id="run-3b",
        symbols={"0941.HK": {"code": "HK.00941", "market": "HK", "last_price": 100.0, "age_seconds": 5}},
        now=now,
    )
    after_rec = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-3b", quotes=batch
    )
    assert after_rec is prepared

    # Normal symbol 0700.HK uses PM 80 baseline: NAV = 100,000 + 10,000 + 8,000 = 118,000
    s_0700 = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=90.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=500.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert s_0700["portfolio_nav_cny"] == pytest.approx(118_000.0)
    assert all(s_0700[k] is not None for k in SIZING_KEYS)

    # 0941.HK with 0 direct options: (PM baseline, PM baseline, None)
    s_0941_no_opt = project_candidate_position_sizing(
        account="acct_a",
        symbol="0941.HK",
        option_type="put",
        strike=75.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=400.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert s_0941_no_opt["symbol_concentration_current"] == pytest.approx(8_000.0 / 118_000.0, abs=1e-6)
    assert s_0941_no_opt["symbol_concentration_after_existing_assignments"] == s_0941_no_opt["symbol_concentration_current"]
    assert s_0941_no_opt["symbol_concentration_after"] is None

    # 0941.HK with 1 direct open short put: (PM baseline, None, None) — never borrows PM=80 for direct assignment!
    s_0941_with_opt = project_candidate_position_sizing(
        account="acct_a",
        symbol="0941.HK",
        option_type="put",
        strike=75.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=400.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[_short_option(symbol="0941.HK", strike=75.0)],
        options_known=True,
    )
    assert s_0941_with_opt["symbol_concentration_current"] == pytest.approx(8_000.0 / 118_000.0, abs=1e-6)
    assert s_0941_with_opt["symbol_concentration_after_existing_assignments"] is None
    assert s_0941_with_opt["symbol_concentration_after"] is None


# =============================================================================
# 3. B2 Unheld Isolation, Holding Unknown & Mixed H+U+V+W+H_lunch (CE-4c, CE-5)
# =============================================================================


def test_ce5a_unheld_isolation_direct_scan_and_fx_only_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verified-unheld quote failure & FX-only gap stay isolated without poisoning account baseline."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=10, now_utc=now),
            "HK.09992": None,  # unheld missing observation
            "US.NVDA": _make_obs("US.NVDA", market="US", price=120.0, age_seconds=10, now_utc=now),
        },
    )
    cfg = _runtime_config(symbols=["0700.HK", "9992.HK", "NVDA"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 100_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    # Missing USDCNY while HKDCNY is present: NVDA is verified_unheld so FX gap is isolated
    fx_only_hkd = _fx_observation(hkd=1.0, usd=None, now=now)
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=fx_only_hkd
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "complete"
    assert ev["warnings"] == []
    assert any(r["code"] == "9992.HK" and r["scope"] == "supplemental_unheld" for r in ev["rejected_quotes"])
    assert any(i["code"] == "NVDA" and i["reason"] == "fx_evidence_missing" for i in ev["supplemental_quote_issues"])

    s_0700 = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=90.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=500.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert all(s_0700[k] is not None for k in SIZING_KEYS)

    s_9992 = project_candidate_position_sizing(
        account="acct_a",
        symbol="9992.HK",
        option_type="put",
        strike=50.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=300.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert s_9992["symbol_concentration_current"] == 0.0
    assert s_9992["symbol_concentration_after_existing_assignments"] == 0.0
    assert s_9992["symbol_concentration_after"] is None


def test_ce5b_holding_unknown_when_pm_partial_disallows_unheld_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """When PM is partial, NO watchlist symbol can be classified as verified_unheld."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=10, now_utc=now),
            "HK.09992": None,
        },
    )
    monkeypatch.setattr(
        app,
        "read_portfolio_valuation_evidence",
        lambda **kwargs: _pm_evidence(
            accounts=["acct_a"],
            status="partial",
            warnings=["DEMO_US: 价格获取异常: TypeError"],
            freshness={"status": "fresh", "trust_status": "partial"},
        ),
    )
    cfg = _runtime_config(symbols=["0700.HK", "9992.HK"], pm_enabled=True)
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 100_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    assert all(r["scope"] == "held_baseline" for r in ev["rejected_quotes"])


@pytest.mark.parametrize("w_branch", ["evict_no_opt", "evict_with_opt", "replace_from_batch", "hk_lunch_keep"])
def test_ce4c1_mixed_H_U_V_W_Hlunch_under_trusted_option_ctx(
    monkeypatch: pytest.MonkeyPatch, w_branch: str
) -> None:
    """CE-4c-1: H recovers, H_lunch passes trading-age reval, U recovers, V stays suspended, W aged 295s->305s."""
    # Fixed HK afternoon 13:02 HKT = 05:02 UTC on 2026-07-17; 11:59 HKT = 03:59 UTC (wall age=3780s, trading age=180s <= 300s)
    t_prep = datetime(2026, 7, 17, 5, 2, 0, tzinfo=timezone.utc)
    t_rec = t_prep + timedelta(seconds=10)  # 05:02:10 UTC: W prepared at 295s -> now 305s; H_lunch trading age = 190s <= 300s
    hk_cal = _hk_lunch_calendar("2026-07-17")

    class _Clock(datetime):
        current = t_prep

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    from src.application import portfolio_context_service

    monkeypatch.setattr(app, "datetime", _Clock)
    monkeypatch.setattr(portfolio_context_service, "datetime", _Clock)
    monkeypatch.setattr("src.infrastructure.exchange_rates._utc_now", lambda: _Clock.current)

    lunch_obs_dt = datetime(2026, 7, 17, 3, 59, 0, tzinfo=timezone.utc)
    lunch_wall_age = int((t_prep - lunch_obs_dt).total_seconds())
    w_age_at_prep = lunch_wall_age if w_branch == "hk_lunch_keep" else 295

    obs_map = {
        "HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=t_prep),  # H (held, stale)
        "HK.00941": _make_obs(
            "HK.00941",
            market="HK",
            price=75.0,
            age_seconds=lunch_wall_age,
            now_utc=t_prep,
            market_state="AFTERNOON",
        ),  # H_lunch (held, HK lunch valid)
        "HK.09988": _make_obs("HK.09988", market="HK", price=80.0, age_seconds=450, now_utc=t_prep),  # U (unheld, stale)
        "HK.03690": _make_obs(
            "HK.03690", market="HK", price=120.0, age_seconds=450, now_utc=t_prep, suspension=True
        ),  # V (unheld, suspended)
        "HK.01810": _make_obs(
            "HK.01810",
            market="HK",
            price=20.0,
            age_seconds=w_age_at_prep,
            now_utc=t_prep,
            market_state="AFTERNOON",
        ),  # W (unheld, 295s -> 305s or HK lunch)
    }
    _patch_real_adapter(monkeypatch, obs_by_provider_code=obs_map, calendars_by_market={"HK": hk_cal})

    cfg = _runtime_config(symbols=["0700.HK", "0941.HK", "9988.HK", "3690.HK", "1810.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[
            _stock_position("0700.HK", 100, currency="HKD"),
            _stock_position("0941.HK", 200, currency="HKD"),
        ],
        observed_at=t_prep,
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=t_prep)
    )
    # Advance clock by 10s for recovery
    _Clock.current = t_rec
    batch_symbols: dict[str, dict[str, Any]] = {
        "0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5},
        "9988.HK": {"code": "HK.09988", "market": "HK", "last_price": 90.0, "age_seconds": 5},
        "3690.HK": {"code": "HK.03690", "market": "HK", "last_price": 130.0, "age_seconds": 5},
    }
    if w_branch == "replace_from_batch":
        batch_symbols["1810.HK"] = {"code": "HK.01810", "market": "HK", "last_price": 22.0, "age_seconds": 5}
    batch = _quote_batch(run_id="run-4c1", symbols=batch_symbols, now=t_rec)

    before_prep = deepcopy(prepared)
    recovered = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-4c1", quotes=batch
    )
    assert prepared == before_prep
    rec_ev = recovered["position_sizing_evidence"]
    assert rec_ev["status"] == "complete"
    assert rec_ev["quote_recovery"]["recovered_scopes"]["held_baseline"] == ["0700.HK"]
    # V (suspended) stays rejected
    assert any(r["code"] == "3690.HK" and r["scope"] == "supplemental_unheld" for r in rec_ev["rejected_quotes"])

    if w_branch in {"evict_no_opt", "evict_with_opt"}:
        assert rec_ev["quote_recovery"]["recovered_scopes"]["supplemental_unheld"] == ["9988.HK"]
        assert not any(q["code"] == "1810.HK" for q in rec_ev["quotes"])
        assert any(
            r["code"] == "1810.HK" and r["reject_reason"] == "underlier_quote_stale_at_recovery"
            for r in rec_ev["rejected_quotes"]
        )
        w_opts = [_short_option(symbol="1810.HK", strike=18.0)] if w_branch == "evict_with_opt" else []
        s_w = project_candidate_position_sizing(
            account="acct_a",
            symbol="1810.HK",
            option_type="put",
            strike=18.0,
            multiplier=100,
            currency="HKD",
            net_income_cny=100.0,
            broker="富途",
            portfolio_evidence=rec_ev,
            option_positions=w_opts,
            options_known=True,
        )
        assert s_w["symbol_concentration_current"] == 0.0
        if w_branch == "evict_no_opt":
            assert s_w["symbol_concentration_after_existing_assignments"] == 0.0
            assert s_w["symbol_concentration_after"] is None
        else:
            assert s_w["symbol_concentration_after_existing_assignments"] is None
            assert s_w["symbol_concentration_after"] is None
    elif w_branch == "replace_from_batch":
        assert rec_ev["quote_recovery"]["recovered_scopes"]["supplemental_unheld"] == ["1810.HK", "9988.HK"]
        s_w = project_candidate_position_sizing(
            account="acct_a",
            symbol="1810.HK",
            option_type="put",
            strike=18.0,
            multiplier=100,
            currency="HKD",
            net_income_cny=100.0,
            broker="富途",
            portfolio_evidence=rec_ev,
            option_positions=[],
            options_known=True,
        )
        assert all(s_w[k] is not None for k in SIZING_KEYS)
    else:  # hk_lunch_keep
        assert any(q["code"] == "1810.HK" for q in rec_ev["quotes"])
        s_w = project_candidate_position_sizing(
            account="acct_a",
            symbol="1810.HK",
            option_type="put",
            strike=18.0,
            multiplier=100,
            currency="HKD",
            net_income_cny=100.0,
            broker="富途",
            portfolio_evidence=rec_ev,
            option_positions=[],
            options_known=True,
        )
        assert all(s_w[k] is not None for k in SIZING_KEYS)


def test_ce4c2_untrusted_option_ctx_recovers_current_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """CE-4c-2 & AC-06: recovery is decoupled from option_ctx; untrusted option_ctx still recovers current."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now)},
    )
    cfg = _runtime_config(symbols=["0700.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    batch = _quote_batch(
        run_id="run-4c2",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5}},
        now=now,
    )
    recovered = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-4c2", quotes=batch
    )
    sizing = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=350.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=1000.0,
        broker="富途",
        portfolio_evidence=recovered["position_sizing_evidence"],
        option_positions=[],
        options_known=False,
    )
    assert sizing["symbol_concentration_current"] == pytest.approx(40_000.0 / 1_040_000.0, abs=1e-6)
    assert sizing["symbol_concentration_after_existing_assignments"] is None
    assert sizing["symbol_concentration_after"] is None
    assert "assignment_positions_unavailable" in str(sizing["concentration_unavailable_reason"])


# =============================================================================
# 4. Real FrozenRequiredDataBatch Receipt Loading & 5-Archive Read-Only Audit (§8)
# =============================================================================


def _audit_five_archives(
    *,
    run_dir: Path,
    account: str,
    required_data_root: Path,
    manifest_path: Path | None,
    brief_payload: Mapping[str, Any] | None = None,
    expected_route: tuple[str, str, int] = ("opend", "127.0.0.1", 11111),
) -> dict[str, Any]:
    """Independent §8.2 5-archive read-only verifier: verifies run/account binding, eligibility, scopes, W eviction, source prices, NAVs & Brief."""
    from domain.domain.symbol_identity import canonical_symbol as _canon

    nav_keys = (
        "portfolio_nav_cny",
        "portfolio_nav_after_existing_assignments_cny",
        "portfolio_nav_after_candidate_assignment_cny",
    )
    expected_run_id = run_dir.name
    state_dir = run_dir / "accounts" / account / "state"
    prepared_manifest = state_dir / "prepared_portfolio_context.v1.json"
    option_manifest = state_dir / "prepared_option_positions_context.json"
    opening_snapshot = state_dir / "opening_candidate_snapshot.json"

    if not prepared_manifest.exists() or not opening_snapshot.exists():
        return {
            "violation_count": 0,
            "auditable_count": 0,
            "unverifiable_count": 1,
            "brief_identity_errors": [],
            "brief_metric_mismatches": [],
            "brief_checked": brief_payload is not None,
            "audit_passed": False,
            "error_recovery_rate": "N/A (0/0)",
        }

    opening = json.loads(opening_snapshot.read_text(encoding="utf-8"))
    decisions = opening.get("candidate_decisions") or []
    opening_run_id = str(opening.get("run_id") or "")
    opening_account = str(opening.get("account") or "")
    opening_market = str(opening.get("market") or "").upper()
    if opening_run_id != expected_run_id or opening_account != account:
        return {
            "violation_count": 0,
            "auditable_count": 0,
            "unverifiable_count": len(decisions),
            "brief_identity_errors": [],
            "brief_metric_mismatches": [],
            "brief_checked": brief_payload is not None,
            "audit_passed": False,
            "error_recovery_rate": "N/A (0/0)",
        }

    if not option_manifest.exists():
        return {
            "violation_count": 0,
            "auditable_count": 0,
            "unverifiable_count": len(decisions),
            "brief_identity_errors": [],
            "brief_metric_mismatches": [],
            "brief_checked": brief_payload is not None,
            "audit_passed": False,
            "error_recovery_rate": "N/A (0/0)",
        }

    opt_meta = json.loads(option_manifest.read_text(encoding="utf-8"))
    opt_payload_path = state_dir / opt_meta["payload_relpath"]
    if (
        not opt_payload_path.exists()
        or not opt_meta.get("payload_sha256")
        or sha256_bytes(opt_payload_path.read_bytes()) != opt_meta["payload_sha256"]
        or opt_meta.get("account") != account
        or opt_meta.get("run_id") != expected_run_id
    ):
        return {
            "violation_count": 0,
            "auditable_count": 0,
            "unverifiable_count": len(decisions),
            "brief_identity_errors": [],
            "brief_metric_mismatches": [],
            "brief_checked": brief_payload is not None,
            "audit_passed": False,
            "error_recovery_rate": "N/A (0/0)",
        }
    opt_payload = json.loads(opt_payload_path.read_text(encoding="utf-8"))
    if (
        opt_payload.get("context_status") == "available"
        and opt_payload.get("decision_snapshot_status") == "trusted"
    ):
        raw_opt_positions = opt_payload.get("assignment_positions")
        if not isinstance(raw_opt_positions, list):
            return {
                "violation_count": 0,
                "auditable_count": 0,
                "unverifiable_count": len(decisions),
                "brief_identity_errors": [],
                "brief_metric_mismatches": [],
                "brief_checked": brief_payload is not None,
                "audit_passed": False,
                "error_recovery_rate": "N/A (0/0)",
            }
        # Mirror src/application/short_vol_risk_context.py:32-38: rows missing account degrade to unknown options.
        if any(not isinstance(row, Mapping) or not row.get("account") for row in raw_opt_positions):
            options_known = False
            option_positions = []
        else:
            options_known = True
            option_positions = list(raw_opt_positions)
    else:
        options_known = False
        option_positions = list(opt_payload.get("assignment_positions") or [])

    prep_meta = json.loads(prepared_manifest.read_text(encoding="utf-8"))
    prep_payload_path = state_dir / prep_meta["portfolio_context_relpath"]
    if (
        not prep_payload_path.exists()
        or sha256_bytes(prep_payload_path.read_bytes()) != prep_meta["payload_sha256"]
        or prep_meta.get("run_id") != expected_run_id
        or prep_meta.get("account") != account
    ):
        return {
            "violation_count": 0,
            "auditable_count": 0,
            "unverifiable_count": len(decisions),
            "brief_identity_errors": [],
            "brief_metric_mismatches": [],
            "brief_checked": brief_payload is not None,
            "audit_passed": False,
            "error_recovery_rate": "N/A (0/0)",
        }
    prep_ctx = json.loads(prep_payload_path.read_text(encoding="utf-8"))
    prep_ev = prep_ctx["position_sizing_evidence"]
    fx_rates = prep_ev.get("fx_rates_to_cny") or {}

    # Index 5th archive (Brief representative) strictly by (run_id, account, market, symbol, contract_symbol)
    brief_reps: dict[tuple[str, str], Mapping[str, Any]] = {}
    if isinstance(brief_payload, Mapping):
        if (
            str(brief_payload.get("run_id") or "") != expected_run_id
            or str(brief_payload.get("account") or "") != account
            or str(brief_payload.get("market") or "").upper() != opening_market
        ):
            return {
                "violation_count": 0,
                "auditable_count": 0,
                "unverifiable_count": len(decisions),
                "brief_identity_errors": [],
                "brief_metric_mismatches": [],
                "brief_checked": True,
                "audit_passed": False,
                "error_recovery_rate": "N/A (0/0)",
            }
        for entry in brief_payload.get("candidate_index") or []:
            rep = entry.get("representative") if isinstance(entry, Mapping) else None
            if isinstance(rep, Mapping) and rep.get("symbol") and rep.get("contract_symbol"):
                sym_u = str(rep["symbol"]).upper()
                brief_reps[(sym_u, str(rep["contract_symbol"]))] = rep

    # Independently collect EVERY symbol with any non-zero stock holding in direct snapshot OR PM holdings (no cross-source netting!).
    held_any_source_codes: set[str] = set()
    holding_unknown = False
    for row in (prep_ctx.get("position_snapshot_input") or {}).get("rows") or []:
        if isinstance(row, Mapping) and isinstance(row.get("instrument_ref"), Mapping):
            inst = row["instrument_ref"]
            if app._holding_row_is_stock(inst):
                qty = app._amount(row.get("quantity"))
                if qty is None:
                    holding_unknown = True
                elif qty != 0:
                    c = _canon(inst.get("symbol") or inst.get("code"))
                    if c:
                        held_any_source_codes.add(c)
                    else:
                        holding_unknown = True
    for h in prep_ev.get("holdings") or []:
        if isinstance(h, Mapping) and app._holding_row_is_stock(h):
            qty = app._amount(h.get("quantity"))
            if qty is None:
                holding_unknown = True
            elif qty != 0:
                c = _canon(h.get("code") or h.get("symbol"))
                if c:
                    held_any_source_codes.add(c)
                else:
                    holding_unknown = True

    # Independently assess Scope A account-global recovery eligibility from raw prepared archive.
    prep_fresh = prep_ev.get("freshness") if isinstance(prep_ev.get("freshness"), Mapping) else {}
    prep_pm = prep_ev.get("pm_supplement") if isinstance(prep_ev.get("pm_supplement"), Mapping) else {}
    pm_globally_ok = (
        prep_pm.get("enabled") is not True
        or (
            prep_pm.get("status") == "complete"
            and isinstance(prep_pm.get("freshness"), Mapping)
            and prep_pm["freshness"].get("status") == "fresh"
            and prep_pm["freshness"].get("trust_status") == "trusted"
        )
    )
    orig_held_rejected = [
        r for r in (prep_ev.get("rejected_quotes") or [])
        if isinstance(r, Mapping) and r.get("scope") == "held_baseline"
    ]
    orig_warnings = list(prep_ev.get("warnings") or [])
    if prep_ev.get("status") == "partial":
        expected_held_warnings = {
            f"{r['code']}: Futu quote unavailable ({r['reject_reason']})"
            for r in orig_held_rejected
            if r.get("code") and r.get("reject_reason")
        }
        account_globally_recoverable = (
            pm_globally_ok
            and bool(orig_held_rejected)
            and prep_fresh.get("trust_status") == "partial"
            and len(expected_held_warnings) == len(orig_held_rejected)
            and set(orig_warnings) == expected_held_warnings
            and set(prep_fresh.get("reason_codes") or []) == expected_held_warnings | {"SCENARIO_SOURCE_PARTIAL"}
        )
    elif prep_ev.get("status") == "complete":
        account_globally_recoverable = (
            pm_globally_ok
            and not orig_warnings
            and not orig_held_rejected
            and prep_fresh.get("status") == "fresh"
            and prep_fresh.get("trust_status") == "trusted"
            and not (prep_fresh.get("reason_codes") or [])
        )
    else:
        account_globally_recoverable = False
    required_held_codes = {_canon(r.get("code")) for r in orig_held_rejected if _canon(r.get("code"))}

    orig_rejected_by_code = {
        _canon(r.get("code")): r
        for r in (prep_ev.get("rejected_quotes") or [])
        if isinstance(r, Mapping) and _canon(r.get("code"))
    }
    orig_quotes_by_code = {
        _canon(q.get("code")): q
        for q in (prep_ev.get("quotes") or [])
        if isinstance(q, Mapping) and _canon(q.get("code"))
    }

    isolated_unheld_codes = {
        _canon(r.get("code"))
        for r in (prep_ev.get("rejected_quotes") or [])
        if isinstance(r, Mapping) and r.get("scope") == "supplemental_unheld" and _canon(r.get("code"))
    } | {
        _canon(i.get("code"))
        for i in (prep_ev.get("supplemental_quote_issues") or [])
        if isinstance(i, Mapping) and i.get("scope") == "supplemental_unheld" and _canon(i.get("code"))
    }
    had_unheld_isolation = bool(isolated_unheld_codes)
    had_prepared_partial = prep_ev.get("status") == "partial"

    # Build accepted-decision representative index BEFORE event filtering so Brief identity & metric checks
    # are decoupled from recovery/isolation denominator eligibility and never double-count candidates.
    accepted_by_rep_key: dict[tuple[str, str], tuple[str, Mapping[str, Any]]] = {}
    for idx, item in enumerate(decisions):
        od = item.get("opening_decision") or {}
        if od.get("accepted") is not True:
            continue
        ni = od.get("normalized_input") or {}
        sym_u = str(ni.get("symbol") or "").upper()
        csym = str(ni.get("contract_symbol") or "")
        if sym_u and csym:
            accepted_by_rep_key[(sym_u, csym)] = (str(item.get("candidate_id") or f"idx:{idx}"), ni)

    brief_identity_errors: list[tuple[str, str]] = []
    brief_metric_mismatches: set[str] = set()
    if brief_payload is not None:
        for rep_key, rep in brief_reps.items():
            if rep_key not in accepted_by_rep_key:
                brief_identity_errors.append(rep_key)
                continue
            cand_id_rep, accepted_norm = accepted_by_rep_key[rep_key]
            rep_metrics = rep.get("metrics") or {}
            if any(accepted_norm.get(k) != rep_metrics.get(k) for k in (*SIZING_KEYS, *nav_keys)):
                brief_metric_mismatches.add(cand_id_rep)

    violated_candidate_ids: set[str] = set()
    auditable_candidate_ids: set[str] = set()
    unverifiable_candidate_ids: set[str] = set()
    seen_candidate_ids: set[str] = set()

    for idx, item in enumerate(decisions):
        cand_id = str(item.get("candidate_id") or f"idx:{idx}")
        seen_candidate_ids.add(cand_id)
        od = item.get("opening_decision") or {}
        norm = od.get("normalized_input") or {}
        proof = norm.get("position_sizing_quote_recovery")
        has_output = any(norm.get(k) is not None for k in (*SIZING_KEYS, *nav_keys))
        rep_key = (str(norm.get("symbol") or "").upper(), str(norm.get("contract_symbol") or ""))

        # Contract failure: prepared was partial, output became non-null, yet proof is missing!
        if had_prepared_partial and has_output and not isinstance(proof, Mapping):
            auditable_candidate_ids.add(cand_id)
            violated_candidate_ids.add(cand_id)
            continue

        # Non-released fail-closed partial or native complete with no recovery/isolation -> NOT in denominator!
        if not isinstance(proof, Mapping):
            if had_prepared_partial or not had_unheld_isolation:
                continue
            # Pure B2 unheld isolation on complete baseline: verify isolated symbols have 0 shares in EVERY source & recompute + Brief check!
            auditable_candidate_ids.add(cand_id)
            if not pm_globally_ok or holding_unknown or any(c in held_any_source_codes for c in isolated_unheld_codes):
                violated_candidate_ids.add(cand_id)
                continue
            recomputed = project_candidate_position_sizing(
                account=account,
                symbol=str(norm["symbol"]),
                option_type=str(norm.get("option_type") or item.get("strategy_mode") or "put"),
                strike=float(norm["strike"]),
                multiplier=int(norm.get("multiplier") or 100),
                currency=str(norm.get("currency") or "HKD"),
                net_income_cny=float(norm["net_income_cny"]),
                broker=str(norm.get("broker") or "富途"),
                portfolio_evidence=prep_ev,
                option_positions=option_positions,
                options_known=options_known,
            )
            if any(recomputed[k] != norm.get(k) for k in (*SIZING_KEYS, *nav_keys)):
                violated_candidate_ids.add(cand_id)
                continue
            if brief_payload is not None and od.get("accepted") is True and rep_key in brief_reps:
                rep_metrics = brief_reps[rep_key].get("metrics") or {}
                if any(recomputed[k] != rep_metrics.get(k) for k in (*SIZING_KEYS, *nav_keys)):
                    violated_candidate_ids.add(cand_id)
            continue

        # Recovery path: independently verify Scope A global eligibility (including broker gate at eval_dt),
        # run/account/source_snapshot_id, per-symbol eligibility, scopes, all isolated symbols, receipts & source price!
        if manifest_path is None or not manifest_path.exists():
            unverifiable_candidate_ids.add(cand_id)
            continue
        try:
            eval_dt = datetime.fromisoformat(str(proof.get("evaluated_at_utc") or ""))
        except Exception:
            auditable_candidate_ids.add(cand_id)
            violated_candidate_ids.add(cand_id)
            continue
        expected_source_snap = (prep_ev.get("snapshot") or {}).get("snapshot_id")
        broker_err_at_eval = app._broker_context_error(account, prep_ctx, now_utc=eval_dt)
        if (
            not account_globally_recoverable
            or broker_err_at_eval is not None
            or str(proof.get("run_id") or "") != expected_run_id
            or str(proof.get("account") or "") != account
            or not expected_source_snap
            or proof.get("source_snapshot_id") != expected_source_snap
        ):
            auditable_candidate_ids.add(cand_id)
            violated_candidate_ids.add(cand_id)
            continue
        try:
            batch = resolve_frozen_required_data_csv_bytes_batch(
                manifest_path=manifest_path,
                expected_run_id=expected_run_id,
                required_data_root=required_data_root,
                now=eval_dt,
            )
        except Exception:
            unverifiable_candidate_ids.add(cand_id)
            continue

        auditable_candidate_ids.add(cand_id)
        source_rebuilt_quotes: dict[str, dict[str, Any]] = {}
        proof_quotes_by_code = {q["code"]: dict(q) for q in (proof.get("quotes") or [])}
        rec_scopes = proof.get("recovered_scopes") if isinstance(proof.get("recovered_scopes"), Mapping) else {}
        declared_held = set(rec_scopes.get("held_baseline") or [])
        declared_unheld = set(rec_scopes.get("supplemental_unheld") or [])
        violated = False
        if (
            (declared_held & declared_unheld)
            or (declared_held | declared_unheld) != set(proof_quotes_by_code)
            or declared_held != required_held_codes
            or (holding_unknown and bool(declared_unheld | isolated_unheld_codes))
            or any(c in held_any_source_codes for c in declared_unheld)
            or any(c in held_any_source_codes for c in isolated_unheld_codes)
        ):
            violated = True

        for code, pq in proof_quotes_by_code.items():
            if violated:
                break
            # 1. Independently verify original recovery eligibility & exact scope from prepared archive + raw holdings!
            orig_rej = orig_rejected_by_code.get(code)
            orig_q = orig_quotes_by_code.get(code)
            prior_obs_at = None
            if orig_rej is not None:
                expected_scope = orig_rej.get("scope")
                if expected_scope not in {"held_baseline", "supplemental_unheld"}:
                    violated = True
                    break
                if (expected_scope == "held_baseline" and code not in declared_held) or (
                    expected_scope == "supplemental_unheld" and (code not in declared_unheld or code in held_any_source_codes)
                ):
                    violated = True
                    break
                if not app._rejected_quote_is_recoverable(orig_rej, expected_source=str(pq.get("source") or "")):
                    violated = True
                    break
                prior_obs_at = orig_rej.get("raw_observed_at_utc")
            elif orig_q is not None and code in declared_unheld and code not in held_any_source_codes:
                obs_orig = orig_q.get("quote_observation")
                reval = app._existing_direct_quote_revalidation_reason(orig_q, now_utc=eval_dt)
                if (
                    reval != "underlier_quote_stale"
                    or not isinstance(obs_orig, Mapping)
                    or obs_orig.get("sec_status") != "NORMAL"
                    or obs_orig.get("suspension") is not False
                ):
                    violated = True
                    break
                prior_obs_at = orig_q.get("observed_at")
            else:
                violated = True
                break

            # 2. Independently verify full source receipt fields, route binding, freshness, monotonicity & price from verified batch!
            try:
                entry, _ = batch.resolve(code, now=eval_dt)
            except Exception:
                violated = True
                break
            src_ref = (proof.get("source_receipts") or {}).get(code) or {}
            binding = (entry.get("expected_fetch_contract") or {}).get("fetch_binding") or {}
            if (
                not src_ref.get("snapshot_id")
                or not src_ref.get("receipt_relpath")
                or src_ref.get("snapshot_id") != entry.get("snapshot_id")
                or src_ref.get("receipt_relpath") != entry.get("receipt_relpath")
                or src_ref.get("receipt_hash") != entry["receipt_hash"]
                or src_ref.get("payload_sha256") != entry["payload_sha256"]
                or (binding.get("source"), binding.get("host"), binding.get("port")) != expected_route
            ):
                violated = True
                break
            raw_obs = ((entry.get("expected_fetch_contract") or {}).get("fetch_plan") or {}).get("underlier_observation") or {}
            src_price = Decimal(str(raw_obs["last_price"]))
            src_obs_dt = datetime.fromisoformat(str(raw_obs["observed_at_utc"]))
            age = (eval_dt - src_obs_dt).total_seconds()
            if (
                raw_obs.get("sec_status") != "NORMAL"
                or raw_obs.get("suspension") is not False
                or not (0 <= age <= 300)
                or Decimal(str(pq["price_native"])) != src_price
            ):
                violated = True
                break
            if prior_obs_at not in (None, ""):
                prior_dt = datetime.fromisoformat(str(prior_obs_at))
                if src_obs_dt <= prior_dt:
                    violated = True
                    break
            ccy = str(pq["currency"])
            rate = Decimal(1) if ccy == "CNY" else Decimal(str(fx_rates[f"{ccy}CNY"]))
            if Decimal(str(pq["price_cny"])) != src_price * rate:
                violated = True
                break
            source_rebuilt_quotes[code] = {
                "code": code,
                "currency": ccy,
                "price_native": str(src_price),
                "price_cny": str(src_price * rate),
                "exchange_rate_to_cny": str(rate),
                "source": pq["source"],
                "observed_at": raw_obs["observed_at_utc"],
                "is_stale": False,
            }
        if violated:
            violated_candidate_ids.add(cand_id)
            continue

        # 3. Replay unreplaced quote revalidation: fail if held quote expired; evict expired unheld W (never bring back!)
        recovered_codes = set(source_rebuilt_quotes)
        kept_existing_quotes: list[dict[str, Any]] = []
        for q in prep_ev.get("quotes") or []:
            if not isinstance(q, Mapping):
                continue
            qc = _canon(q.get("code"))
            if qc in recovered_codes:
                continue
            if q.get("source") in {"futu_opend_market_snapshot", "futu_opend_daily_close"} and qc:
                reval = app._existing_direct_quote_revalidation_reason(q, now_utc=eval_dt)
                if reval is not None:
                    if qc in held_any_source_codes:
                        violated = True
                        break
                    continue
            kept_existing_quotes.append(dict(q))
        if violated:
            violated_candidate_ids.add(cand_id)
            continue

        remaining_rejected = [
            r for r in (prep_ev.get("rejected_quotes") or [])
            if isinstance(r, Mapping) and _canon(r.get("code")) not in recovered_codes
        ]
        merged_quotes = list(source_rebuilt_quotes.values()) + kept_existing_quotes
        rebuilt_ev = {
            **prep_ev,
            "status": "complete",
            "warnings": [],
            "rejected_quotes": remaining_rejected,
            "quotes": merged_quotes,
            "freshness": {**prep_ev["freshness"], "status": "fresh", "trust_status": "trusted", "reason_codes": []},
        }
        recomputed = project_candidate_position_sizing(
            account=account,
            symbol=str(norm["symbol"]),
            option_type=str(norm.get("option_type") or item.get("strategy_mode") or "put"),
            strike=float(norm["strike"]),
            multiplier=int(norm.get("multiplier") or 100),
            currency=str(norm.get("currency") or "HKD"),
            net_income_cny=float(norm["net_income_cny"]),
            broker=str(norm.get("broker") or "富途"),
            portfolio_evidence=rebuilt_ev,
            option_positions=option_positions,
            options_known=options_known,
        )
        # Check ALL 3 ratios AND ALL 3 NAVs against candidate snapshot
        if any(recomputed[k] != norm.get(k) for k in (*SIZING_KEYS, *nav_keys)):
            violated_candidate_ids.add(cand_id)
            continue
        # Cross-check 5th archive (Brief representative) if accepted and present
        if brief_payload is not None and od.get("accepted") is True and rep_key in brief_reps:
            rep_metrics = brief_reps[rep_key].get("metrics") or {}
            if any(recomputed[k] != rep_metrics.get(k) for k in (*SIZING_KEYS, *nav_keys)):
                violated_candidate_ids.add(cand_id)

    violation_count = len(violated_candidate_ids)
    auditable_count = len(auditable_candidate_ids)
    unverifiable_count = len(unverifiable_candidate_ids)
    rate = "N/A (0/0)" if auditable_count == 0 else f"{violation_count}/{auditable_count}"
    return {
        "violation_count": violation_count,
        "auditable_count": auditable_count,
        "unverifiable_count": unverifiable_count,
        "candidate_ids": sorted(seen_candidate_ids),
        "brief_identity_errors": sorted(brief_identity_errors),
        "brief_metric_mismatches": sorted(brief_metric_mismatches),
        "brief_checked": brief_payload is not None,
        "audit_passed": (
            violation_count == 0
            and unverifiable_count == 0
            and not brief_identity_errors
            and not brief_metric_mismatches
        ),
        "error_recovery_rate": rate,
    }


def test_real_receipt_load_recovery_seal_and_five_archive_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Real seal_required_data_snapshot -> resolve_frozen_required_data_csv_bytes_batch -> recovery -> 5-archive audit."""
    now = datetime.now(timezone.utc)
    run_id = "run-audit-1"
    run_dir = tmp_path / "output_runs" / run_id
    req_root = run_dir / "required_data"
    manifest_path = run_dir / "state" / "required_data_snapshot_manifest.v1.json"
    req_root.mkdir(parents=True, exist_ok=True)

    # 1. Seal a real required-data receipt + manifest with fresh 0700.HK via canonical publisher
    now = now.replace(microsecond=0)
    obs_fresh = _make_obs("HK.00700", market="HK", price=110.0, age_seconds=5, now_utc=now)
    orig_fetch_plan = rds_tests._fetch_plan
    def _plan_with_obs(sym: str, **kw: Any) -> dict[str, Any]:
        base_plan = orig_fetch_plan(sym, **kw)
        base_plan["spot_reference"] = 110.0
        base_plan["underlier_observation"] = obs_fresh.to_dict()
        for sp in base_plan.get("side_plans") or []:
            sp["spot_reference"] = 110.0
        req = base_plan.get("request")
        if isinstance(req, dict):
            req["spot_reference"] = 110.0
            for sw in (req.get("side_strike_windows") or {}).values():
                if isinstance(sw, dict):
                    sw["spot_reference"] = 110.0
        return base_plan

    orig_save = rds_tests.save_outputs

    def _save_with_obs(base_dir: Path, sym: str, payload: dict[str, Any], **kw: Any):
        patched = deepcopy(payload)
        patched.setdefault("meta", {})["underlier_observation"] = obs_fresh.to_dict()
        return orig_save(base_dir, sym, patched, **kw)

    monkeypatch.setattr(rds_tests, "_OBSERVED_AT", now.isoformat().replace("+00:00", "Z"))
    monkeypatch.setattr(rds_tests, "_fetch_plan", _plan_with_obs)
    monkeypatch.setattr(rds_tests, "save_outputs", _save_with_obs)
    rds_tests._publish_quote(req_root, run_id=run_id, symbol="0700.HK", canonical_blob=True)
    summary = rds_tests._summary("0700.HK")
    seal_required_data_snapshot(
        manifest_path=manifest_path,
        required_data_root=req_root,
        run_id=run_id,
        prefetch_summary=summary,
        sealed_at=now,
    )
    real_batch = resolve_frozen_required_data_csv_bytes_batch(
        manifest_path=manifest_path,
        expected_run_id=run_id,
        required_data_root=req_root,
        now=now,
    )

    # 2. Prepare portfolio context with stale 0700.HK through real adapter & seal prepared_portfolio_context
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=340.0, age_seconds=450, now_utc=now)},
    )
    cfg = _runtime_config(symbols=["0700.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 1000, currency="HKD")],
        observed_at=now,
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=0.9)
    )
    acct_state = run_dir / "accounts" / "acct_a" / "state"
    acct_state.mkdir(parents=True, exist_ok=True)
    prep_bytes = (json.dumps(prepared, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    prep_sha = sha256_bytes(prep_bytes)
    prep_rel = f"portfolio_context.{prep_sha}.json"
    (acct_state / prep_rel).write_bytes(prep_bytes)
    prep_manifest_payload = {
        "schema_version": PREPARED_PORTFOLIO_CONTEXT_SCHEMA,
        "run_id": run_id,
        "account": "acct_a",
        "status": "ready",
        "prepared_at_utc": now.isoformat(),
        "promoted_at_utc": now.isoformat(),
        "account_config_sha256": "a" * 64,
        "portfolio_context_relpath": prep_rel,
        "payload_sha256": prep_sha,
        "portfolio_source_name": "futu",
        "portfolio_source_account": "acct_a",
        "source_as_of_utc": str(prepared.get("source_observed_at") or prepared.get("as_of_utc") or ""),
    }
    prep_manifest_path = acct_state / "prepared_portfolio_context.v1.json"
    prep_manifest_path.write_text(json.dumps(prep_manifest_payload, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")
    loaded_prep = load_prepared_portfolio_context(
        manifest_path=prep_manifest_path,
        expected_base=tmp_path,
        expected_run_id=run_id,
        expected_account="acct_a",
        expected_account_config_sha256="a" * 64,
    )
    assert loaded_prep["position_sizing_evidence"]["status"] == "partial"

    # 3. Recover via real FrozenRequiredDataBatch
    recovered = recover_position_sizing_quotes(
        context=loaded_prep,
        runtime_config=cfg,
        account="acct_a",
        run_id=run_id,
        quotes=real_batch,
    )
    assert recovered["position_sizing_evidence"]["status"] == "complete"
    proof = recovered["position_sizing_evidence"]["quote_recovery"]
    assert proof["recovered_scopes"] == {"held_baseline": ["0700.HK"], "supplemental_unheld": []}

    # 4. Run underwriting on TWO contracts of same symbol (verifying candidate_id key preserves multi-contract!)
    def _seal_for_options(option_positions: list[dict[str, Any]], *, options_known: bool, strip_proof: bool = False):
        (acct_state / "opening_candidate_snapshot.json").unlink(missing_ok=True)
        opt_payload = {
            "context_status": "available" if options_known else "unavailable",
            "decision_snapshot_status": "trusted" if options_known else "untrusted",
            "assignment_positions": option_positions,
        }
        opt_bytes = json.dumps(opt_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        (acct_state / "option_positions_context.json").write_bytes(opt_bytes)
        (acct_state / "prepared_option_positions_context.json").write_text(
            json.dumps(
                {
                    "payload_relpath": "option_positions_context.json",
                    "payload_sha256": sha256_bytes(opt_bytes),
                    "run_id": run_id,
                    "account": "acct_a",
                }
            ),
            encoding="utf-8",
        )
        rows = [
            _candidate(
                symbol="0700.HK",
                contract_symbol="HK.TCH260821P350000",
                expiration="2026-08-21",
                strike=350.0,
                spot=400.0,
                currency="HKD",
                multiplier=100,
                net_income_cny=2000.0,
                cash_free_cny=1_000_000.0,
                cash_free_total_cny=1_000_000.0,
                **_earnings_evidence(),
            ),
            _candidate(
                symbol="0700.HK",
                contract_symbol="HK.TCH260821P360000",
                expiration="2026-08-21",
                strike=360.0,
                spot=400.0,
                currency="HKD",
                multiplier=100,
                net_income_cny=2500.0,
                cash_free_cny=1_000_000.0,
                cash_free_total_cny=1_000_000.0,
                **_earnings_evidence(),
            ),
        ]
        decisions: list[dict[str, Any]] = []
        enriched = enrich_and_filter_sell_put_underwriting(
            df_labeled=pd.DataFrame(rows),
            symbol="0700.HK",
            sell_put_cfg={"strategy": "insurance_underwriting"},
            portfolio_ctx={**recovered, "option_ctx": opt_payload},
            exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.9)),
            decision_sink_fn=decisions.extend,
        )
        seal_opening_candidate_snapshot(
            base=tmp_path,
            run_id=run_id,
            account="acct_a",
            market="HK",
            physical_account={
                "status": "available",
                "logical_account": "acct_a",
                "futu_account_id": "1001",
                "trd_env": "REAL",
                "market": "HK",
                "source": "opend",
            },
            account_config_sha256="a" * 64,
            strategy_policy_sha256="b" * 64,
            dependencies=_fixture_dependencies(),
            scan_statuses=[
                {
                    "symbol": "0700.HK",
                    "strategy_mode": "put",
                    "status": "completed",
                    "reason": None,
                    "quote_snapshot_id": None,
                    "quote_receipt_relpath": None,
                }
            ],
            final_candidates={"put": json.loads(enriched.to_json(orient="records"))},
            candidate_evaluations={"put": decisions},
            run_mode={"scan_mode": "standard", "executable": True},
            sealed_at=now.isoformat(),
        )
        if strip_proof:
            # Simulate tampered archived snapshot where proof was omitted on disk
            snap_file = acct_state / "opening_candidate_snapshot.json"
            data = json.loads(snap_file.read_text(encoding="utf-8"))
            for item in data.get("candidate_decisions") or []:
                ((item.get("opening_decision") or {}).get("normalized_input") or {}).pop(
                    "position_sizing_quote_recovery", None
                )
            snap_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return decisions

    # 4a: 0 open short options + 5th archive Brief cross-check (same run_id!) -> both contracts verified, 0 violations
    d_zero = _seal_for_options([], options_known=True)
    brief_5th = _sample_brief(
        sell_put=[
            _brief_candidate(
                symbol="0700.HK",
                contract_symbol="HK.TCH260821P350000",
                sizing_current=d_zero[0]["normalized_input"]["symbol_concentration_current"],
                sizing_existing=d_zero[0]["normalized_input"]["symbol_concentration_after_existing_assignments"],
                sizing_after=d_zero[0]["normalized_input"]["symbol_concentration_after"],
                nav_cur=d_zero[0]["normalized_input"]["portfolio_nav_cny"],
                nav_ex=d_zero[0]["normalized_input"]["portfolio_nav_after_existing_assignments_cny"],
                nav_after=d_zero[0]["normalized_input"]["portfolio_nav_after_candidate_assignment_cny"],
            )
        ]
    )
    brief_5th["run_id"] = run_id
    res_zero_opt = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_zero_opt["violation_count"] == 0
    assert res_zero_opt["auditable_count"] == 2
    assert len(res_zero_opt["candidate_ids"]) == 2

    # 4a-cross-run: Brief from a different run_id must NOT be accepted as verified pass!
    wrong_run_brief = {**brief_5th, "run_id": "run-demo-other"}
    res_wrong_brief_run = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=wrong_run_brief
    )
    assert res_wrong_brief_run["unverifiable_count"] == 2 and res_wrong_brief_run["auditable_count"] == 0

    # 4b: 1 open short option (same assets, different existing assignments) -> distinct recomputed values, 0 violations
    d_with_opt = _seal_for_options([_short_option(symbol="0700.HK", strike=340.0)], options_known=True)
    assert d_with_opt[0]["normalized_input"]["symbol_concentration_after_existing_assignments"] > d_with_opt[0]["normalized_input"]["symbol_concentration_current"]
    res_with_opt = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_with_opt["violation_count"] == 0
    assert res_with_opt["auditable_count"] == 2

    # 4c: untrusted option_positions_context -> current verified, after_* None, 0 violations
    _seal_for_options([], options_known=False)
    res_untrusted = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_untrusted["violation_count"] == 0
    assert res_untrusted["auditable_count"] == 2

    # 4d: Adversarial tamper (Finding 05): retain source price 110 & source hashes, tamper proof price -> 222
    # AND synchronously rewrite ratios to match 222 -> independent source-observation recomputation MUST catch it!
    _seal_for_options([], options_known=True)
    snap_file = acct_state / "opening_candidate_snapshot.json"
    tampered_price = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in tampered_price["candidate_decisions"]:
        ni = item["opening_decision"]["normalized_input"]
        ni["position_sizing_quote_recovery"]["quotes"][0]["price_native"] = "222.0"
        ni["position_sizing_quote_recovery"]["quotes"][0]["price_cny"] = "199.8"
        # Synchronously adjust ratios as if 222 were true (NAV = 1,000,000 + 199,800 = 1,199,800)
        ni["symbol_concentration_current"] = round(199_800.0 / 1_199_800.0, 6)
        ni["symbol_concentration_after_existing_assignments"] = ni["symbol_concentration_current"]
    snap_file.write_text(json.dumps(tampered_price, ensure_ascii=False, indent=2), encoding="utf-8")
    res_bad_price = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_bad_price["violation_count"] == 2
    assert res_bad_price["auditable_count"] == 2

    # 4e: Adversarial tamper (Finding 05): keep ratios & proof untouched, tamper NAV -> 7 -> MUST catch it!
    _seal_for_options([], options_known=True)
    tampered_nav = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in tampered_nav["candidate_decisions"]:
        ni = item["opening_decision"]["normalized_input"]
        ni["portfolio_nav_cny"] = 7.0
        ni["portfolio_nav_after_candidate_assignment_cny"] = 7.0
    snap_file.write_text(json.dumps(tampered_nav, ensure_ascii=False, indent=2), encoding="utf-8")
    res_bad_nav = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_bad_nav["violation_count"] == 2

    # 4f: Tampered Brief representative (5th archive mismatch) -> caught as violation!
    _seal_for_options([], options_known=True)
    bad_brief = deepcopy(brief_5th)
    bad_brief["candidate_index"][0]["representative"]["metrics"]["symbol_concentration_current"] = 0.999999
    res_bad_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=bad_brief
    )
    assert res_bad_brief["violation_count"] == 1

    # 4g: Missing proof on recovered non-null output -> caught as contract violation!
    _seal_for_options([], options_known=True, strip_proof=True)
    res_tampered = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_tampered["violation_count"] == 2
    assert res_tampered["auditable_count"] == 2

    # 4g2: Finding 05 adversarial checks — (i) original rejected quote suspended/HALT -> violation;
    # (ii) recovered_scopes swapped held_baseline -> supplemental_unheld -> violation;
    # (iii) option manifest run_id swapped to wrong-run -> unverifiable;
    # (iv) un-released fail-closed partial (proof=None, ratios & NAVs all None) -> 0/0 N/A!
    _seal_for_options([], options_known=True)
    # (i) Mutate prepared rejected quote to suspension=True/HALT & update prepared manifest SHA
    orig_prep_bytes = (acct_state / prep_rel).read_bytes()
    orig_prep_manifest_text = prep_manifest_path.read_text(encoding="utf-8")
    halted_prep = json.loads(orig_prep_bytes.decode("utf-8"))
    halted_prep["position_sizing_evidence"]["rejected_quotes"][0].update(suspension=True, sec_status="HALT")
    halted_bytes = json.dumps(halted_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    halted_sha = sha256_bytes(halted_bytes)
    (acct_state / f"portfolio_context.{halted_sha}.json").write_bytes(halted_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{halted_sha}.json", "payload_sha256": halted_sha}),
        encoding="utf-8",
    )
    res_halted = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_halted["violation_count"] == 2 and res_halted["auditable_count"] == 2
    # Restore valid prepared manifest
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (ii) Mutate recovered_scopes from held_baseline to supplemental_unheld -> violation!
    _seal_for_options([], options_known=True)
    swapped_scope = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in swapped_scope["candidate_decisions"]:
        item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]["recovered_scopes"] = {
            "held_baseline": [],
            "supplemental_unheld": ["0700.HK"],
        }
    snap_file.write_text(json.dumps(swapped_scope, ensure_ascii=False, indent=2), encoding="utf-8")
    res_bad_scope = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_bad_scope["violation_count"] == 2 and res_bad_scope["auditable_count"] == 2

    # (iii) Mutate option manifest run_id to wrong-run (keeping valid payload_sha256) -> unverifiable!
    _seal_for_options([], options_known=True)
    opt_manifest_path = acct_state / "prepared_option_positions_context.json"
    bad_opt_meta = json.loads(opt_manifest_path.read_text(encoding="utf-8"))
    bad_opt_meta["run_id"] = "wrong-run"
    opt_manifest_path.write_text(json.dumps(bad_opt_meta), encoding="utf-8")
    res_wrong_opt_run = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_wrong_opt_run["unverifiable_count"] == 2 and res_wrong_opt_run["auditable_count"] == 0 and res_wrong_opt_run["error_recovery_rate"] == "N/A (0/0)"

    # (iv) Un-released fail-closed partial (proof=None, all 3 ratios & all 3 NAVs None, no isolation) -> N/A (0/0)!
    _seal_for_options([], options_known=True)
    fail_closed_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in fail_closed_snap["candidate_decisions"]:
        ni = item["opening_decision"]["normalized_input"]
        ni.pop("position_sizing_quote_recovery", None)
        for k in (
            *SIZING_KEYS,
            "portfolio_nav_cny",
            "portfolio_nav_after_existing_assignments_cny",
            "portfolio_nav_after_candidate_assignment_cny",
        ):
            ni[k] = None
    snap_file.write_text(json.dumps(fail_closed_snap, ensure_ascii=False, indent=2), encoding="utf-8")
    res_fail_closed_partial = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_fail_closed_partial["violation_count"] == 0
    assert res_fail_closed_partial["auditable_count"] == 0
    assert res_fail_closed_partial["error_recovery_rate"] == "N/A (0/0)"

    # 4g3: Round-3 Finding 05 adversarial checks —
    # (v) Real PM partial + stale 0700.HK prepared archive paired with released candidates -> violation_count == 2!
    _seal_for_options([], options_known=True)
    monkeypatch.setattr(
        app,
        "read_portfolio_valuation_evidence",
        lambda **kw: _pm_evidence(
            accounts=["acct_a"], status="partial", holdings=[], warnings=["PM partial"],
            freshness={"status": "fresh", "trust_status": "partial"}, now=now,
        ),
    )
    pm_partial_prep = prepare_position_sizing_evidence(
        context=ctx, runtime_config=_runtime_config(symbols=["0700.HK"], pm_enabled=True),
        account="acct_a", fx_observation=_fx_observation(hkd=0.9, now=now),
    )
    assert recover_position_sizing_quotes(
        context=pm_partial_prep, runtime_config=_runtime_config(symbols=["0700.HK"], pm_enabled=True),
        account="acct_a", run_id=run_id, quotes=real_batch,
    ) is pm_partial_prep
    pm_p_bytes = json.dumps(pm_partial_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    pm_p_sha = sha256_bytes(pm_p_bytes)
    (acct_state / f"portfolio_context.{pm_p_sha}.json").write_bytes(pm_p_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{pm_p_sha}.json", "payload_sha256": pm_p_sha}),
        encoding="utf-8",
    )
    res_pm_global_block = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_pm_global_block["violation_count"] == 2 and res_pm_global_block["auditable_count"] == 2
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (vi) Co-tamper prepared rejected_quotes AND proof.recovered_scopes to supplemental_unheld while 1000 shares held -> violation_count == 2!
    _seal_for_options([], options_known=True)
    co_prep = json.loads(orig_prep_bytes.decode("utf-8"))
    co_prep["position_sizing_evidence"]["status"] = "complete"
    co_prep["position_sizing_evidence"]["warnings"] = []
    co_prep["position_sizing_evidence"]["freshness"].update(status="fresh", trust_status="trusted", reason_codes=[])
    co_prep["position_sizing_evidence"]["rejected_quotes"][0]["scope"] = "supplemental_unheld"
    co_bytes = json.dumps(co_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    co_sha = sha256_bytes(co_bytes)
    (acct_state / f"portfolio_context.{co_sha}.json").write_bytes(co_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{co_sha}.json", "payload_sha256": co_sha}),
        encoding="utf-8",
    )
    co_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in co_snap["candidate_decisions"]:
        item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]["recovered_scopes"] = {
            "held_baseline": [], "supplemental_unheld": ["0700.HK"],
        }
    snap_file.write_text(json.dumps(co_snap, ensure_ascii=False, indent=2), encoding="utf-8")
    res_co_tamper = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_co_tamper["violation_count"] == 2 and res_co_tamper["auditable_count"] == 2
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (vii) Missing run_id/account in prepared manifest -> unverifiable!
    _seal_for_options([], options_known=True)
    missing_id_meta = {k: v for k, v in prep_manifest_payload.items() if k not in {"run_id", "account"}}
    prep_manifest_path.write_text(json.dumps(missing_id_meta), encoding="utf-8")
    res_no_prep_id = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_no_prep_id["unverifiable_count"] == 2 and res_no_prep_id["auditable_count"] == 0
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (viii) Wrong proof.source_snapshot_id -> violation_count == 2!
    _seal_for_options([], options_known=True)
    bad_src_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in bad_src_snap["candidate_decisions"]:
        item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]["source_snapshot_id"] = "wrong-snap"
    snap_file.write_text(json.dumps(bad_src_snap, ensure_ascii=False, indent=2), encoding="utf-8")
    res_wrong_src_snap = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_wrong_src_snap["violation_count"] == 2

    # (ix) Trusted option payload missing assignment_positions (with re-hashed SHA) -> unverifiable!
    _seal_for_options([], options_known=True)
    bad_opt_body = json.dumps({"context_status": "available", "decision_snapshot_status": "trusted"}).encode("utf-8")
    (acct_state / "option_positions_context.json").write_bytes(bad_opt_body)
    (acct_state / "prepared_option_positions_context.json").write_text(
        json.dumps({"payload_relpath": "option_positions_context.json", "payload_sha256": sha256_bytes(bad_opt_body), "run_id": run_id, "account": "acct_a"}),
        encoding="utf-8",
    )
    res_missing_opt_list = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path)
    assert res_missing_opt_list["unverifiable_count"] == 2 and res_missing_opt_list["auditable_count"] == 0

    # (x) Brief representative with non-existent contract for 0700.HK -> identity error fails audit without distorting candidate count!
    _seal_for_options([], options_known=True)
    unmatched_brief = deepcopy(brief_5th)
    unmatched_brief["candidate_index"][0]["representative"]["contract_symbol"] = "HK.TCH260821P999000"
    res_unmatched_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=unmatched_brief
    )
    assert res_unmatched_brief["audit_passed"] is False
    assert res_unmatched_brief["brief_identity_errors"] == [("0700.HK", "HK.TCH260821P999000")]
    assert res_unmatched_brief["violation_count"] == 0

    # 4g4: Round-4 Findings 05 & 09 + residual hardening regressions —
    # (xi) Broker snapshot aged 295s->300s (boundary pass) vs 295s->305s (stale at eval_dt while source quote is 15s fresh):
    # production rejects 305s, and audit catches illegally released 305s as 2/2 even with accurate Brief!
    aged_ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 1000, currency="HKD")],
        observed_at=now - timedelta(seconds=295),
    )

    class _FixedNowPrep(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now

    with monkeypatch.context() as mp:
        mp.setattr(app, "datetime", _FixedNowPrep)
        aged_prep = prepare_position_sizing_evidence(
            context=aged_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=0.9, now=now),
        )
    assert app._broker_context_error("acct_a", aged_prep, now_utc=now) is None
    assert app._broker_context_error("acct_a", aged_prep, now_utc=now + timedelta(seconds=5)) is None
    assert app._broker_context_error("acct_a", aged_prep, now_utc=now + timedelta(seconds=10)) is not None

    aged_prep_bytes = (json.dumps(aged_prep, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    aged_prep_sha = sha256_bytes(aged_prep_bytes)
    aged_prep_rel = f"portfolio_context.{aged_prep_sha}.json"
    (acct_state / aged_prep_rel).write_bytes(aged_prep_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": aged_prep_rel, "payload_sha256": aged_prep_sha}),
        encoding="utf-8",
    )
    # 295s -> 300s (+5s): source quote is 10s old, broker snapshot is 300s old -> valid!
    _seal_for_options([], options_known=True)
    snap_300 = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in snap_300["candidate_decisions"]:
        pr = item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]
        pr["evaluated_at_utc"] = (now + timedelta(seconds=5)).isoformat()
        pr["source_snapshot_id"] = aged_prep["position_sizing_evidence"]["snapshot"]["snapshot_id"]
    snap_file.write_text(json.dumps(snap_300, ensure_ascii=False, indent=2), encoding="utf-8")
    res_300s = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_300s["audit_passed"] is True
    assert res_300s["violation_count"] == 0 and res_300s["auditable_count"] == 2

    # 295s -> 305s (+10s): source quote is 15s old, broker snapshot is 305s old -> production rejects AND audit catches 2/2!
    t_305 = now + timedelta(seconds=10)

    class _FixedNow305(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return t_305

    with monkeypatch.context() as mp:
        mp.setattr(app, "datetime", _FixedNow305)
        assert recover_position_sizing_quotes(
            context=aged_prep, runtime_config=cfg, account="acct_a", run_id=run_id, quotes=real_batch
        ) is aged_prep
    snap_305 = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in snap_305["candidate_decisions"]:
        pr = item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]
        pr["evaluated_at_utc"] = t_305.isoformat()
        pr["source_snapshot_id"] = aged_prep["position_sizing_evidence"]["snapshot"]["snapshot_id"]
    snap_file.write_text(json.dumps(snap_305, ensure_ascii=False, indent=2), encoding="utf-8")
    res_305s = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_305s["audit_passed"] is False
    assert res_305s["violation_count"] == 2 and res_305s["auditable_count"] == 2
    assert res_305s["error_recovery_rate"] == "2/2"
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (xii) Mixed recovery: 0700.HK recovered + 9992.HK 100 shares falsely isolated as unrecovered supplemental_unheld -> 2/2!
    _seal_for_options([], options_known=True)
    mixed_prep = json.loads(orig_prep_bytes.decode("utf-8"))
    mixed_prep["position_snapshot_input"]["rows"].append(_stock_position("9992.HK", 100, currency="HKD"))
    mixed_prep["position_sizing_evidence"]["rejected_quotes"].append(
        {"code": "9992.HK", "currency": "HKD", "reject_reason": "observation_missing", "scope": "supplemental_unheld"}
    )
    mixed_bytes = json.dumps(mixed_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    mixed_sha = sha256_bytes(mixed_bytes)
    (acct_state / f"portfolio_context.{mixed_sha}.json").write_bytes(mixed_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{mixed_sha}.json", "payload_sha256": mixed_sha}),
        encoding="utf-8",
    )
    res_mixed_fake_iso = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_mixed_fake_iso["audit_passed"] is False
    assert res_mixed_fake_iso["violation_count"] == 2 and res_mixed_fake_iso["auditable_count"] == 2
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (xiib) Finding 05 PM stock type aliases: asset_type="hk_stock", type="hk_stock", normalized_type="stock"
    # Real PM ib 9992.HK 100 @80 + 0700.HK recovered @110 -> mutating pm_only_held_direct_unquoted to supplemental_unheld
    # MUST be caught as 2/2 across ALL THREE contract stock type representations!
    for pm_type_fields in (
        {"asset_type": "hk_stock"},
        {"type": "hk_stock"},
        {"normalized_type": "stock"},
    ):
        pm_holding_row = {
            "account": "acct_a",
            "broker": "ib",
            "code": "9992.HK",
            "quantity": "100",
            "currency": "HKD",
            "market_value_cny": "7200",
            **pm_type_fields,
        }
        pm_ev_ib = _pm_evidence(
            accounts=["acct_a"],
            status="complete",
            holdings=[pm_holding_row],
            quotes=[{"code": "9992.HK", "currency": "HKD", "price_native": "80", "price_cny": "72", "source": "pm"}],
            warnings=[],
            freshness={"status": "fresh", "trust_status": "trusted"},
            now=now,
        )
        pm_cfg = _runtime_config(symbols=["0700.HK", "9992.HK"], pm_enabled=True)
        with monkeypatch.context() as mp:
            mp.setattr(app, "read_portfolio_valuation_evidence", lambda **kw: deepcopy(pm_ev_ib))
            pm_ib_prep = prepare_position_sizing_evidence(
                context=ctx, runtime_config=pm_cfg, account="acct_a", fx_observation=_fx_observation(hkd=0.9, now=now),
            )
        assert any(
            r.get("code") == "9992.HK" and r.get("scope") == "pm_only_held_direct_unquoted"
            for r in pm_ib_prep["position_sizing_evidence"]["rejected_quotes"]
        )
        pm_ib_rec = recover_position_sizing_quotes(
            context=pm_ib_prep, runtime_config=pm_cfg, account="acct_a", run_id=run_id, quotes=real_batch,
        )
        assert pm_ib_rec["position_sizing_evidence"]["status"] == "complete"
        ib_decisions: list[dict[str, Any]] = []
        ib_rows = [
            _candidate(
                symbol="0700.HK", contract_symbol="HK.TCH260821P350000", expiration="2026-08-21",
                strike=350.0, spot=400.0, currency="HKD", multiplier=100, net_income_cny=2000.0,
                cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
            ),
            _candidate(
                symbol="0700.HK", contract_symbol="HK.TCH260821P360000", expiration="2026-08-21",
                strike=360.0, spot=400.0, currency="HKD", multiplier=100, net_income_cny=2500.0,
                cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
            ),
        ]
        ib_enriched = enrich_and_filter_sell_put_underwriting(
            df_labeled=pd.DataFrame(ib_rows),
            symbol="0700.HK",
            sell_put_cfg={"strategy": "insurance_underwriting"},
            portfolio_ctx={
                **pm_ib_rec,
                "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []},
            },
            exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.9)),
            decision_sink_fn=ib_decisions.extend,
        )
        assert ib_decisions[0]["normalized_input"]["portfolio_nav_cny"] == 1_106_200.0
        (acct_state / "opening_candidate_snapshot.json").unlink(missing_ok=True)
        seal_opening_candidate_snapshot(
            base=tmp_path,
            run_id=run_id,
            account="acct_a",
            market="HK",
            physical_account={"status": "available", "logical_account": "acct_a", "futu_account_id": "1001", "trd_env": "REAL", "market": "HK", "source": "opend"},
            account_config_sha256="a" * 64,
            strategy_policy_sha256="b" * 64,
            dependencies=_fixture_dependencies(),
            scan_statuses=[{"symbol": "0700.HK", "strategy_mode": "put", "status": "completed", "reason": None, "quote_snapshot_id": None, "quote_receipt_relpath": None}],
            final_candidates={"put": json.loads(ib_enriched.to_json(orient="records"))},
            candidate_evaluations={"put": ib_decisions},
            run_mode={"scan_mode": "standard", "executable": True},
            sealed_at=now.isoformat(),
        )
        tampered_ib_prep = deepcopy(pm_ib_prep)
        for rec in tampered_ib_prep["position_sizing_evidence"]["rejected_quotes"]:
            if rec.get("code") == "9992.HK":
                rec["scope"] = "supplemental_unheld"
        tib_bytes = json.dumps(tampered_ib_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
        tib_sha = sha256_bytes(tib_bytes)
        (acct_state / f"portfolio_context.{tib_sha}.json").write_bytes(tib_bytes)
        prep_manifest_path.write_text(
            json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{tib_sha}.json", "payload_sha256": tib_sha}),
            encoding="utf-8",
        )
        res_pm_alias_fake_iso = _audit_five_archives(
            run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
        )
        assert res_pm_alias_fake_iso["audit_passed"] is False, pm_type_fields
        assert res_pm_alias_fake_iso["violation_count"] == 2 and res_pm_alias_fake_iso["auditable_count"] == 2, pm_type_fields
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (xiii) Residual 05: deleting snapshot_id or receipt_relpath from proof.source_receipts -> 2/2!
    for drop_field in ("snapshot_id", "receipt_relpath"):
        _seal_for_options([], options_known=True)
        bad_ref_snap = json.loads(snap_file.read_text(encoding="utf-8"))
        for item in bad_ref_snap["candidate_decisions"]:
            item["opening_decision"]["normalized_input"]["position_sizing_quote_recovery"]["source_receipts"]["0700.HK"].pop(
                drop_field, None
            )
        snap_file.write_text(json.dumps(bad_ref_snap, ensure_ascii=False, indent=2), encoding="utf-8")
        res_bad_ref = _audit_five_archives(
            run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
        )
        assert res_bad_ref["audit_passed"] is False
        assert res_bad_ref["violation_count"] == 2 and res_bad_ref["auditable_count"] == 2

    # (xiv) Residual 05: trusted option archive containing empty row without account degrades to options_known=False -> 2/2!
    _seal_for_options([], options_known=True)
    empty_row_opt_body = json.dumps(
        {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": [{}]}
    ).encode("utf-8")
    (acct_state / "option_positions_context.json").write_bytes(empty_row_opt_body)
    (acct_state / "prepared_option_positions_context.json").write_text(
        json.dumps(
            {
                "payload_relpath": "option_positions_context.json",
                "payload_sha256": sha256_bytes(empty_row_opt_body),
                "run_id": run_id,
                "account": "acct_a",
            }
        ),
        encoding="utf-8",
    )
    res_empty_opt_row = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_empty_opt_row["audit_passed"] is False
    assert res_empty_opt_row["violation_count"] == 2 and res_empty_opt_row["auditable_count"] == 2

    # (xv) Finding 09 Scenario 1: Real PM partial + stale 0700.HK -> recovery rejected -> real underwriting & seal
    # with 2 accepted decisions (all sizing/NAV None) + accurate Brief -> 0/0 N/A and audit_passed=True!
    _seal_for_options([], options_known=True)
    pm_partial_ctx = {**pm_partial_prep, "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}}
    pm_decisions: list[dict[str, Any]] = []
    pm_rows = [
        _candidate(
            symbol="0700.HK", contract_symbol="HK.TCH260821P350000", expiration="2026-08-21",
            strike=350.0, spot=400.0, currency="HKD", multiplier=100, net_income_cny=2000.0,
            cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
        ),
        _candidate(
            symbol="0700.HK", contract_symbol="HK.TCH260821P360000", expiration="2026-08-21",
            strike=360.0, spot=400.0, currency="HKD", multiplier=100, net_income_cny=2500.0,
            cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
        ),
    ]
    pm_enriched = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame(pm_rows),
        symbol="0700.HK",
        sell_put_cfg={"strategy": "insurance_underwriting"},
        portfolio_ctx=pm_partial_ctx,
        exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.9)),
        decision_sink_fn=pm_decisions.extend,
    )
    assert len(pm_decisions) == 2 and len(pm_enriched) == 2
    (acct_state / "opening_candidate_snapshot.json").unlink(missing_ok=True)
    seal_opening_candidate_snapshot(
        base=tmp_path,
        run_id=run_id,
        account="acct_a",
        market="HK",
        physical_account={"status": "available", "logical_account": "acct_a", "futu_account_id": "1001", "trd_env": "REAL", "market": "HK", "source": "opend"},
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[{"symbol": "0700.HK", "strategy_mode": "put", "status": "completed", "reason": None, "quote_snapshot_id": None, "quote_receipt_relpath": None}],
        final_candidates={"put": json.loads(pm_enriched.to_json(orient="records"))},
        candidate_evaluations={"put": pm_decisions},
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at=now.isoformat(),
    )
    sealed_pm = json.loads(snap_file.read_text(encoding="utf-8"))
    assert len(sealed_pm["candidate_decisions"]) == 2
    assert all(item["opening_decision"]["accepted"] is True for item in sealed_pm["candidate_decisions"])
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{pm_p_sha}.json", "payload_sha256": pm_p_sha}),
        encoding="utf-8",
    )
    pm_brief = _sample_brief(
        sell_put=[
            _brief_candidate(
                symbol="0700.HK", contract_symbol="HK.TCH260821P350000",
                sizing_current=None, sizing_existing=None, sizing_after=None,
                nav_cur=None, nav_ex=None, nav_after=None,
            )
        ]
    )
    pm_brief["run_id"] = run_id
    res_pm_fail_closed_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=pm_brief
    )
    assert res_pm_fail_closed_brief["audit_passed"] is True
    assert res_pm_fail_closed_brief["violation_count"] == 0
    assert res_pm_fail_closed_brief["auditable_count"] == 0
    assert res_pm_fail_closed_brief["unverifiable_count"] == 0
    assert res_pm_fail_closed_brief["error_recovery_rate"] == "N/A (0/0)"
    # Tampering Brief metric on a fail-closed non-event candidate still fails audit via brief_metric_mismatches!
    tampered_pm_brief = deepcopy(pm_brief)
    tampered_pm_brief["candidate_index"][0]["representative"]["metrics"]["symbol_concentration_current"] = 0.5
    res_pm_bad_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=tampered_pm_brief
    )
    assert res_pm_bad_brief["audit_passed"] is False and len(res_pm_bad_brief["brief_metric_mismatches"]) == 1

    # (xvi) Finding 09 Scenario 2: PM partial prepared archive + 2 illegally released decisions + accurate Brief -> 2/2 (NOT 3/2)!
    _seal_for_options([], options_known=True)
    res_pm_illegal_with_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_pm_illegal_with_brief["audit_passed"] is False
    assert res_pm_illegal_with_brief["violation_count"] == 2
    assert res_pm_illegal_with_brief["auditable_count"] == 2
    assert res_pm_illegal_with_brief["error_recovery_rate"] == "2/2"
    assert res_pm_illegal_with_brief["brief_identity_errors"] == []
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # (xvii) Finding 09 Scenario 3: Normal recovery + missing manifest + accurate same-run Brief -> 2 unverifiable, 0 violations!
    _seal_for_options([], options_known=True)
    res_no_manifest_with_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=None, brief_payload=brief_5th
    )
    assert res_no_manifest_with_brief["audit_passed"] is False
    assert res_no_manifest_with_brief["unverifiable_count"] == 2
    assert res_no_manifest_with_brief["auditable_count"] == 0
    assert res_no_manifest_with_brief["violation_count"] == 0
    assert res_no_manifest_with_brief["brief_identity_errors"] == []

    # (xviii) Finding 09 Scenario 4: Rejected candidate (accepted=False) masquerading as Brief representative -> caught!
    _seal_for_options([], options_known=True)
    rej_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    for item in rej_snap["candidate_decisions"]:
        item["opening_decision"]["accepted"] = False
    snap_file.write_text(json.dumps(rej_snap, ensure_ascii=False, indent=2), encoding="utf-8")
    res_rejected_brief_rep = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=brief_5th
    )
    assert res_rejected_brief_rep["audit_passed"] is False
    assert res_rejected_brief_rep["brief_identity_errors"] == [("0700.HK", "HK.TCH260821P350000")]

    # (xix) Finding 09 Scenario 5: Native complete baseline (no recovery/isolation event) + accurate Brief -> 0/0 N/A & audit_passed=True!
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=110.0, age_seconds=5, now_utc=now)},
    )
    native_complete_prep = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=0.9, now=now),
    )
    assert native_complete_prep["position_sizing_evidence"]["status"] == "complete"
    nc_bytes = json.dumps(native_complete_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    nc_sha = sha256_bytes(nc_bytes)
    (acct_state / f"portfolio_context.{nc_sha}.json").write_bytes(nc_bytes)
    prep_manifest_path.write_text(
        json.dumps({**prep_manifest_payload, "portfolio_context_relpath": f"portfolio_context.{nc_sha}.json", "payload_sha256": nc_sha}),
        encoding="utf-8",
    )
    nc_decisions: list[dict[str, Any]] = []
    nc_enriched = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame(pm_rows),
        symbol="0700.HK",
        sell_put_cfg={"strategy": "insurance_underwriting"},
        portfolio_ctx={**native_complete_prep, "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}},
        exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.9)),
        decision_sink_fn=nc_decisions.extend,
    )
    (acct_state / "opening_candidate_snapshot.json").unlink(missing_ok=True)
    seal_opening_candidate_snapshot(
        base=tmp_path,
        run_id=run_id,
        account="acct_a",
        market="HK",
        physical_account={"status": "available", "logical_account": "acct_a", "futu_account_id": "1001", "trd_env": "REAL", "market": "HK", "source": "opend"},
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=_fixture_dependencies(),
        scan_statuses=[{"symbol": "0700.HK", "strategy_mode": "put", "status": "completed", "reason": None, "quote_snapshot_id": None, "quote_receipt_relpath": None}],
        final_candidates={"put": json.loads(nc_enriched.to_json(orient="records"))},
        candidate_evaluations={"put": nc_decisions},
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at=now.isoformat(),
    )
    nc_brief = _sample_brief(
        sell_put=[
            _brief_candidate(
                symbol="0700.HK", contract_symbol="HK.TCH260821P350000",
                sizing_current=nc_decisions[0]["normalized_input"]["symbol_concentration_current"],
                sizing_existing=nc_decisions[0]["normalized_input"]["symbol_concentration_after_existing_assignments"],
                sizing_after=nc_decisions[0]["normalized_input"]["symbol_concentration_after"],
                nav_cur=nc_decisions[0]["normalized_input"]["portfolio_nav_cny"],
                nav_ex=nc_decisions[0]["normalized_input"]["portfolio_nav_after_existing_assignments_cny"],
                nav_after=nc_decisions[0]["normalized_input"]["portfolio_nav_after_candidate_assignment_cny"],
            )
        ]
    )
    nc_brief["run_id"] = run_id
    res_native_complete_brief = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path, brief_payload=nc_brief
    )
    assert res_native_complete_brief["audit_passed"] is True
    assert res_native_complete_brief["violation_count"] == 0
    assert res_native_complete_brief["auditable_count"] == 0
    assert res_native_complete_brief["error_recovery_rate"] == "N/A (0/0)"
    prep_manifest_path.write_text(orig_prep_manifest_text, encoding="utf-8")

    # 4h: Missing option archive, tampered option SHA, or missing required_data manifest -> unverifiable_count > 0
    _seal_for_options([], options_known=True)
    res_no_manifest = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=None
    )
    assert res_no_manifest["unverifiable_count"] == 2
    assert res_no_manifest["auditable_count"] == 0
    assert res_no_manifest["error_recovery_rate"] == "N/A (0/0)"

    (acct_state / "option_positions_context.json").write_text('{"tampered": true}', encoding="utf-8")
    res_bad_opt_sha = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_bad_opt_sha["unverifiable_count"] == 2
    assert res_bad_opt_sha["error_recovery_rate"] == "N/A (0/0)"

    (acct_state / "prepared_option_positions_context.json").unlink()
    res_no_opt_archive = _audit_five_archives(
        run_dir=run_dir, account="acct_a", required_data_root=req_root, manifest_path=manifest_path
    )
    assert res_no_opt_archive["unverifiable_count"] == 2
    assert res_no_opt_archive["error_recovery_rate"] == "N/A (0/0)"


# =============================================================================
# 5. Cross-Zero v3 (CE-6b, AC-10c) & Cross-Currency Missing FX (CE-6a, AC-10b)
# =============================================================================


@pytest.mark.parametrize(
    ("cash", "existing_call_strike", "cand_strike", "exp_navs", "exp_ratios"),
    [
        (-3100, None, 12.0, (-100.0, -100.0, 150.0), (None, None, round(2000.0 / 150.0, 6))),
        (-2900, 8.0, 12.0, (100.0, -100.0, 150.0), (30.0, None, round(1000.0 / 150.0, 6))),
        (-2900, None, 8.0, (100.0, 100.0, -50.0), (30.0, 30.0, None)),
        (-3000, None, 12.0, (0.0, 0.0, 250.0), (None, None, round(2000.0 / 250.0, 6))),
    ],
)
def test_ce6b_cross_zero_v3_domain_and_renderer(
    cash: int,
    existing_call_strike: float | None,
    cand_strike: float,
    exp_navs: tuple[float, float, float],
    exp_ratios: tuple[float | None, float | None, float | None],
) -> None:
    """CE-6b & AC-10c: each scenario checks own NAV > 0 independently; renderer shows non-positive NAV reason."""
    now = datetime.now(timezone.utc).isoformat()
    ev = {
        "schema_version": "portfolio.valuation_evidence.v1",
        "success": True,
        "status": "complete",
        "freshness": {"status": "fresh", "trust_status": "trusted", "observed_at_utc": now, "dataset_ids": [], "reason_codes": []},
        "retrieved_at_utc": now,
        "scope": {"accounts": ["acct_a"], "reporting_currency": "CNY"},
        "snapshot": {"snapshot_id": "snap-cz", "observed_at": now},
        "fx_rates_to_cny": {"HKDCNY": "1"},
        "direct_broker_bindings": {
            "acct_a": {
                "broker_id": "futu",
                "logical_account": "acct_a",
                "status": "available",
                "broker_account_id": "1001",
                "trd_env": "REAL",
                "market": "hk",
            }
        },
        "holdings": [
            {"account": "acct_a", "broker": "富途", "code": "CNY-CASH", "asset_type": "cash", "currency": "CNY", "quantity": str(cash), "market_value_cny": str(cash)},
            {"account": "acct_a", "broker": "富途", "code": "0700.HK", "asset_type": "stock", "currency": "HKD", "quantity": "300", "market_value_cny": "3000"},
        ],
        "quotes": [
            {"code": "0700.HK", "currency": "HKD", "price_native": "10", "price_cny": "10", "exchange_rate_to_cny": "1", "source": "futu_opend_market_snapshot", "observed_at": now}
        ],
        "warnings": [],
    }
    opts = (
        [_short_option(symbol="0700.HK", option_type="call", strike=existing_call_strike)]
        if existing_call_strike is not None
        else []
    )
    res = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="call",
        strike=cand_strike,
        multiplier=100,
        currency="HKD",
        net_income_cny=50.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=opts,
        options_known=True,
    )
    assert (
        res["portfolio_nav_cny"],
        res["portfolio_nav_after_existing_assignments_cny"],
        res["portfolio_nav_after_candidate_assignment_cny"],
    ) == pytest.approx(exp_navs)
    for key, expected in zip(SIZING_KEYS, exp_ratios):
        if expected is None:
            assert res[key] is None
        else:
            assert res[key] == pytest.approx(expected, abs=1e-6)

    # All_Three_Avail_Rate intersection must be 0 even when After_Avail_Rate is 1 (cross-zero)
    all_three = all(res[k] is not None for k in SIZING_KEYS)
    assert all_three is False

    # Renderer must explain non-positive NAV even when concentration_unavailable_reason is None!
    cand = _brief_candidate(
        symbol="0700.HK",
        contract_symbol="HK.TCH260821C012000",
        option_type="call",
        strike=cand_strike,
        sizing_current=res["symbol_concentration_current"],
        sizing_existing=res["symbol_concentration_after_existing_assignments"],
        sizing_after=res["symbol_concentration_after"],
        nav_cur=res["portfolio_nav_cny"],
        nav_ex=res["portfolio_nav_after_existing_assignments_cny"],
        nav_after=res["portfolio_nav_after_candidate_assignment_cny"],
        reason=res["concentration_unavailable_reason"],
    )
    brief = _sample_brief(covered_call=[cand])
    rendered = select_daily_brief_notification(brief, delivery_kind="fixed_report")
    assert "对应情景净资产非正，占比不适用" in rendered["text"]
    assert "非富途" not in rendered["text"]


def test_ce6a_cross_currency_negative_cash_missing_fx_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """CE-6a & AC-10b: CNY +500k, USD -10k, USDCNY missing -> all 3 None, renderer shows FX unavailable."""
    now = datetime.now(timezone.utc)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=10, now_utc=now)},
    )
    cfg = _runtime_config(symbols=["0700.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 500_000.0, "USD": -10_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
    )
    fx_no_usd = _fx_observation(hkd=0.9, usd=None, now=now)
    ctx["exchange_rates"] = fx_no_usd
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=fx_no_usd
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    sizing = project_candidate_position_sizing(
        account="acct_a",
        symbol="0700.HK",
        option_type="put",
        strike=90.0,
        multiplier=100,
        currency="HKD",
        net_income_cny=500.0,
        broker="富途",
        portfolio_evidence=ev,
        option_positions=[],
        options_known=True,
    )
    assert [sizing[k] for k in SIZING_KEYS] == [None, None, None]

    cand = _brief_candidate(reason=sizing["concentration_unavailable_reason"])
    rendered = select_daily_brief_notification(_sample_brief(sell_put=[cand]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n汇率数据暂不可用。" in rendered["text"]


# =============================================================================
# 6. Hard Caps & concentration_first Ranking Equivalence (CE-7b, AC-11c)
# =============================================================================


def test_ce7b_recovered_matches_native_complete_for_caps_and_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    """B1 recovered input produces identical cap pass/reject & concentration_first ranking as native complete."""
    now = datetime.now(timezone.utc)
    # Prepare native complete context (0700.HK=100, 1000 shares=100k, cash=900k => NAV=1,000,000)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=5, now_utc=now)},
    )
    cfg = _runtime_config(symbols=["0700.HK"])
    base_ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 900_000.0},
        stock_positions=[_stock_position("0700.HK", 1000, currency="HKD")],
        observed_at=now,
    )
    native_ctx = prepare_position_sizing_evidence(
        context=base_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0)
    )

    # Prepare stale then recover to exact same 100.0
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=95.0, age_seconds=450, now_utc=now)},
    )
    stale_ctx = prepare_position_sizing_evidence(
        context=base_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0)
    )
    batch = _quote_batch(
        run_id="run-cap",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 100.0, "age_seconds": 5}},
        now=now,
    )
    recovered_ctx = recover_position_sizing_quotes(
        context=stale_ctx, runtime_config=cfg, account="acct_a", run_id="run-cap", quotes=batch
    )

    # Candidate A: multiplier=900 => after conc ~ 19% (<= 20% cap -> PASS)
    # Candidate B: multiplier=1200 => after conc ~ 22% (> 20% cap -> REJECT risk_symbol_concentration_cap)
    rows = [
        _candidate(
            symbol="0700.HK",
            contract_symbol="HK.TCH260821P090000",
            expiration="2026-08-21",
            strike=90.0,
            spot=100.0,
            currency="HKD",
            multiplier=900,
            net_income_cny=1000.0,
            cash_free_cny=900_000.0,
            cash_free_total_cny=900_000.0,
            **_earnings_evidence(),
        ),
        _candidate(
            symbol="0700.HK",
            contract_symbol="HK.TCH260821P095000",
            expiration="2026-08-21",
            strike=95.0,
            spot=100.0,
            currency="HKD",
            multiplier=1200,
            net_income_cny=1200.0,
            cash_free_cny=900_000.0,
            cash_free_total_cny=900_000.0,
            **_earnings_evidence(),
        ),
    ]
    sell_put_cfg = {
        "strategy": "insurance_underwriting",
        "max_symbol_concentration_after": 0.20,
        "max_total_short_put_concentration_after": 0.35,
    }
    converter = CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=1.0))

    trusted_opts = {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}
    d_native, d_rec, d_stale = [], [], []
    e_native = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame(rows),
        symbol="0700.HK",
        sell_put_cfg=sell_put_cfg,
        portfolio_ctx={**native_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter,
        decision_sink_fn=d_native.extend,
    )
    e_rec = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame(rows),
        symbol="0700.HK",
        sell_put_cfg=sell_put_cfg,
        portfolio_ctx={**recovered_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter,
        decision_sink_fn=d_rec.extend,
    )
    e_stale = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame(rows),
        symbol="0700.HK",
        sell_put_cfg=sell_put_cfg,
        portfolio_ctx={**stale_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter,
        decision_sink_fn=d_stale.extend,
    )

    assert list(e_native["contract_symbol"]) == ["HK.TCH260821P090000"]
    assert list(e_rec["contract_symbol"]) == list(e_native["contract_symbol"])
    assert [d["opening_decision"]["accepted"] for d in d_rec] == [d["opening_decision"]["accepted"] for d in d_native]
    assert [[r["reason"] for r in d["opening_decision"]["rejects"]] for d in d_rec] == [
        [r["reason"] for r in d["opening_decision"]["rejects"]] for d in d_native
    ]
    assert any("risk_symbol_concentration_cap" in [r["reason"] for r in d["opening_decision"]["rejects"]] for d in d_rec)
    assert len(e_stale) == 0
    assert all(
        "risk_concentration_evidence_unavailable" in [r["reason"] for r in d["opening_decision"]["rejects"]]
        for d in d_stale
    )


# =============================================================================
# 7. B3 Copy, Dedup, 202-Char Tight Budget, Dual Projections & Legacy Compat
# =============================================================================


def test_b3_user_approved_pm_two_line_copy_dedup_and_suffix_gating() -> None:
    """CE-1 & CE-2: exact 2-line notice once across CSP+CC, suffix ONLY when PM-sole & capacity valid, no TypeError."""
    pm_reason = "PM non-Futu valuation evidence is partial;DEMO_US: 价格获取异常: TypeError;DEMO_US:quote_missing"
    c1 = _brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", contracts_available=3, reason=pm_reason)
    c2 = _brief_candidate(symbol="9988.HK", contract_symbol="HK.ALB260821C090000", option_type="call", strike=90.0, contracts_available=2, reason=pm_reason)
    brief = _sample_brief(sell_put=[c1], covered_call=[c2])

    notif = select_daily_brief_notification(brief, delivery_kind="fixed_report")
    expected_two_lines = "Position Sizing · 暂不可用\n非富途持仓估值暂不完整，不影响开仓可用手数。"
    assert notif["text"].count(expected_two_lines) == 1
    assert "\n\n".join(str(b) for b in notif["markdown_blocks"]).count(expected_two_lines) == 1
    assert "TypeError" not in notif["text"]
    assert "（" not in expected_two_lines and "(" not in expected_two_lines

    # Also verify render_full_brief and render_query_brief emit exact 2-line notice once
    full_md = render_full_brief(brief)
    query_md = render_query_brief(brief)
    assert full_md.count(expected_two_lines) == 1
    assert query_md.count(expected_two_lines) == 1

    # When capacity is unavailable on any affected candidate -> MUST NOT append "不影响开仓可用手数"
    c_no_cap = _brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", contracts_available=None, reason=pm_reason)
    notif_no_cap = select_daily_brief_notification(_sample_brief(sell_put=[c_no_cap]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n非富途持仓估值暂不完整。" in notif_no_cap["text"]
    assert "不影响开仓可用手数" not in notif_no_cap["text"]

    # CE-2: PM non_futu source inventory is invalid
    c_inv = _brief_candidate(reason="PM non_futu source inventory is invalid", contracts_available=4)
    notif_inv = select_daily_brief_notification(_sample_brief(sell_put=[c_inv]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n非富途持仓估值暂不完整，不影响开仓可用手数。" in notif_inv["text"]
    assert "inventory" not in notif_inv["text"]

    # Multi-cause (PM partial + cash FX missing) -> neutral fallback, NO capacity guarantee
    c_multi = _brief_candidate(reason="PM non-Futu valuation evidence is partial;cash_fx_evidence_missing", contracts_available=4)
    notif_multi = select_daily_brief_notification(_sample_brief(sell_put=[c_multi]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n部分估值数据暂不完整。" in notif_multi["text"]
    assert "不影响开仓可用手数" not in notif_multi["text"]


def test_b3_candidate_specific_reasons_multiline_and_legacy_compat() -> None:
    """AC-06/07/11a/11d: keep computable ratios, distinguish option pending vs terminal baseline vs neutral fallback."""
    c_pending = _brief_candidate(
        symbol="0700.HK",
        contract_symbol="HK.TCH260821P350000",
        sizing_current=0.12,
        nav_cur=1_000_000.0,
        reason="0700.HK:option_close_settlement_pending\nextra line",
    )
    c_terminal = _brief_candidate(
        symbol="9988.HK",
        contract_symbol="HK.ALB260821P080000",
        sizing_current=0.08,
        nav_cur=1_000_000.0,
        reason="acct_a/ib:terminal_baseline_missing",
    )
    c_prem = _brief_candidate(
        symbol="3690.HK",
        contract_symbol="HK.MTW260821P110000",
        sizing_current=0.05,
        sizing_existing=0.05,
        nav_cur=1_000_000.0,
        nav_ex=1_000_000.0,
        reason="candidate_net_premium_missing",
    )
    c_inputs = _brief_candidate(
        symbol="1810.HK",
        contract_symbol="HK.XMI260821P018000",
        sizing_current=0.0,
        sizing_existing=0.0,
        nav_cur=1_000_000.0,
        nav_ex=1_000_000.0,
        reason="assignment_inputs_missing",
    )
    brief = _sample_brief(sell_put=[c_pending, c_terminal], covered_call=[c_prem, c_inputs])
    notif = select_daily_brief_notification(brief, delivery_kind="fixed_report", limits={"sell_put": 5, "covered_call": 5})
    txt = notif["text"]
    assert "暂缺原因：该标的存量期权待结算或状态待核实。" in txt
    assert "暂缺原因：该券商终局资产基线暂缺。" in txt
    assert "暂缺原因：该候选净权利金暂缺。" in txt
    assert "暂缺原因：指派测算要素暂缺。" in txt
    assert "extra line" not in txt
    assert "12.0%" in txt  # current ratio preserved

    # Legacy no-basis (existing_puts) & no-reason snapshot renders cleanly without crashing or fabricating reason
    c_legacy = _brief_candidate(basis=None, legacy_existing_puts=0.10, sizing_current=0.10, sizing_after=None, reason=None)
    legacy_notif = select_daily_brief_notification(_sample_brief(sell_put=[c_legacy]), delivery_kind="fixed_report")
    assert "暂不可用" in legacy_notif["text"]
    assert "暂缺原因" not in legacy_notif["text"]

    # AC-11d: sizing_evidence_read_failed
    c_read_fail = _brief_candidate(reason="sizing_evidence_read_failed\nTraceback: internal")
    fail_notif = select_daily_brief_notification(_sample_brief(sell_put=[c_read_fail]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n账户现金或持仓基线暂不可用。" in fail_notif["text"]
    assert "Traceback" not in fail_notif["text"]

    # diff_daily_decision_briefs unchanged: renderer does not mutate brief or add persisted schema fields
    assert set(_sample_brief(sell_put=[c_pending]).keys()) == set(brief.keys())


def test_ce7a_tight_202_char_budget_zero_omission_and_subset_parity() -> None:
    """CE-7a & AC-11b: 202-char tight budget silently omits optional sizing explanation with ZERO extra omission."""
    # Exact 202-char baseline: two 100-char removable candidate cards + 2-char "\n\n" separator = 202 chars
    gap = {
        "scope": "account",
        "code": "pm_non_futu",
        "text": "非富途持仓估值暂不完整",
        "pm_only_with_capacity": True,
    }
    card1 = _Block("A" * 100, "candidate", rank=0, removable=True, identities=("sell_put:0700.HK:c1",), sizing_gap=gap, sizing_family="sell_put")
    card2 = _Block("B" * 100, "candidate", rank=1, removable=True, identities=("sell_put:9988.HK:c2",), sizing_gap=gap, sizing_family="sell_put")
    kept, removed, hard = _fit_blocks([card1, card2], 202)
    assert not hard and not removed and len(kept) == 2

    # Attaching optional explanation exceeds 202 chars -> MUST return exact baseline kept with ZERO extra omission!
    final_tight = _attach_optional_sizing_explanations(kept, max_chars=202)
    assert final_tight == kept
    assert all(b.tier != "omission" for b in final_tight)

    # Block-count limit via fits callback -> also silently reverts to exact baseline
    final_block_cap = _attach_optional_sizing_explanations(kept, max_chars=2000, fits=lambda rows: len(rows) <= 2)
    assert final_block_cap == kept

    # When budget suffices, notice attaches cleanly without touching card identities
    final_room = _attach_optional_sizing_explanations(kept, max_chars=400)
    assert len(final_room) == 3
    assert final_room[0] == "Position Sizing · 暂不可用\n非富途持仓估值暂不完整，不影响开仓可用手数。"
    assert [b.identities for b in final_room[1:]] == [card1.identities, card2.identities]

    # End-to-end select_daily_brief_notification: candidate_alert subset (only card #2 visible, budget ample)
    pm_reason = "PM non-Futu valuation evidence is partial"
    c1 = _brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", reason=pm_reason)
    c2 = _brief_candidate(symbol="9988.HK", contract_symbol="HK.ALB260821P080000", reason=pm_reason)
    brief = _sample_brief(sell_put=[c1, c2])
    alert = select_daily_brief_notification(
        brief,
        delivery_kind="candidate_alert",
        candidate_identities=["sell_put:9988.HK:HK.ALB260821P080000"],
    )
    assert "Position Sizing · 暂不可用\n非富途持仓估值暂不完整，不影响开仓可用手数。" in alert["text"]
    assert "9988.HK" in alert["text"]
    assert "0700.HK" not in alert["text"]

    # When tight fits limit leaves exact baseline cards only -> explanation dropped silently, display_evidence identical!
    baseline_only = select_daily_brief_notification(
        _sample_brief(sell_put=[_brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", sizing_current=0.1, sizing_existing=0.1, sizing_after=0.15)]),
        delivery_kind="fixed_report",
    )
    baseline_block_count = len(baseline_only["markdown_blocks"])
    tight_with_gap = select_daily_brief_notification(
        _sample_brief(sell_put=[c1]),
        delivery_kind="fixed_report",
        fits=lambda rows, _text: len(rows) <= baseline_block_count,
    )
    assert "Position Sizing · 暂不可用" not in tight_with_gap["text"]
    assert all(b.tier != "omission" for b in tight_with_gap["markdown_blocks"])
    assert tight_with_gap["display_evidence"] == [{"identity": "sell_put:0700.HK:HK.TCH260821P350000", "state": "expanded"}]


# =============================================================================
# 8. Review-Driven Adversarial Regressions (Findings 01–07 & Residual Risks)
# =============================================================================


@pytest.mark.parametrize("holding_kind", ["direct_held", "pm_only_direct_success"])
@pytest.mark.parametrize("wait_sec,expect_complete", [(5, True), (10, False)])
def test_finding01_native_complete_held_quote_aged_past_300s_degrades_fail_closed(
    monkeypatch: pytest.MonkeyPatch, holding_kind: str, wait_sec: int, expect_complete: bool
) -> None:
    """Finding 01: Native-complete account whose direct-held or pm-only direct-success quote ages 295s->305s must degrade."""
    t_prep = datetime(2026, 7, 17, 5, 2, 0, tzinfo=timezone.utc)
    t_rec = t_prep + timedelta(seconds=wait_sec)  # 295+5=300s (valid) vs 295+10=305s (stale!)

    class _Clock(datetime):
        current = t_prep

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    from src.application import portfolio_context_service

    monkeypatch.setattr(app, "datetime", _Clock)
    monkeypatch.setattr(portfolio_context_service, "datetime", _Clock)
    monkeypatch.setattr("src.infrastructure.exchange_rates._utc_now", lambda: _Clock.current)

    obs_map = {
        "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=295, now_utc=t_prep),
        "HK.00941": _make_obs("HK.00941", market="HK", price=50.0, age_seconds=295, now_utc=t_prep),
    }
    _patch_real_adapter(monkeypatch, obs_by_provider_code=obs_map)

    if holding_kind == "direct_held":
        cfg = _runtime_config(symbols=["0700.HK", "0941.HK"], pm_enabled=False)
        stocks = [_stock_position("0700.HK", 100, currency="HKD")]
    else:
        cfg = _runtime_config(symbols=["0700.HK", "0941.HK"], pm_enabled=True)
        stocks = []
        pm_payload = _pm_evidence(
            accounts=["acct_a"],
            holdings=[
                {
                    "account": "acct_a",
                    "broker": "ib",
                    "code": "0700.HK",
                    "asset_type": "hk_stock",
                    "currency": "HKD",
                    "quantity": "100",
                    "market_value_cny": "10000",
                }
            ],
            quotes=[
                {
                    "code": "0700.HK",
                    "currency": "HKD",
                    "price_native": "100",
                    "price_cny": "100",
                    "exchange_rate_to_cny": "1",
                    "source": "pm_non_futu_cache",
                    "observed_at": t_prep.isoformat(),
                }
            ],
            now=t_prep,
        )
        monkeypatch.setattr(app, "read_portfolio_valuation_evidence", lambda **kw: pm_payload)

    ctx = _futu_context(account="acct_a", cash_by_currency={"CNY": 1_000_000.0}, stock_positions=stocks, observed_at=t_prep)
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=t_prep)
    )
    assert prepared["position_sizing_evidence"]["status"] == "complete"

    _Clock.current = t_rec
    batch = _quote_batch(run_id="run-f01", symbols={}, now=t_rec)
    before = deepcopy(prepared)
    result = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-f01", quotes=batch
    )
    assert prepared == before  # original never mutated
    ev = result["position_sizing_evidence"]
    s_0700 = project_candidate_position_sizing(
        account="acct_a", symbol="0700.HK", option_type="put", strike=90.0, multiplier=100,
        currency="HKD", net_income_cny=100.0, broker="富途", portfolio_evidence=ev, option_positions=[], options_known=True,
    )
    s_0941 = project_candidate_position_sizing(
        account="acct_a", symbol="0941.HK", option_type="put", strike=45.0, multiplier=100,
        currency="HKD", net_income_cny=100.0, broker="富途", portfolio_evidence=ev, option_positions=[], options_known=True,
    )
    if expect_complete:
        assert ev["status"] == "complete"
        assert s_0700["portfolio_nav_cny"] == pytest.approx(1_010_000.0)
        assert s_0941["symbol_concentration_after"] is not None
    else:
        assert result is not prepared
        assert ev["status"] == "partial"
        assert "quote_recovery" not in ev
        assert s_0700["portfolio_nav_cny"] is None
        assert [s_0700[k] for k in SIZING_KEYS] == [None, None, None]
        assert [s_0941[k] for k in SIZING_KEYS] == [None, None, None]
        # Hard concentration cap must reject as evidence unavailable
        decisions: list[dict[str, Any]] = []
        enriched = enrich_and_filter_sell_put_underwriting(
            df_labeled=pd.DataFrame([
                _candidate(
                    symbol="0700.HK", contract_symbol="HK.TCH260821P090000", expiration="2026-08-21",
                    strike=90.0, spot=100.0, currency="HKD", multiplier=100, net_income_cny=1000.0,
                    cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
                )
            ]),
            symbol="0700.HK",
            sell_put_cfg={"strategy": "insurance_underwriting", "max_symbol_concentration_after": 0.20},
            portfolio_ctx={**result, "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}},
            exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=1.0)),
            decision_sink_fn=decisions.extend,
        )
        assert len(enriched) == 0
        assert "risk_concentration_evidence_unavailable" in [r["reason"] for r in decisions[0]["opening_decision"]["rejects"]]


@pytest.mark.parametrize(
    ("snapshot_behavior", "market_state_behavior", "expect_recover"),
    [
        ("empty_ok", "timeout", False),       # get_snapshot succeeded empty, get_market_state timed out -> MUST NOT recover!
        ("timeout", "ok", True),              # get_snapshot timed out (max_attempts), get_market_state ok -> RECOVERS!
        ("non_retryable", "ok", False),       # non-retryable snapshot failure -> MUST NOT recover!
    ],
)
def test_finding02_real_opend_fetch_diagnostics_bind_endpoint_and_symbol(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    snapshot_behavior: str,
    market_state_behavior: str,
    expect_recover: bool,
) -> None:
    """Finding 02: Run real get_underlier_observations_opend swapping get_snapshot vs get_market_state failures."""
    from src.application import opend_market_snapshot_fetching as omf

    now = datetime.now(timezone.utc).replace(microsecond=0)

    class _FakeTransportGateway:
        def close(self) -> None:
            return None

        def get_snapshot(self, codes, **_kw):
            if snapshot_behavior == "empty_ok":
                return []
            if snapshot_behavior == "timeout":
                raise TimeoutError("snapshot timeout")
            raise ValueError("bad symbol request")

        def get_market_state(self, codes, **_kw):
            if market_state_behavior == "timeout":
                raise TimeoutError("market_state timeout")
            return [{"code": c, "market_state": "MORNING"} for c in codes]

    # Skip real sleep & rate limit wait while executing real retry + diagnostic tagging logic
    orig_get_obs = omf.get_underlier_observations_opend
    monkeypatch.setattr(
        "src.application.opend_market_snapshot_fetching.get_underlier_observations_opend",
        lambda gw, codes, **kw: orig_get_obs(gw, codes, rate_limited_call=lambda *, call, **_: call(), **kw),
    )
    monkeypatch.setattr("src.infrastructure.futu_gateway.time.sleep", lambda _s: None)
    monkeypatch.setattr("src.infrastructure.futu_gateway.build_ready_futu_quote_gateway", lambda **kw: _FakeTransportGateway())
    monkeypatch.setattr(app, "repo_base", lambda: tmp_path)

    cfg = _runtime_config(symbols=["0700.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
        observed_at=now,
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    assert len(ev["rejected_quotes"]) == 1

    batch = _quote_batch(
        run_id="run-f02",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 400.0, "age_seconds": 5}},
        now=now,
    )
    recovered = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-f02", quotes=batch
    )
    if expect_recover:
        assert recovered is not prepared
        assert recovered["position_sizing_evidence"]["status"] == "complete"
    else:
        assert recovered is prepared
        assert recovered["position_sizing_evidence"]["status"] == "partial"

    # Also verify mismatched symbol, missing provider_code, wrong provider_code, and conflicting stop_reasons are rejected
    for bad_diag_case in (
        {"fetch_diagnostics": [{"endpoint": "get_snapshot", "symbol": "HK.09988", "stop_reason": "time_budget"}]},
        {"provider_code": None, "fetch_diagnostics": [{"endpoint": "get_snapshot", "symbol": "HK.09988", "stop_reason": "time_budget"}]},
        {"provider_code": "HK.09988", "fetch_diagnostics": [{"endpoint": "get_snapshot", "symbol": "HK.09988", "stop_reason": "time_budget"}]},
        {
            "fetch_diagnostics": [
                {"endpoint": "get_snapshot", "symbol": "HK.00700", "stop_reason": "success"},
                {"endpoint": "get_snapshot", "symbol": "HK.00700", "stop_reason": "time_budget"},
            ]
        },
    ):
        bad_sym_rec = {**deepcopy(ev["rejected_quotes"][0]), **bad_diag_case}
        assert app._rejected_quote_is_recoverable(bad_sym_rec, expected_source="futu_opend_market_snapshot") is False


@pytest.mark.parametrize("bad_code", [None, "", "   "])
def test_finding03_pm_nonzero_stock_missing_code_forces_holding_unknown(
    monkeypatch: pytest.MonkeyPatch, bad_code: Any
) -> None:
    """Finding 03: Real PM contract accepts non-zero hk_stock missing code; OM must mark holding_unknown, never unheld."""
    from src.application.portfolio_management_contract import _validate_valuation_evidence_response

    now = datetime.now(timezone.utc).replace(microsecond=0)
    raw_pm = _pm_evidence(
        accounts=["acct_a"],
        holdings=[
            {
                "record_id": "pm-rec-1",
                "account": "acct_a",
                "broker": "ib",
                "code": bad_code,
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "8000",
                "source_read_at_utc": now.isoformat(),
            }
        ],
        now=now,
    )
    raw_pm["scope"]["broker_inventory"]["acct_a"]["brokers"] = [
        {"broker": "ib", "classification": "non_futu", "row_count": 1}
    ]
    raw_pm["account_status"][0]["source_rows"] = [
        {"record_id": "pm-rec-1", "broker": "ib", "classification": "non_futu", "source_read_at_utc": now.isoformat()}
    ]
    raw_pm["account_status"][0]["holding_counts"] = dict(raw_pm["scope"]["holding_counts"]["acct_a"])
    # Confirm real PM contract validator accepts this payload!
    validated_pm = _validate_valuation_evidence_response(
        raw_pm, requested_accounts=["acct_a"], holdings_scope="non_futu"
    )
    monkeypatch.setattr(app, "read_portfolio_valuation_evidence", lambda **kw: validated_pm)
    _patch_real_adapter(monkeypatch, obs_by_provider_code={"HK.00700": None})

    cfg = _runtime_config(symbols=["0700.HK"], pm_enabled=True)
    ctx = _futu_context(account="acct_a", cash_by_currency={"CNY": 1_000_000.0}, stock_positions=[], observed_at=now)
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    ev = prepared["position_sizing_evidence"]
    assert ev["status"] == "partial"
    assert any("symbol is missing or invalid" in w for w in ev["warnings"])
    assert all(r["scope"] == "held_baseline" for r in ev["rejected_quotes"])

    batch = _quote_batch(
        run_id="run-f03",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 100.0, "age_seconds": 5}},
        now=now,
    )
    recovered = recover_position_sizing_quotes(
        context=prepared, runtime_config=cfg, account="acct_a", run_id="run-f03", quotes=batch
    )
    assert recovered is prepared  # must NOT recover as unheld!


def test_finding04_scope_c_cannot_launder_untrusted_freshness_or_unknown_suspension_or_missing_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 04: (1) complete + stale/partial/UNKNOWN freshness rejected; (2) W suspension=None evicted; (3) label-only quotes fail."""
    t_prep = datetime(2026, 7, 17, 5, 2, 0, tzinfo=timezone.utc)
    t_rec = t_prep + timedelta(seconds=10)

    class _Clock(datetime):
        current = t_prep

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    from src.application import portfolio_context_service

    monkeypatch.setattr(app, "datetime", _Clock)
    monkeypatch.setattr(portfolio_context_service, "datetime", _Clock)
    monkeypatch.setattr("src.infrastructure.exchange_rates._utc_now", lambda: _Clock.current)

    obs_map = {
        "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=10, now_utc=t_prep),
        "HK.01810": _make_obs("HK.01810", market="HK", price=20.0, age_seconds=295, now_utc=t_prep),
    }
    _patch_real_adapter(monkeypatch, obs_by_provider_code=obs_map)
    cfg = _runtime_config(symbols=["0700.HK", "1810.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
        observed_at=t_prep,
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=t_prep)
    )

    # Case 1: status="complete" with stale/partial/UNKNOWN freshness -> Scope A MUST reject, NEVER launder to fresh/trusted!
    tampered_fresh = deepcopy(prepared)
    tampered_fresh["position_sizing_evidence"]["freshness"].update(
        status="stale", trust_status="partial", reason_codes=["UNKNOWN"]
    )
    _Clock.current = t_rec
    batch_w = _quote_batch(
        run_id="run-f04",
        symbols={"1810.HK": {"code": "HK.01810", "market": "HK", "last_price": 22.0, "age_seconds": 5}},
        now=t_rec,
    )
    out_launder = recover_position_sizing_quotes(
        context=tampered_fresh, runtime_config=cfg, account="acct_a", run_id="run-f04", quotes=batch_w
    )
    assert out_launder is tampered_fresh
    assert out_launder["position_sizing_evidence"]["freshness"]["trust_status"] == "partial"

    # Case 2: W has suspension=None (unknown) -> MUST be evicted, NEVER replaced into recovered_scopes!
    w_unknown_susp = deepcopy(prepared)
    for q in w_unknown_susp["position_sizing_evidence"]["quotes"]:
        if q["code"] == "1810.HK":
            q["quote_observation"]["suspension"] = None
    out_w = recover_position_sizing_quotes(
        context=w_unknown_susp, runtime_config=cfg, account="acct_a", run_id="run-f04", quotes=batch_w
    )
    assert out_w is not w_unknown_susp
    assert "quote_recovery" not in out_w["position_sizing_evidence"]
    assert not any(q["code"] == "1810.HK" for q in out_w["position_sizing_evidence"]["quotes"])
    assert any(
        r["code"] == "1810.HK" and r["reject_reason"] == "underlier_quote_stale_at_recovery"
        for r in out_w["position_sizing_evidence"]["rejected_quotes"]
    )

    # Case 3: Label-only closed-market quote without market_evidence & scalar-only live_mid without receipts -> fail reval!
    label_only_closed = {
        "code": "0700.HK",
        "currency": "HKD",
        "price_native": "100",
        "valuation_quality": "closed_market_carried",
        "observed_at": (t_rec - timedelta(days=1)).isoformat(),
    }
    scalar_only_mid = {
        "code": "0700.HK",
        "currency": "HKD",
        "price_native": "100",
        "price_field": "bid_ask_mid",
        "valuation_quality": "intraday_live_book_mid",
        "observed_at": (t_rec - timedelta(seconds=10)).isoformat(),
    }
    assert app._existing_direct_quote_revalidation_reason(label_only_closed, now_utc=t_rec) == "quote_qualification_receipt_missing"
    assert app._existing_direct_quote_revalidation_reason(scalar_only_mid, now_utc=t_rec) == "quote_qualification_receipt_missing"


def test_finding05_pure_isolation_and_zero_sample_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Finding 05: Pure B2 unheld isolation audited without proof; fake unheld isolation caught; empty window reports N/A."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    run_id = "run-iso-audit"
    run_dir = tmp_path / "output_runs" / run_id
    acct_state = run_dir / "accounts" / "acct_a" / "state"
    acct_state.mkdir(parents=True, exist_ok=True)

    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=5, now_utc=now),
            "HK.09992": None,
        },
    )
    cfg = _runtime_config(symbols=["0700.HK", "9992.HK"])
    ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"CNY": 1_000_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
        observed_at=now,
    )
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    prep_bytes = json.dumps(prepared, ensure_ascii=False, sort_keys=True).encode("utf-8")
    prep_sha = sha256_bytes(prep_bytes)
    (acct_state / f"portfolio_context.{prep_sha}.json").write_bytes(prep_bytes)
    (acct_state / "prepared_portfolio_context.v1.json").write_text(
        json.dumps({"portfolio_context_relpath": f"portfolio_context.{prep_sha}.json", "payload_sha256": prep_sha, "run_id": run_id, "account": "acct_a"}),
        encoding="utf-8",
    )
    opt_payload = {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}
    opt_bytes = json.dumps(opt_payload).encode("utf-8")
    (acct_state / "option_positions_context.json").write_bytes(opt_bytes)
    (acct_state / "prepared_option_positions_context.json").write_text(
        json.dumps({"payload_relpath": "option_positions_context.json", "payload_sha256": sha256_bytes(opt_bytes), "run_id": run_id, "account": "acct_a"}),
        encoding="utf-8",
    )
    decisions: list[dict[str, Any]] = []
    enriched = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([
            _candidate(
                symbol="0700.HK", contract_symbol="HK.TCH260821P090000", expiration="2026-08-21",
                strike=90.0, spot=100.0, currency="HKD", multiplier=100, net_income_cny=1000.0,
                cash_free_cny=1_000_000.0, cash_free_total_cny=1_000_000.0, **_earnings_evidence(),
            )
        ]),
        symbol="0700.HK",
        sell_put_cfg={"strategy": "insurance_underwriting"},
        portfolio_ctx={**prepared, "option_ctx": opt_payload},
        exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=1.0)),
        decision_sink_fn=decisions.extend,
    )
    seal_opening_candidate_snapshot(
        base=tmp_path, run_id=run_id, account="acct_a", market="HK",
        physical_account={"status": "available", "logical_account": "acct_a", "futu_account_id": "1001", "trd_env": "REAL", "market": "HK", "source": "opend"},
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64, dependencies=_fixture_dependencies(),
        scan_statuses=[{"symbol": "0700.HK", "strategy_mode": "put", "status": "completed", "reason": None, "quote_snapshot_id": None, "quote_receipt_relpath": None}],
        final_candidates={"put": json.loads(enriched.to_json(orient="records"))},
        candidate_evaluations={"put": decisions},
        run_mode={"scan_mode": "standard", "executable": True}, sealed_at=now.isoformat(),
    )
    res_iso = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=run_dir / "required_data", manifest_path=None)
    assert res_iso["auditable_count"] == 1 and res_iso["violation_count"] == 0

    # Tamper prepared holdings to actually hold 9992.HK while still marked supplemental_unheld -> violation caught!
    bad_prep = deepcopy(prepared)
    bad_prep["position_sizing_evidence"]["holdings"].append(
        {"account": "acct_a", "broker": "富途", "code": "9992.HK", "asset_type": "stock", "currency": "HKD", "quantity": "50", "market_value_cny": "2500"}
    )
    bad_bytes = json.dumps(bad_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    bad_sha = sha256_bytes(bad_bytes)
    (acct_state / f"portfolio_context.{bad_sha}.json").write_bytes(bad_bytes)
    (acct_state / "prepared_portfolio_context.v1.json").write_text(
        json.dumps({"portfolio_context_relpath": f"portfolio_context.{bad_sha}.json", "payload_sha256": bad_sha, "run_id": run_id, "account": "acct_a"}),
        encoding="utf-8",
    )
    res_fake_iso = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=run_dir / "required_data", manifest_path=None)
    assert res_fake_iso["violation_count"] == 1

    # Zero recovery/isolation window -> reports N/A (0/0)
    clean_prep = deepcopy(prepared)
    clean_prep["position_sizing_evidence"]["rejected_quotes"] = []
    clean_bytes = json.dumps(clean_prep, ensure_ascii=False, sort_keys=True).encode("utf-8")
    clean_sha = sha256_bytes(clean_bytes)
    (acct_state / f"portfolio_context.{clean_sha}.json").write_bytes(clean_bytes)
    (acct_state / "prepared_portfolio_context.v1.json").write_text(
        json.dumps({"portfolio_context_relpath": f"portfolio_context.{clean_sha}.json", "payload_sha256": clean_sha, "run_id": run_id, "account": "acct_a"}),
        encoding="utf-8",
    )
    res_empty = _audit_five_archives(run_dir=run_dir, account="acct_a", required_data_root=run_dir / "required_data", manifest_path=None)
    assert res_empty["auditable_count"] == 0 and res_empty["violation_count"] == 0 and res_empty["error_recovery_rate"] == "N/A (0/0)"


def test_finding06_multi_cause_untrusted_options_no_reason_and_invalid_raw_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 06: PM + untrusted options/candidate gaps NEVER promise capacity; no-reason & invalid capacities handled."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={"HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=5, now_utc=now)},
    )
    monkeypatch.setattr(
        app,
        "read_portfolio_valuation_evidence",
        lambda **kw: _pm_evidence(
            accounts=["acct_a"], status="partial",
            holdings=[{"account": "acct_a", "broker": "ib", "code": "DEMO_US", "asset_type": "us_stock", "currency": "USD", "quantity": "10", "market_value_cny": None}],
            warnings=["DEMO_US: 价格获取异常: TypeError"], freshness={"status": "fresh", "trust_status": "partial"}, now=now,
        ),
    )
    cfg = _runtime_config(symbols=["0700.HK"], pm_enabled=True)
    ctx = _futu_context(account="acct_a", cash_by_currency={"CNY": 1_000_000.0}, stock_positions=[], observed_at=now)
    prepared = prepare_position_sizing_evidence(
        context=ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=0.9, now=now)
    )
    # Real domain output for PM partial + options_known=False includes assignment_positions_unavailable
    real_sizing = project_candidate_position_sizing(
        account="acct_a", symbol="0700.HK", option_type="put", strike=90.0, multiplier=100,
        currency="HKD", net_income_cny=500.0, broker="富途",
        portfolio_evidence=prepared["position_sizing_evidence"], option_positions=[], options_known=False,
    )
    assert "assignment_positions_unavailable" in str(real_sizing["concentration_unavailable_reason"])

    for mixed_reason in (
        real_sizing["concentration_unavailable_reason"],
        "PM non-Futu valuation evidence is partial;candidate_net_premium_missing",
        "PM non-Futu valuation evidence is partial;0700.HK:option_close_settlement_pending",
    ):
        cand = _brief_candidate(contracts_available=3, reason=mixed_reason)
        rendered = select_daily_brief_notification(_sample_brief(sell_put=[cand]), delivery_kind="fixed_report")
        assert "不影响开仓可用手数" not in rendered["text"]
        assert "部分估值数据暂不完整" in rendered["text"]

    # All-3-None + NAV-None with current basis and NO reason -> emits neutral "部分估值数据暂不完整"
    c_no_reason = _brief_candidate(contracts_available=3, reason=None)
    r_no_reason = select_daily_brief_notification(_sample_brief(sell_put=[c_no_reason]), delivery_kind="fixed_report")
    assert "Position Sizing · 暂不可用\n部分估值数据暂不完整。" in r_no_reason["text"]
    assert "不影响开仓可用手数" not in r_no_reason["text"]

    # Mixed cards: Card A is pure PM partial, Card B has legacy partial-missing no-reason -> NO account-wide PM promise!
    c_pm = _brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", contracts_available=3, reason="PM non-Futu valuation evidence is partial")
    c_legacy_opaque = _brief_candidate(
        symbol="9988.HK", contract_symbol="HK.ALB260821P080000", basis=None, legacy_existing_puts=0.1,
        sizing_current=0.1, sizing_after=None, contracts_available=3, reason=None,
    )
    r_mixed_cards = select_daily_brief_notification(_sample_brief(sell_put=[c_pm, c_legacy_opaque]), delivery_kind="fixed_report")
    assert "不影响开仓可用手数" not in r_mixed_cards["text"]
    assert "Position Sizing · 暂不可用" not in r_mixed_cards["text"]
    assert "暂缺原因：非富途持仓估值暂不完整。" in r_mixed_cards["text"]

    # Invalid raw capacities (-1, 1.5, NaN, "1e400", status="unavailable") must NEVER promise "不影响开仓可用手数"
    for bad_cap in (
        {"contracts_available": -1, "status": "available"},
        {"contracts_available": 1.5, "status": "available"},
        {"contracts_available": float("nan"), "status": "available"},
        {"contracts_available": "1e400", "status": "available"},
        {"contracts_available": 3, "status": "unavailable"},
    ):
        c_bad = _brief_candidate(reason="PM non-Futu valuation evidence is partial")
        c_bad["capacity"] = bad_cap
        r_bad = select_daily_brief_notification(_sample_brief(sell_put=[c_bad]), delivery_kind="fixed_report")
        assert "不影响开仓可用手数" not in r_bad["text"]

    # Finding 06: PM partial + real direct quote_currency_mismatch or unsupported trust_status must NEVER promise "不影响开仓可用手数"
    c_pm_ccy = _brief_candidate(
        contracts_available=3,
        reason="PM non-Futu valuation evidence is partial;portfolio evidence trust is partial;0700.HK:quote_currency_mismatch;0700.HK:market_value_missing;portfolio_evidence_incomplete",
    )
    r_pm_ccy = select_daily_brief_notification(_sample_brief(sell_put=[c_pm_ccy]), delivery_kind="fixed_report")
    assert "不影响开仓可用手数" not in r_pm_ccy["text"]
    assert "部分估值数据暂不完整" in r_pm_ccy["text"]

    # Round-3 Finding 06: PM partial + invalid freshness.trust_status ("portfolio evidence trust status is unsupported")
    bad_trust_ev = deepcopy(prepared["position_sizing_evidence"])
    bad_trust_ev["freshness"]["trust_status"] = "invalid"
    bad_trust_sizing = project_candidate_position_sizing(
        account="acct_a", symbol="0700.HK", option_type="put", strike=90.0, multiplier=100,
        currency="HKD", net_income_cny=500.0, broker="富途",
        portfolio_evidence=bad_trust_ev, option_positions=[], options_known=True,
    )
    assert "portfolio evidence trust status is unsupported" in str(bad_trust_sizing["concentration_unavailable_reason"])
    c_bad_trust = _brief_candidate(contracts_available=3, reason=bad_trust_sizing["concentration_unavailable_reason"])
    r_bad_trust = select_daily_brief_notification(_sample_brief(sell_put=[c_bad_trust]), delivery_kind="fixed_report")
    assert "不影响开仓可用手数" not in r_bad_trust["text"]
    assert "不影响开仓可用手数" not in render_full_brief(_sample_brief(sell_put=[c_bad_trust]))

    # Finding 08: Real minimal production fallback (sizing_evidence_read_failed & broker stock snapshot missing)
    # through build_portfolio_risk_context -> portfolio_concentration_fields -> renderer must keep broker_baseline copy!
    from src.application.short_vol_risk_context import build_portfolio_risk_context

    conv = CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.9))
    for bad_ctx in (
        {
            "position_sizing_evidence": {"status": "unavailable", "warnings": ["sizing_evidence_read_failed:ValueError"]},
            "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []},
        },
        {
            "position_sizing_evidence": {
                "schema_version": "portfolio.valuation_evidence.v1",
                "success": True,
                "status": "unavailable",
                "freshness": {"status": "unavailable", "trust_status": "unavailable", "reason_codes": ["FUTU_PORTFOLIO_UNAVAILABLE"]},
                "scope": {"accounts": ["acct_a"]},
                "snapshot": {},
                "holdings": [],
                "quotes": [],
                "warnings": ["acct_a: Futu stock snapshot unavailable (missing)"],
            },
            "option_ctx": {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []},
        },
    ):
        rctx = build_portfolio_risk_context(portfolio_ctx=bad_ctx, exchange_rate_converter=conv)
        f = portfolio_concentration_fields(
            {"symbol": "0700.HK", "strike": 350.0, "multiplier": 100, "currency": "HKD", "net_income_cny": 1000.0},
            mode="put",
            risk_ctx=rctx,
        )
        c_real_fail = _brief_candidate(reason=f["concentration_unavailable_reason"], contracts_available=3)
        r_real_fail = select_daily_brief_notification(_sample_brief(sell_put=[c_real_fail]), delivery_kind="fixed_report")
        assert "Position Sizing · 暂不可用\n账户现金或持仓基线暂不可用。" in r_real_fail["text"]
        assert "ValueError" not in r_real_fail["text"]


def test_finding07_cross_symbol_concentration_first_total_put_cap_and_cc_equivalence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 07: Cross-symbol concentration_first ranking, max_total_short_put_concentration_after breach, and CC equivalence."""
    from domain.domain.engine.candidate_engine import rank_candidate_rows
    from domain.domain.strategy_core import resolve_strategy
    from src.application.covered_call_strategy_risk import enrich_and_filter_covered_call_underwriting
    from src.application.sell_put_strategy_risk import resolve_sell_put_underwriting_config
    from tests.test_covered_call_strategy_risk import _candidate as call_candidate

    now = datetime.now(timezone.utc).replace(microsecond=0)
    # Account: cash=800k, 0700.HK 1500 @ 100 (=150k, 15%), 9988.HK 500 @ 100 (=50k, 5%); NAV=1,000,000
    stocks = [_stock_position("0700.HK", 1500, currency="HKD"), _stock_position("9988.HK", 500, currency="HKD")]
    cfg = _runtime_config(symbols=["0700.HK", "9988.HK"])
    base_ctx = _futu_context(account="acct_a", cash_by_currency={"CNY": 800_000.0}, stock_positions=stocks, observed_at=now)
    converter = CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=1.0))
    trusted_opts = {"context_status": "available", "decision_snapshot_status": "trusted", "assignment_positions": []}

    # Native complete
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=5, now_utc=now),
            "HK.09988": _make_obs("HK.09988", market="HK", price=100.0, age_seconds=5, now_utc=now),
        },
    )
    native_ctx = prepare_position_sizing_evidence(
        context=base_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )

    # Stale 0700.HK recovered to 100.0
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=95.0, age_seconds=450, now_utc=now),
            "HK.09988": _make_obs("HK.09988", market="HK", price=100.0, age_seconds=5, now_utc=now),
        },
    )
    stale_ctx = prepare_position_sizing_evidence(
        context=base_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    batch = _quote_batch(
        run_id="run-f07",
        symbols={"0700.HK": {"code": "HK.00700", "market": "HK", "last_price": 100.0, "age_seconds": 5}},
        now=now,
    )
    rec_ctx = recover_position_sizing_quotes(
        context=stale_ctx, runtime_config=cfg, account="acct_a", run_id="run-f07", quotes=batch
    )

    # 1. Cross-symbol Put: 0700.HK has HIGHER yield (22% vs 20%) on real ranking field annualized_net_return_on_cash_basis
    # AND HIGHER concentration (~16% vs ~6%). Under concentration_first, 9988.HK MUST rank BEFORE 0700.HK in BOTH!
    from domain.domain.engine.same_symbol_ranking import _sell_put_period_return
    from src.application.daily_decision_brief_service import _covered_call_capacity, _sell_put_capacity

    put_0700 = _candidate(
        symbol="0700.HK", contract_symbol="HK.TCH260821P090000", expiration="2026-08-21",
        strike=90.0, spot=100.0, currency="HKD", multiplier=100, net_income_cny=1800.0,
        annualized_net_return_on_cash_basis=0.22, cash_free_cny=800_000.0, cash_free_total_cny=800_000.0, **_earnings_evidence(),
    )
    put_9988 = _candidate(
        symbol="9988.HK", contract_symbol="HK.ALB260821P090000", expiration="2026-08-21",
        strike=90.0, spot=100.0, currency="HKD", multiplier=100, net_income_cny=1600.0,
        annualized_net_return_on_cash_basis=0.20, cash_free_cny=800_000.0, cash_free_total_cny=800_000.0, **_earnings_evidence(),
    )
    put_cfg = {
        "strategy": "insurance_underwriting",
        "max_symbol_concentration_after": 0.30,
    }
    resolved_conc_first = resolve_strategy(
        mode="put",
        config=resolve_sell_put_underwriting_config(put_cfg),
        ranking_profile="concentration_first",
        account="acct_a",
        market="hk",
    )
    n_0700 = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([put_0700]), symbol="0700.HK", sell_put_cfg=put_cfg,
        portfolio_ctx={**native_ctx, "option_ctx": trusted_opts}, exchange_rate_converter=converter,
        resolved_strategy=resolved_conc_first,
    )
    n_9988 = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([put_9988]), symbol="9988.HK", sell_put_cfg=put_cfg,
        portfolio_ctx={**native_ctx, "option_ctx": trusted_opts}, exchange_rate_converter=converter,
        resolved_strategy=resolved_conc_first,
    )
    r_0700 = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([put_0700]), symbol="0700.HK", sell_put_cfg=put_cfg,
        portfolio_ctx={**rec_ctx, "option_ctx": trusted_opts}, exchange_rate_converter=converter,
        resolved_strategy=resolved_conc_first,
    )
    r_9988 = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([put_9988]), symbol="9988.HK", sell_put_cfg=put_cfg,
        portfolio_ctx={**rec_ctx, "option_ctx": trusted_opts}, exchange_rate_converter=converter,
        resolved_strategy=resolved_conc_first,
    )
    native_put_rows = n_0700.to_dict("records") + n_9988.to_dict("records")
    rec_put_rows = r_0700.to_dict("records") + r_9988.to_dict("records")
    # Prove genuine opposite ordering: 0700.HK has strictly higher period return than 9988.HK, yet concentration_first puts 9988.HK first!
    assert _sell_put_period_return(native_put_rows[0]) > _sell_put_period_return(native_put_rows[1])
    assert native_put_rows[0]["symbol_concentration_after"] > native_put_rows[1]["symbol_concentration_after"]
    native_ranked = rank_candidate_rows(native_put_rows, mode="put", sell_put_ranking_profile="concentration_first")
    rec_ranked = rank_candidate_rows(rec_put_rows, mode="put", sell_put_ranking_profile="concentration_first")
    assert [row["symbol"] for row in native_ranked] == ["9988.HK", "0700.HK"]
    assert [row["symbol"] for row in rec_ranked] == [row["symbol"] for row in native_ranked]
    # Verify Put capacity is strictly positive and identical between native and recovered
    put_cap_n = _sell_put_capacity(n_0700.iloc[0].to_dict())
    put_cap_r = _sell_put_capacity(r_0700.iloc[0].to_dict())
    assert put_cap_n is not None and put_cap_n["contracts_available"] > 0
    assert put_cap_r == put_cap_n

    # 2. max_total_short_put_concentration_after breach (existing short put 300k + new 90k = 390k / 1,000k = 39% > 35%)
    opts_with_existing_puts = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_by_symbol_by_ccy": {"9988.HK": {"HKD": 300_000.0}},
        "cash_secured_total_by_ccy": {"HKD": 300_000.0},
        "assignment_positions": [_short_option(symbol="9988.HK", strike=100.0, multiplier=100, contracts_open=30)],
    }
    big_put = _candidate(
        symbol="0700.HK", contract_symbol="HK.TCH260821P090000", expiration="2026-08-21",
        strike=90.0, spot=100.0, currency="HKD", multiplier=1000, net_income_cny=1800.0,
        cash_free_cny=800_000.0, cash_free_total_cny=800_000.0, **_earnings_evidence(),
    )
    total_cap_cfg = {
        "strategy": "insurance_underwriting",
        "max_symbol_concentration_after": 0.40,
        "max_total_short_put_concentration_after": 0.35,
    }
    d_tot_n, d_tot_r = [], []
    e_tot_n = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([big_put]), symbol="0700.HK", sell_put_cfg=total_cap_cfg,
        portfolio_ctx={**native_ctx, "option_ctx": opts_with_existing_puts},
        exchange_rate_converter=converter, decision_sink_fn=d_tot_n.extend,
    )
    e_tot_r = enrich_and_filter_sell_put_underwriting(
        df_labeled=pd.DataFrame([big_put]), symbol="0700.HK", sell_put_cfg=total_cap_cfg,
        portfolio_ctx={**rec_ctx, "option_ctx": opts_with_existing_puts},
        exchange_rate_converter=converter, decision_sink_fn=d_tot_r.extend,
    )
    assert len(e_tot_n) == 0 and len(e_tot_r) == 0
    assert "risk_total_short_put_concentration_cap" in [r["reason"] for r in d_tot_n[0]["opening_decision"]["rejects"]]
    assert [r["reason"] for r in d_tot_r[0]["opening_decision"]["rejects"]] == [
        r["reason"] for r in d_tot_n[0]["opening_decision"]["rejects"]
    ]

    # 3. Covered Call equivalence (recovered vs native vs stale) + real capacity invariance (shares_can_sell=100 -> 1)
    cc_row = call_candidate(
        symbol="0700.HK", contract_symbol="HK.TCH260821C110000", expiration="2026-08-21",
        strike=110.0, spot=100.0, currency="HKD", multiplier=100, avg_cost=80.0,
        shares_can_sell=100, net_income_cny=1400.0, **_earnings_evidence(),
    )
    cc_cfg = {"strategy": "insurance_underwriting", "max_symbol_concentration_after": 0.25}
    d_cc_n, d_cc_r, d_cc_s = [], [], []
    e_cc_n = enrich_and_filter_covered_call_underwriting(
        df_labeled=pd.DataFrame([cc_row]), symbol="0700.HK", sell_call_cfg=cc_cfg,
        portfolio_ctx={**native_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter, decision_sink_fn=d_cc_n.extend,
    )
    e_cc_r = enrich_and_filter_covered_call_underwriting(
        df_labeled=pd.DataFrame([cc_row]), symbol="0700.HK", sell_call_cfg=cc_cfg,
        portfolio_ctx={**rec_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter, decision_sink_fn=d_cc_r.extend,
    )
    e_cc_s = enrich_and_filter_covered_call_underwriting(
        df_labeled=pd.DataFrame([cc_row]), symbol="0700.HK", sell_call_cfg=cc_cfg,
        portfolio_ctx={**stale_ctx, "option_ctx": trusted_opts},
        exchange_rate_converter=converter, decision_sink_fn=d_cc_s.extend,
    )
    assert len(e_cc_n) == 1 and len(e_cc_r) == 1 and len(e_cc_s) == 0
    assert [e_cc_r.iloc[0][k] for k in SIZING_KEYS] == [e_cc_n.iloc[0][k] for k in SIZING_KEYS]
    cc_cap_n = _covered_call_capacity(e_cc_n.iloc[0].to_dict())
    cc_cap_r = _covered_call_capacity(e_cc_r.iloc[0].to_dict())
    assert cc_cap_n is not None and cc_cap_n["contracts_available"] == 1
    assert cc_cap_r == cc_cap_n
    assert "risk_concentration_evidence_unavailable" in [r["reason"] for r in d_cc_s[0]["opening_decision"]["rejects"]]


def test_residual_longbridge_mirror_dedup_tight_per_card_and_real_brief_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual risk coverage: Longbridge direct mirror dedup, per-card tight budget, all-cards-trimmed, real diff."""
    from src.application.portfolio_management_contract import _validate_valuation_evidence_response

    now = datetime.now(timezone.utc).replace(microsecond=0)
    # 1. Real Longbridge direct context + PM holding with Longbridge mirror row (validated by real PM contract!)
    lb_ctx = _futu_context(
        account="acct_a",
        cash_by_currency={"HKD": 100_000.0},
        stock_positions=[_stock_position("0700.HK", 100, currency="HKD")],
        observed_at=now,
    )
    lb_ctx["portfolio_source_name"] = "longbridge"
    lb_ctx["capacity_authority"] = {
        **lb_ctx["capacity_authority"],
        "schema_version": "physical_account_capacity_authority.v2",
        "source": "longbridge",
        "broker_id": "longbridge",
        "broker_account_id": "LB-999",
        "trd_env": "REAL",
        "credential_binding_sha256": "a" * 64,
        "binding_method": "user_confirmed_credentials_sha256",
        "broker_echoed": False,
    }
    lb_ctx["position_snapshot_input"]["broker_account_ref"] = {
        "broker_id": "longbridge",
        "broker_account_id": "longbridge:REAL:LB-999",
        "external_account_id": "LB-999",
        "environment": "REAL",
        "account_label": "acct_a",
    }
    lb_ctx["position_snapshot_input"]["source_id"] = "longbridge.positions"
    lb_ctx["cash_valuation"] = {
        "status": "available",
        "amount": 100_000.0,
        "currency": "HKD",
        "source": "longbridge.account_balance.total_cash",
        "source_observed_at": lb_ctx["cash_source_observed_at"],
        "scope": "physical_account_aggregate",
        "additive_with_cash_by_currency": False,
        "errors": [],
    }
    raw_pm = _pm_evidence(
        accounts=["acct_a"],
        holdings=[
            {
                "record_id": "pm-lb-mirror",
                "account": "acct_a",
                "broker": "长桥",
                "code": "0700.HK",
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "10000",
                "source_read_at_utc": now.isoformat(),
            },
            {
                "record_id": "pm-ib-1",
                "account": "acct_a",
                "broker": "ib",
                "code": "0941.HK",
                "asset_type": "hk_stock",
                "currency": "HKD",
                "quantity": "100",
                "market_value_cny": "8000",
                "source_read_at_utc": now.isoformat(),
            },
        ],
        quotes=[
            {
                "code": "0941.HK",
                "currency": "HKD",
                "price_native": "80",
                "price_cny": "80",
                "exchange_rate_to_cny": "1",
                "source": "pm_non_futu_cache",
                "observed_at": now.isoformat(),
            }
        ],
        now=now,
    )
    raw_pm["scope"]["broker_inventory"]["acct_a"]["brokers"] = [
        {"broker": "长桥", "classification": "non_futu", "row_count": 1},
        {"broker": "ib", "classification": "non_futu", "row_count": 1},
    ]
    raw_pm["account_status"][0]["source_rows"] = [
        {"record_id": "pm-lb-mirror", "broker": "长桥", "classification": "non_futu", "source_read_at_utc": now.isoformat()},
        {"record_id": "pm-ib-1", "broker": "ib", "classification": "non_futu", "source_read_at_utc": now.isoformat()},
    ]
    raw_pm["account_status"][0]["holding_counts"] = dict(raw_pm["scope"]["holding_counts"]["acct_a"])
    validated_pm = _validate_valuation_evidence_response(
        raw_pm, requested_accounts=["acct_a"], holdings_scope="non_futu"
    )
    monkeypatch.setattr(app, "read_portfolio_valuation_evidence", lambda **kw: validated_pm)
    _patch_real_adapter(
        monkeypatch,
        obs_by_provider_code={
            "HK.00700": _make_obs("HK.00700", market="HK", price=100.0, age_seconds=5, now_utc=now),
            "HK.00941": _make_obs("HK.00941", market="HK", price=80.0, age_seconds=450, now_utc=now),
        },
    )
    cfg = _runtime_config(symbols=["0700.HK", "0941.HK"], pm_enabled=True)
    prep_lb = prepare_position_sizing_evidence(
        context=lb_ctx, runtime_config=cfg, account="acct_a", fx_observation=_fx_observation(hkd=1.0, now=now)
    )
    ev_lb = prep_lb["position_sizing_evidence"]
    assert ev_lb["status"] == "complete"
    assert ev_lb["pm_supplement"]["excluded_direct_broker_rows"] == 1
    assert [r["scope"] for r in ev_lb["rejected_quotes"]] == ["pm_only_held_direct_unquoted"]

    # 2. Per-card tight budget drop & all-affected-cards-trimmed (no orphaned account notice)
    c_card_gap = _brief_candidate(
        symbol="0700.HK", contract_symbol="HK.TCH260821P350000",
        sizing_current=0.12, nav_cur=1_000_000.0, reason="0700.HK:option_close_settlement_pending",
    )
    base_no_note = select_daily_brief_notification(
        _sample_brief(sell_put=[_brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", sizing_current=0.12, sizing_existing=0.12, sizing_after=0.15)]),
        delivery_kind="fixed_report",
    )
    tight_char_budget = len(base_no_note["text"]) + 5  # room for baseline card, NOT for extra per-card reason line
    tight_per_card = select_daily_brief_notification(
        _sample_brief(sell_put=[c_card_gap]),
        delivery_kind="fixed_report",
        fits=lambda _rows, text: len(text) <= tight_char_budget,
    )
    assert "暂缺原因" not in tight_per_card["text"]
    assert all(b.tier != "omission" for b in tight_per_card["markdown_blocks"])
    assert tight_per_card["display_evidence"] == [{"identity": "sell_put:0700.HK:HK.TCH260821P350000", "state": "expanded"}]

    # All gap cards trimmed by baseline budget -> zero orphaned notice
    c_pm = _brief_candidate(symbol="0700.HK", contract_symbol="HK.TCH260821P350000", reason="PM non-Futu valuation evidence is partial")
    trimmed_all = select_daily_brief_notification(
        _sample_brief(sell_put=[c_pm]),
        delivery_kind="fixed_report",
        fits=lambda rows, _text: not any(b.tier == "candidate" for b in rows),
    )
    assert "Position Sizing · 暂不可用" not in trimmed_all["text"]

    # 3. Real diff_daily_decision_briefs call on a complete brief fixture (display-only sizing explanation is non-material)
    from domain.domain.daily_decision_brief import normalize_daily_decision_brief
    from tests.test_daily_decision_brief_renderer import _brief as _complete_brief

    raw_brief = _complete_brief()
    raw_brief["revision"] = 1
    raw_brief["source_artifacts"] = []
    for action in raw_brief.get("actions") or []:
        action.pop("action_id", None)
    b_prev = normalize_daily_decision_brief(raw_brief)
    b_curr = deepcopy(b_prev)
    b_curr["revision"] = 2
    b_curr["candidates"]["sell_put"][0]["metrics"]["concentration_unavailable_reason"] = "PM non-Futu valuation evidence is partial"
    diff = diff_daily_decision_briefs(b_prev, b_curr)
    assert diff["material"] is False
