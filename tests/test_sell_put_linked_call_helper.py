from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest


def _with_opening_evidence(frame: pd.DataFrame, *, mode: str) -> pd.DataFrame:
    out = frame.copy()
    out["option_type"] = mode
    out["opening_contract_status"] = "ready"
    out["underlier_observation_status"] = "ready"
    out["snapshot_received_at_utc"] = datetime.now(timezone.utc).isoformat()
    out["spot_observed_at_utc"] = out["snapshot_received_at_utc"]
    out["option_standard_type"] = "STANDARD"
    out["stock_owner"] = out["symbol"]
    out["price_tick"] = 0.01
    out["chain_multiplier"] = out["multiplier"]
    out["snapshot_multiplier"] = out["multiplier"]
    return out


_NVDA_CALL_ROW: dict[str, object] = {
    "symbol": "NVDA",
    "option_type": "call",
    "expiration": "2026-06-19",
    "dte": 44,
    "contract_symbol": "NVDA_C110",
    "strike": 110,
    "spot": 100,
    "bid": 0.24,
    "ask": 0.25,
    "mid": 1.45,
    "volume": 65,
    "open_interest": 980,
    "currency": "USD",
    "delta": 0.32,
    "multiplier": 100,
}

_NVDA_PUT_ROW: dict[str, object] = {
    "symbol": "NVDA",
    "expiration": "2026-06-19",
    "dte": 44,
    "contract_symbol": "NVDA_P95",
    "multiplier": 100,
    "currency": "USD",
    "strike": 95.0,
    "spot": 100.0,
    "bid": 3.0,
    "ask": 3.2,
    "mid": 3.1,
    "open_interest": 1200,
    "volume": 80,
    "implied_volatility": 0.42,
    "delta": -0.25,
}

_SHADOW_RANK_ROW: dict[str, object] = {
    "put_contract_symbol": "NVDA_P95",
    "call_contract_symbol": "NVDA_C110",
    "funding_accepted": True,
    "premium_funding_score": 1.0,
    "net_credit_retention": 0.82,
    "call_cost_to_put_credit": 0.18,
    "call_delta": 0.15,
    "call_spread_ratio": 0.10,
    "call_open_interest": 500,
    "put_assignment_margin_pct": 0.05,
    "put_only_annualized_net_return": 0.12,
    "combo_spread_ratio": 0.15,
    "annualized_net_credit_yield": 0.09,
    "residual_premium_ratio": 0.82,
}


def _nvda_call_frame(**overrides) -> pd.DataFrame:
    return _with_opening_evidence(
        pd.DataFrame([{**_NVDA_CALL_ROW, **overrides}]),
        mode="call",
    )


def _nvda_put_frame(**overrides) -> pd.DataFrame:
    return _with_opening_evidence(
        pd.DataFrame([{**_NVDA_PUT_ROW, **overrides}]),
        mode="put",
    )


def _shadow_rank_row(**overrides) -> dict[str, object]:
    return {**_SHADOW_RANK_ROW, **overrides}


def _write_nvda_pair_csv(
    input_root: Path,
    *,
    puts: pd.DataFrame,
    calls: pd.DataFrame,
) -> None:
    parsed = input_root / "parsed"
    parsed.mkdir(parents=True)
    pd.concat([puts, calls], ignore_index=True).to_csv(
        parsed / "NVDA_required_data.csv",
        index=False,
    )


def _sell_put_cfg(**overrides) -> dict[str, object]:
    return {
        "enabled": True,
        "strategy": "insurance_underwriting",
        "min_dte": 20,
        "max_dte": 60,
        **overrides,
    }


def _combo_yield_cfg(**overrides) -> dict[str, object]:
    return {"enabled": True, "min_open_interest": 100, "min_volume": 5, **overrides}


def test_combo_yield_defaults_match_system_template() -> None:
    from src.application.combo_yield_config import combo_yield_defaults_for_market

    system_config = json.loads((Path(__file__).resolve().parents[1] / "configs" / "system.json").read_text())
    for market in ("us", "hk"):
        template = system_config["markets"][market]["symbol_defaults"]["combo_yield"]
        assert template == combo_yield_defaults_for_market(market)


def test_combo_yield_policy_is_isolated_from_sell_put_strategy() -> None:
    from src.application.combo_yield_config import derive_combo_yield_policy, resolve_combo_yield_cfg

    income = derive_combo_yield_policy({"enabled": True})
    assert income.derived_from_sell_put_strategy == "insurance_underwriting"
    assert income.enabled is True
    assert income.config["enabled"] is True
    assert income.config["min_net_credit_annualized"] == 0.08
    assert income.config["min_net_credit_retention"] == 0.60
    assert income.config["call"]["min_delta"] == 0.15
    assert income.config["call"]["max_delta"] == 0.35

    isolated = derive_combo_yield_policy({"enabled": True})
    assert isolated.derived_from_sell_put_strategy == "insurance_underwriting"
    assert isolated.enabled is True
    assert isolated.config["min_net_credit_annualized"] == 0.08
    assert isolated.config["min_net_credit_retention"] == 0.60
    assert isolated.config["call"]["min_delta"] == 0.15
    assert isolated.config["call"]["max_delta"] == 0.35

    partial = resolve_combo_yield_cfg({"combo_yield": {"enabled": True, "call": {"min_delta": 0.18}}})
    partial_policy = derive_combo_yield_policy(partial)
    assert partial_policy.config["call"]["min_delta"] == 0.18
    assert partial_policy.config["call"]["max_delta"] == 0.35
    assert "max_otm_pct" not in partial_policy.config["call"]

    income_partial = resolve_combo_yield_cfg({"combo_yield": {"enabled": True, "call": {"min_delta": 0.10}}})
    income_partial_policy = derive_combo_yield_policy(income_partial)
    assert income_partial_policy.config["call"]["min_delta"] == 0.10
    assert income_partial_policy.config["call"]["max_delta"] == 0.35
    assert "max_otm_pct" not in income_partial_policy.config["call"]

    hk = derive_combo_yield_policy(
        {"enabled": True},
        market="hk",
    )
    assert hk.config["min_open_interest"] == 50
    assert hk.config["min_volume"] == 0


def test_combo_yield_pair_engine_uses_hk_liquidity_defaults(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs
    from src.application.combo_yield_config import resolve_combo_yield_cfg

    parsed = tmp_path / "parsed"
    parsed.mkdir(parents=True)
    calls = _with_opening_evidence(pd.DataFrame(
        [
            {
                "symbol": "0700.HK",
                "option_type": "call",
                "expiration": "2026-08-28",
                "dte": 44,
                "contract_symbol": "HK.TCH260828C650000",
                "strike": 650.0,
                "spot": 500.0,
                "bid": 1.9,
                "ask": 2.0,
                "mid": 1.95,
                "volume": 0,
                "open_interest": 75,
                "implied_volatility": 0.40,
                "currency": "HKD",
                "delta": 0.15,
                "multiplier": 100,
            }
        ]
    ), mode="call")
    puts = _with_opening_evidence(pd.DataFrame(
        [
            {
                "symbol": "0700.HK",
                "expiration": "2026-08-28",
                "dte": 44,
                "contract_symbol": "HK.TCH260828P450000",
                "multiplier": 100,
                "currency": "HKD",
                "strike": 450.0,
                "spot": 500.0,
                "bid": 15.0,
                "ask": 15.1,
                "mid": 15.05,
                "open_interest": 500,
                "volume": 10,
                "implied_volatility": 0.40,
                "delta": -0.20,
            }
        ]
    ), mode="put")
    pd.concat([puts, calls], ignore_index=True).to_csv(
        parsed / "0700.HK_required_data.csv",
        index=False,
    )
    cfg = resolve_combo_yield_cfg({"combo_yield": {"enabled": True}})

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=puts,
        symbol="0700.HK",
        input_root=tmp_path,
        combo_yield_cfg=cfg,
        sell_put_cfg=_sell_put_cfg(min_dte=20, max_dte=60, max_strike=450.0),
    )

    assert len(pairs) == 1
    assert pairs.attrs["reject_counts"] == {}


def _write_single_call(
    input_root: Path,
    *,
    dte: int,
    contract_symbol: str = "NVDA_C110",
    strike: float = 110.0,
    bid: float = 0.24,
    ask: float = 0.25,
    implied_volatility: float = 0.80,
    delta: float = 0.20,
    snapshot_received_at_utc: str | None = None,
) -> None:
    parsed = input_root / "parsed"
    parsed.mkdir(parents=True, exist_ok=True)
    receipt = snapshot_received_at_utc or datetime.now(timezone.utc).isoformat()
    put_source = _single_put_df(
        dte=dte,
        snapshot_received_at_utc=receipt,
    ).iloc[0].to_dict()
    pd.DataFrame(
        [
            put_source,
            {
                "symbol": "NVDA",
                "option_type": "call",
                "expiration": "2026-06-19",
                "dte": dte,
                "contract_symbol": contract_symbol,
                "strike": strike,
                "spot": 100,
                "bid": bid,
                "ask": ask,
                "mid": (bid + ask) / 2,
                "volume": 65,
                "open_interest": 980,
                "implied_volatility": implied_volatility,
                "currency": "USD",
                "delta": delta,
                "multiplier": 100,
                "opening_contract_status": "ready",
                "underlier_observation_status": "ready",
                "snapshot_received_at_utc": receipt,
                "spot_observed_at_utc": receipt,
                "option_standard_type": "STANDARD",
                "stock_owner": "NVDA",
                "price_tick": 0.01,
                "chain_multiplier": 100,
                "snapshot_multiplier": 100,
            }
        ]
    ).to_csv(parsed / "NVDA_required_data.csv", index=False)


def _single_put_df(
    *,
    dte: int,
    bid: float = 3.0,
    ask: float = 3.01,
    implied_volatility: float = 0.80,
    **overrides,
) -> pd.DataFrame:
    row = {
        "symbol": "NVDA",
        "expiration": "2026-06-19",
        "dte": dte,
        "contract_symbol": "NVDA_P95",
        "multiplier": 100,
        "currency": "USD",
        "strike": 95.0,
        "spot": 100.0,
        "bid": bid,
        "ask": ask,
        "mid": (bid + ask) / 2,
        "open_interest": 1200,
        "volume": 80,
        "implied_volatility": implied_volatility,
        "delta": -0.25,
        "option_type": "put",
        "opening_contract_status": "ready",
        "underlier_observation_status": "ready",
        "snapshot_received_at_utc": datetime.now(timezone.utc).isoformat(),
        "option_standard_type": "STANDARD",
        "stock_owner": "NVDA",
        "price_tick": 0.01,
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
    }
    row.update(overrides)
    row.setdefault("spot_observed_at_utc", row["snapshot_received_at_utc"])
    return pd.DataFrame([row])


@pytest.mark.parametrize(
    "funding_fields",
    [
        pytest.param({"net_income": 498.7}, id="number"),
        pytest.param({"net_income": "498.7"}, id="numeric-string"),
        pytest.param({"net_income": None}, id="null"),
        pytest.param({"net_income": float("nan")}, id="nan"),
        pytest.param({}, id="absent"),
    ],
)
def test_combo_yield_pair_keeps_combo_net_income(
    tmp_path: Path,
    funding_fields: dict[str, object],
) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    now_utc = datetime(2026, 5, 6, 15, 0, tzinfo=timezone.utc)
    source_puts = _nvda_put_frame()
    calls = _nvda_call_frame(mid=0.245, implied_volatility=0.40)
    for frame in (source_puts, calls):
        frame["snapshot_received_at_utc"] = "2026-05-06T14:59:00Z"
        frame["spot_observed_at_utc"] = "2026-05-06T14:59:00Z"
    earnings_events = [{"earnings_date": "2026-05-20", "blocking": False}]
    candidates = pd.DataFrame(
        [{
            **source_puts.iloc[0].to_dict(),
            "funding_put_eligible": True,
            "cash_required_cny": 9_500.0,
            "earnings_events": earnings_events,
            **funding_fields,
        }]
    )
    original_candidates = candidates.copy(deep=True)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=candidates,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg=_sell_put_cfg(),
        required_data_frame=pd.concat([source_puts, calls], ignore_index=True),
        now_utc=now_utc,
    )

    assert len(pairs) == 1
    assert pairs.attrs["reject_counts"] == {}
    pair = pairs.iloc[0].to_dict()
    assert isinstance(pair["net_income"], (int, float))
    assert math.isfinite(pair["net_income"])
    assert pair["net_income"] == pytest.approx(pair["net_credit"])
    assert pair["net_income"] == pytest.approx(pair["combo_net_credit"])
    assert pair["net_credit"] < 498.7
    assert pair["put_only_net_credit"] == pytest.approx(
        pair["put_bid"] * pair["multiplier"] - pair["put_sell_fee"]
    )
    assert pair["put_net_credit"] == pytest.approx(pair["put_only_net_credit"])
    assert pair["net_credit"] == pytest.approx(
        pair["put_only_net_credit"]
        - (pair["call_ask"] * pair["multiplier"] + pair["call_buy_fee"])
    )
    assert pair["funding_put_eligible"] is True
    assert pair["cash_required_cny"] == 9_500.0
    assert pair["earnings_events"] == earnings_events
    pd.testing.assert_frame_equal(candidates, original_candidates)


def test_combo_yield_pair_preserves_funding_put_earnings_evidence(
    tmp_path: Path,
) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C112_EARNINGS",
        strike=112.0,
        delta=0.15,
    )
    earnings_evidence = {
        "earnings_evidence_status": "ready",
        "earnings_reason_code": None,
        "earnings_policy_version": "earnings_near_expiry.v1",
        "earnings_window_days": 6,
        "earnings_market_date": "2026-05-06",
        "earnings_hard_window_start": "2026-06-13",
        "earnings_hard_window_end": "2026-06-19",
        "earnings_hard_coverage_status": "complete",
        "earnings_hard_reason_codes": [],
        "earnings_hard_failed_intervals": [],
        "earnings_soft_window_start": "2026-05-06",
        "earnings_soft_window_end": "2026-06-12",
        "earnings_soft_coverage_status": "complete",
        "earnings_soft_reason_codes": [],
        "earnings_soft_failed_intervals": [],
        "earnings_has_event": False,
        "earnings_blocking_has_event": False,
        "earnings_event_dates": "",
        "earnings_blocking_event_dates": "",
        "earnings_nonblocking_event_dates": "",
        "earnings_events": [],
        "earnings_blocking_events": [],
        "earnings_nonblocking_events": [],
        "earnings_snapshot_hash": "e" * 64,
        "earnings_artifact_path": "output_shared/earnings/NVDA.json",
    }

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(
            dte=44,
            funding_put_eligible=True,
            **earnings_evidence,
        ),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg=_sell_put_cfg(),
    )

    assert len(pairs) == 1
    pair = pairs.iloc[0]
    for key, expected in earnings_evidence.items():
        assert pair[key] == expected


def test_combo_yield_selects_best_call_and_builds_rank_shadow(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import (
        build_combo_yield_rank_shadow,
        find_sell_put_combo_yield_pairs,
        select_best_combo_yield_pairs,
    )

    calls = pd.concat(
        [
            _nvda_call_frame(
                bid=1.4, ask=1.5, last_price=1.45, mid=1.45, implied_volatility=0.40
            ),
            _nvda_call_frame(
                contract_symbol="NVDA_C112",
                strike=112,
                bid=0.95,
                ask=1.0,
                last_price=0.98,
                mid=0.975,
                volume=70,
                open_interest=1200,
                implied_volatility=0.39,
                delta=0.24,
            ),
        ],
        ignore_index=True,
    )
    df = _nvda_put_frame()
    _write_nvda_pair_csv(tmp_path, puts=df, calls=calls)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=df,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg={
            "enabled": True,
            "min_dte": 20,
            "max_dte": 90,
            "call": {
                "min_delta": 0.10,
                "max_delta": 0.45,
            },
            "min_net_credit_retention": 0.0,
            "min_open_interest": 100,
            "min_volume": 5,
            "max_combo_spread_ratio": 0.50,
        },
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 90},
    )
    selected = select_best_combo_yield_pairs(pairs)
    shadow = build_combo_yield_rank_shadow(pairs)

    assert len(selected) == 1
    assert selected.iloc[0]["call_contract_symbol"] == "NVDA_C112"
    assert int(selected.iloc[0]["call_candidate_count"]) == 2
    assert shadow.loc[shadow["baseline_selected"], "call_contract_symbol"].tolist() == ["NVDA_C112"]
    assert shadow.loc[shadow["shadow_selected"], "call_contract_symbol"].tolist() == ["NVDA_C110"]
    assert shadow["rank_changed"].all()
    row = selected.iloc[0]
    assert round(float(row["upside_only_scenario_score"]), 4) > 0.03
    assert float(row["scenario_score"]) < float(row["upside_only_scenario_score"])
    assert round(float(row["expected_move"]), 1) == 14.1
    assert int(row["call_candidate_count"]) == 2
    assert float(row["put_only_breakeven"]) < float(row["combo_breakeven"])
    assert float(row["downside_breakeven_penalty"]) > 0
    assert float(row["lottery_budget_ratio"]) > 0
    assert float(row["call_payoff_multiple_at_2_0_sigma"]) > float(
        row["call_payoff_multiple_at_1_5_sigma"]
    )


def test_combo_yield_does_not_require_iv_for_funding_decision(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    calls = _nvda_call_frame()
    # This case is about a call leg with no implied volatility at all.
    df = _nvda_put_frame().drop(columns=["implied_volatility"])
    _write_nvda_pair_csv(tmp_path, puts=df, calls=calls)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=df,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(min_open_interest=100, min_volume=5, call={"max_delta": 0.45}),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert len(pairs) == 1
    row = pairs.iloc[0]
    assert row["expected_move"] is None
    assert row["call_payoff_multiple_at_1_5_sigma"] is None
    assert row["call_payoff_multiple_at_2_0_sigma"] is None
    assert bool(row["funding_accepted"]) is True


def test_combo_yield_rejects_unfunded_call_by_default(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    calls = _nvda_call_frame(bid=3.9, ask=4.0, mid=3.95, implied_volatility=0.40)
    df = _nvda_put_frame()
    _write_nvda_pair_csv(tmp_path, puts=df, calls=calls)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=df,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert pairs.empty


def test_combo_yield_accepts_premium_funded_call_with_clear_upside(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    calls = _nvda_call_frame(
        contract_symbol="NVDA_C110_LOW",
        mid=0.245,
        implied_volatility=0.40,
        delta=0.20,
    )
    df = _nvda_put_frame()
    _write_nvda_pair_csv(tmp_path, puts=df, calls=calls)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=df,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert len(pairs) == 1
    row = pairs.iloc[0]
    assert bool(row["funding_accepted"]) is True
    assert row["call_contract_symbol"] == "NVDA_C110_LOW"
    assert float(row["call_cost_to_put_credit"]) <= 1.0
    assert float(row["upside_lift_to_call_cost"]) >= 1.5
    assert float(row["upside_lift_to_put_credit"]) >= 0.5
    assert float(row["annualized_net_credit_yield"]) >= 0.08
    assert float(row["premium_funding_score"]) > 0
    assert "yield_enhancement_mode" not in row
    assert row["derived_from_sell_put_strategy"] == "insurance_underwriting"


def test_combo_yield_does_not_inherit_underwriting_call_funding(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C112",
        strike=112.0,
        bid=0.95,
        ask=1.0,
        implied_volatility=0.80,
        delta=0.20,
    )

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44, implied_volatility=0.80),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert len(pairs) == 1
    assert float(pairs.iloc[0]["net_credit_retention"]) >= 0.60


def test_combo_yield_underwriting_requires_min_annualized_net_credit(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C112_LOW_CARRY",
        strike=112.0,
        bid=2.75,
        ask=2.80,
        implied_volatility=0.80,
        delta=0.20,
    )
    base_cfg = {
        "enabled": True,
        "min_open_interest": 100,
        "min_volume": 5,
        "min_net_credit_retention": 0.0,
    }
    sell_put_cfg = {"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60}

    rejected = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44, implied_volatility=0.80),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=base_cfg,
        sell_put_cfg=sell_put_cfg,
    )
    accepted = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44, implied_volatility=0.80),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg={**base_cfg, "min_net_credit_annualized": 0.0},
        sell_put_cfg=sell_put_cfg,
    )

    assert rejected.empty
    assert rejected.attrs["reject_counts"]["annualized_net_credit_yield"] == 1
    rejected_diagnostics = rejected.attrs["pair_diagnostics"]
    rejected_pair = rejected_diagnostics.loc[rejected_diagnostics["diagnostic_scope"] == "pair"].iloc[0]
    assert rejected_pair["put_contract_symbol"] == "NVDA_P95"
    assert rejected_pair["call_contract_symbol"] == "NVDA_C112_LOW_CARRY"
    assert "annualized_net_credit_yield" in rejected_pair["reject_reasons"]
    assert float(rejected_pair["annualized_net_credit_yield"]) < 0.08
    assert float(rejected_pair["policy_min_net_credit_annualized"]) == 0.08
    assert len(accepted) == 1
    assert float(accepted.iloc[0]["annualized_net_credit_yield"]) < 0.08


def test_combo_yield_policy_accepts_income_upside_pair(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C112",
        strike=112.0,
        bid=0.24,
        ask=0.25,
        implied_volatility=0.80,
        delta=0.15,
    )

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44, implied_volatility=0.80),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert len(pairs) == 1
    row = pairs.iloc[0]
    assert "yield_enhancement_mode" not in row
    assert row["derived_from_sell_put_strategy"] == "insurance_underwriting"
    assert float(row["call_cost_to_put_credit"]) <= 0.20
    assert float(row["net_credit_retention"]) >= 0.80
    assert float(row["annualized_net_credit_yield"]) >= 0.08


def test_combo_yield_aggregates_call_prefilter_rejections(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(tmp_path, dte=44, delta=0.40)
    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg={"enabled": True},
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert pairs.empty
    assert pairs.attrs["reject_counts"] == {
        "call_delta_above_max": 1,
        "call_expiration_unavailable": 1,
    }
    diagnostics = pairs.attrs["pair_diagnostics"]
    call_reject = diagnostics.loc[diagnostics["diagnostic_scope"] == "call"].iloc[0]
    assert call_reject["call_contract_symbol"] == "NVDA_C110"
    assert call_reject["reject_reasons"] == "call_delta_above_max"
    assert float(call_reject["call_delta"]) == 0.40
    assert float(call_reject["policy_call_max_delta"]) == 0.35
    put_join_reject = diagnostics.loc[diagnostics["diagnostic_stage"] == "pair_join"].iloc[0]
    assert put_join_reject["put_contract_symbol"] == "NVDA_P95"
    assert put_join_reject["reject_reasons"] == "call_expiration_unavailable"


@pytest.mark.parametrize(
    ("put_strike", "sell_put_overrides", "reason"),
    [
        (95.0, {"min_strike": 96.0}, "put_strike_below_min"),
        (101.0, {}, "put_strike_above_max"),
    ],
)
def test_combo_yield_put_leg_strike_rejects_name_violated_bound(
    tmp_path: Path,
    put_strike: float,
    sell_put_overrides: dict[str, object],
    reason: str,
) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    puts = _nvda_put_frame(
        strike=put_strike,
        contract_symbol=f"NVDA_P{int(put_strike)}",
    )
    calls = _nvda_call_frame()
    _write_nvda_pair_csv(tmp_path, puts=puts, calls=calls)
    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=puts,
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg=_sell_put_cfg(**sell_put_overrides),
    )

    assert pairs.empty
    assert pairs.attrs["reject_counts"] == {reason: 1}
    diagnostics = pairs.attrs["pair_diagnostics"]
    put_reject = diagnostics.loc[diagnostics["diagnostic_scope"] == "put"].iloc[0]
    assert put_reject["reject_reasons"] == reason


def test_combo_yield_pair_filter_inherits_sell_put_dte(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(tmp_path, dte=10)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=10),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 7, "max_dte": 45},
    )

    assert len(pairs) == 1
    assert int(pairs.iloc[0]["dte"]) == 10


def test_combo_yield_retention_is_the_only_call_cost_constraint(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs
    from src.application.combo_yield_config import resolve_combo_yield_cfg

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C105_DEBIT",
        strike=105.0,
        bid=3.19,
        ask=3.20,
        implied_volatility=0.80,
        delta=0.45,
    )
    cfg = resolve_combo_yield_cfg(
        {
            "combo_yield": {
                "enabled": True,
                "min_net_credit_annualized": None,
                "min_net_credit_retention": 0.60,
                "min_open_interest": 100,
                "min_volume": 5,
                "call": {"min_delta": 0.10, "max_delta": 0.45},
            }
        }
    )
    cfg = resolve_combo_yield_cfg({"combo_yield": cfg})

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=cfg,
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert pairs.empty


def test_combo_yield_retention_allows_positive_credit_with_low_retention(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs
    from src.application.combo_yield_config import resolve_combo_yield_cfg

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C105_RETENTION",
        strike=105.0,
        bid=2.54,
        ask=2.55,
        implied_volatility=0.80,
        delta=0.45,
    )
    cfg = resolve_combo_yield_cfg(
        {
            "combo_yield": {
                "enabled": True,
                "min_net_credit_annualized": None,
                "min_net_credit_retention": 0.10,
                "min_open_interest": 100,
                "min_volume": 5,
                "call": {"min_delta": 0.10, "max_delta": 0.45},
            }
        }
    )

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=cfg,
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )

    assert len(pairs) == 1
    row = pairs.iloc[0]
    assert row["call_contract_symbol"] == "NVDA_C105_RETENTION"
    assert float(row["net_credit"]) > 0.0
    assert float(row["net_credit_retention"]) >= 0.10
    assert float(row["net_credit_retention"]) < 0.60


def test_combo_yield_exposes_put_only_counterfactual_and_tail_payoff(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(
        tmp_path,
        dte=44,
        contract_symbol="NVDA_C112_COUNTERFACTUAL",
        strike=112.0,
        bid=0.24,
        ask=0.25,
        implied_volatility=0.80,
        delta=0.15,
    )
    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(
            dte=44,
            implied_volatility=0.80,
            funding_put_eligible=True,
            funding_put_min_annualized_return=0.10,
            put_only_annualized_net_return=0.14,
            annualized_net_return_on_cash_basis=0.14,
        ),
        symbol="NVDA",
        input_root=tmp_path,
        combo_yield_cfg=_combo_yield_cfg(),
        sell_put_cfg=_sell_put_cfg(),
    )

    assert len(pairs) == 1
    row = pairs.iloc[0]
    multiplier = float(row["multiplier"])
    call_cost = float(row["call_total_cost"])
    put_credit = float(row["put_only_net_credit"])
    expected_move = float(row["expected_move"])
    expected_1_5 = max(float(row["spot"]) + 1.5 * expected_move - float(row["call_strike"]), 0.0)
    expected_1_5 = expected_1_5 * multiplier / call_cost
    expected_2_0 = max(float(row["spot"]) + 2.0 * expected_move - float(row["call_strike"]), 0.0)
    expected_2_0 = expected_2_0 * multiplier / call_cost

    assert float(row["put_only_net_credit"]) == float(row["put_net_credit"])
    assert bool(row["funding_put_eligible"]) is True
    assert float(row["funding_put_min_annualized_return"]) == 0.10
    assert float(row["put_only_annualized_net_return"]) == 0.14
    assert float(row["combo_breakeven"]) == float(row["downside_breakeven"])
    assert abs(
        float(row["combo_breakeven"])
        - float(row["put_only_breakeven"])
        - float(row["downside_breakeven_penalty"])
    ) < 2e-6
    assert abs(float(row["lottery_budget_ratio"]) - call_cost / put_credit) < 1e-6
    assert abs(float(row["residual_premium_ratio"]) - float(row["combo_net_credit"]) / put_credit) < 1e-6
    assert abs(float(row["call_payoff_multiple_at_1_5_sigma"]) - expected_1_5) < 1e-6
    assert abs(float(row["call_payoff_multiple_at_2_0_sigma"]) - expected_2_0) < 1e-6


def test_combo_yield_shadow_rank_tolerates_missing_expected_move() -> None:
    from src.application.sell_put_call_helper import build_combo_yield_rank_shadow

    rows = pd.DataFrame(
        [
            _shadow_rank_row(),
            _shadow_rank_row(
                call_contract_symbol="NVDA_C115",
                premium_funding_score=1.1,
                net_credit_retention=0.85,
                call_cost_to_put_credit=0.15,
                call_delta=0.10,
                call_spread_ratio=0.08,
                call_open_interest=800,
                combo_spread_ratio=0.12,
                annualized_net_credit_yield=0.10,
                residual_premium_ratio=0.85,
            ),
        ]
    )

    shadow = build_combo_yield_rank_shadow(rows)

    assert shadow.loc[shadow["baseline_selected"], "call_contract_symbol"].tolist() == ["NVDA_C115"]
    assert shadow.loc[shadow["shadow_selected"], "call_contract_symbol"].tolist() == ["NVDA_C110"]


def test_combo_yield_shadow_rank_orders_selected_pairs_by_put_quality() -> None:
    from src.application.sell_put_call_helper import build_combo_yield_rank_shadow

    rows = pd.DataFrame(
        [
            _shadow_rank_row(
                premium_funding_score=2.0,
                call_payoff_multiple_at_1_5_sigma=2.0,
                call_payoff_multiple_at_2_0_sigma=5.0,
                put_only_annualized_net_return=0.14,
                put_only_period_net_return=0.14,
                annualized_net_credit_yield=0.10,
            ),
            _shadow_rank_row(
                put_contract_symbol="NVDA_P90",
                call_contract_symbol="NVDA_C112",
                call_payoff_multiple_at_1_5_sigma=2.0,
                call_payoff_multiple_at_2_0_sigma=5.0,
                put_assignment_margin_pct=0.10,
                put_only_annualized_net_return=0.12,
                put_only_period_net_return=0.12,
                annualized_net_credit_yield=0.10,
            ),
        ]
    )

    shadow = build_combo_yield_rank_shadow(rows)
    baseline_order = shadow.dropna(subset=["baseline_rank"]).sort_values("baseline_rank")
    shadow_order = shadow.dropna(subset=["shadow_rank"]).sort_values("shadow_rank")

    assert baseline_order["put_contract_symbol"].tolist() == ["NVDA_P90", "NVDA_P95"]
    assert shadow_order["put_contract_symbol"].tolist() == ["NVDA_P95", "NVDA_P90"]
    assert shadow["rank_changed"].all()


def test_combo_yield_rank_shadow_emits_nullable_int_ranks() -> None:
    from src.application.sell_put_call_helper import build_combo_yield_rank_shadow

    rows = pd.DataFrame(
        [
            _shadow_rank_row(
                symbol="NVDA",
                candidate_pair_id="combo_yield:NVDA:NVDA_P100:NVDA_C110",
                put_contract_symbol="NVDA_P100",
                premium_funding_score=0.9,
                net_credit_retention=0.80,
                call_cost_to_put_credit=0.20,
                call_delta=0.18,
                call_spread_ratio=0.12,
                call_payoff_multiple_at_1_5_sigma=1.8,
                call_payoff_multiple_at_2_0_sigma=4.0,
                put_only_annualized_net_return=0.14,
                combo_spread_ratio=0.20,
                annualized_net_credit_yield=0.09,
                residual_premium_ratio=0.80,
            ),
            _shadow_rank_row(
                symbol="NVDA",
                candidate_pair_id="combo_yield:NVDA:NVDA_P100:NVDA_C115",
                put_contract_symbol="NVDA_P100",
                call_contract_symbol="NVDA_C115",
                premium_funding_score=1.1,
                net_credit_retention=0.88,
                call_cost_to_put_credit=0.12,
                call_delta=0.10,
                call_spread_ratio=0.08,
                call_open_interest=900,
                call_payoff_multiple_at_1_5_sigma=1.0,
                call_payoff_multiple_at_2_0_sigma=3.0,
                put_only_annualized_net_return=0.14,
                annualized_net_credit_yield=0.11,
                residual_premium_ratio=0.88,
            ),
        ]
    )
    shadow = build_combo_yield_rank_shadow(rows)

    assert str(shadow["baseline_rank"].dtype) == "Int64"
    assert str(shadow["shadow_rank"].dtype) == "Int64"
    records = shadow.to_dict("records")
    assert any(record["baseline_rank"] is None for record in records)
    assert any(record["shadow_rank"] is None for record in records)
    for record in records:
        for field in ("baseline_rank", "shadow_rank"):
            value = record[field]
            assert value is None or (isinstance(value, int) and not isinstance(value, bool))


def test_combo_yield_rejects_crossed_call_quote(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    _write_single_call(tmp_path, dte=44, bid=1.20, ask=1.00)

    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44),
        symbol="NVDA",
        input_root=tmp_path,
        # Deliberately no liquidity gates: only the crossed quote may reject this pair.
        combo_yield_cfg={
            "enabled": True,
            "call": {"min_delta": 0.10, "max_delta": 0.45},
        },
        sell_put_cfg=_sell_put_cfg(),
    )

    assert pairs.empty
    assert pairs.attrs["reject_counts"] == {
        "call_expiration_unavailable": 1,
        "option_ask_below_bid": 1,
    }


def test_combo_yield_required_data_read_error_is_not_an_empty_universe(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs

    parsed = tmp_path / "parsed"
    parsed.mkdir(parents=True)
    (parsed / "NVDA_required_data.csv").write_bytes(b"\xff")

    with pytest.raises(RuntimeError, match="failed to read Combo Yield required-data"):
        find_sell_put_combo_yield_pairs(
            df_candidates=_single_put_df(dte=44),
            symbol="NVDA",
            input_root=tmp_path,
            combo_yield_cfg={"enabled": True},
            sell_put_cfg={"enabled": True, "min_dte": 20, "max_dte": 60},
        )


def test_combo_yield_pair_metrics_only_catches_recognized_input_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from domain.domain.engine import CandidateCalculationError
    from src.application import sell_put_call_helper as helper

    _write_single_call(
        tmp_path,
        dte=44,
        snapshot_received_at_utc="2026-05-06T13:59:00Z",
    )
    kwargs = {
        "df_candidates": _single_put_df(
            dte=44,
            snapshot_received_at_utc="2026-05-06T13:59:00Z",
        ),
        "symbol": "NVDA",
        "input_root": tmp_path,
        "combo_yield_cfg": {"enabled": True},
        "sell_put_cfg": {"enabled": True, "min_dte": 20, "max_dte": 60},
        "now_utc": datetime(2026, 5, 6, 14, 0, tzinfo=timezone.utc),
    }

    monkeypatch.setattr(
        helper,
        "_build_pair_row",
        lambda **_kwargs: (_ for _ in ()).throw(
            CandidateCalculationError(
                "evidence_unavailable",
                "expected evidence gap",
            )
        ),
    )
    unavailable = helper.find_sell_put_combo_yield_pairs(**kwargs)
    diagnostics = helper.get_combo_yield_pair_diagnostics(unavailable)
    diagnostic = diagnostics.loc[
        diagnostics["diagnostic_stage"] == "pair_metrics"
    ].iloc[0]
    assert diagnostic["reject_reasons"] == "evidence_unavailable"
    assert diagnostic["evidence_status"] == "unavailable"

    monkeypatch.setattr(
        helper,
        "_build_pair_row",
        lambda **_kwargs: (_ for _ in ()).throw(
            ValueError("unexpected pair calculation failure")
        ),
    )
    with pytest.raises(ValueError, match="unexpected pair calculation failure"):
        helper.find_sell_put_combo_yield_pairs(**kwargs)


def test_combo_yield_rank_uses_retention_then_delta_not_premium_score() -> None:
    from domain.domain.engine.combo_yield import (
        rank_combo_yield_rows,
        combo_yield_rank_key,
    )

    higher_premium_lower_retention = {
        "funding_accepted": True,
        "premium_funding_score": 5.0,
        "net_credit_retention": 0.61,
        "call_delta": 0.10,
        "put_open_interest": 100,
        "call_open_interest": 100,
        "put_assignment_margin_pct": 0.10,
        "combo_spread_ratio": 0.20,
    }
    lower_premium_higher_retention = {
        "funding_accepted": True,
        "premium_funding_score": 1.0,
        "net_credit_retention": 0.80,
        "call_delta": 0.10,
        "put_open_interest": 100,
        "call_open_interest": 100,
        "put_assignment_margin_pct": 0.10,
        "combo_spread_ratio": 0.20,
    }

    key_high = combo_yield_rank_key(higher_premium_lower_retention)
    key_low = combo_yield_rank_key(lower_premium_higher_retention)
    assert key_high > key_low

    ranked = rank_combo_yield_rows(
        [higher_premium_lower_retention, lower_premium_higher_retention]
    )
    assert ranked[0]["net_credit_retention"] == 0.80


@pytest.mark.parametrize("delta,accepted", [(0.15, True), (0.35, True), (0.149, False), (0.351, False), (None, False), (float("nan"), False), (float("inf"), False)])
def test_combo_long_call_default_delta_window(tmp_path: Path, delta, accepted) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs
    _write_single_call(tmp_path, dte=44, delta=delta)
    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44), symbol="NVDA", input_root=tmp_path,
        combo_yield_cfg={"enabled": True},
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )
    assert (not pairs.empty) is accepted


def test_combo_long_call_delta_override_reaches_scan(tmp_path: Path) -> None:
    from src.application.sell_put_call_helper import find_sell_put_combo_yield_pairs
    _write_single_call(tmp_path, dte=44, delta=0.45)
    pairs = find_sell_put_combo_yield_pairs(
        df_candidates=_single_put_df(dte=44), symbol="NVDA", input_root=tmp_path,
        combo_yield_cfg={"enabled": True, "call": {"min_delta": 0.4, "max_delta": 0.5}},
        sell_put_cfg={"enabled": True, "strategy": "insurance_underwriting", "min_dte": 20, "max_dte": 60},
    )
    assert len(pairs) == 1
