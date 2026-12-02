from __future__ import annotations

from decimal import Decimal
import pytest

from domain.domain.candidate_defaults import DEFAULT_SELL_PUT_WINDOW, default_max_abs_delta
from domain.domain.engine.candidate_engine import evaluate_opening_candidate_policy
from domain.domain.insurance_underwriting import InsuranceUnderwritingConfig
from domain.domain.performance.models import MetricStatus
from domain.domain.strategy_membership import OptionStrategyMembership
from domain.domain.performance.weighted_reducer import (
    WeightedOptionFact,
    _aggregate_bundle,
)
from domain.domain.risk_capacity import (
    compute_sell_put_effective_cash,
    normalize_cross_currency_fx_haircut_pct,
)
from domain.domain.strategy_core import (
    PutCapacityInputs,
    _restore_strategy,
    calculate_capacity,
    resolve_strategy,
)
from scripts.guardrails_check import _has_forbidden_delta_win_rate_claim
from src.application.bot.control.renderer import _canonical_cash_distribution_lines
from src.application.ledger.api import build_shared_cash_capacity_fact
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates


def _fact(
    *,
    fact_id: str,
    open_lot_id: str,
    state: str = "terminated",
    terminal_kind: str | None = "buy_to_close",
    contracts: int = 1,
    net_cash: Decimal | None = Decimal("100.00"),
    win: bool | None = True,
    win_eligible: bool = True,
    cash_missing: tuple[str, ...] = (),
) -> WeightedOptionFact:
    return WeightedOptionFact(
        fact_id=fact_id,
        open_lot_id=open_lot_id,
        open_event_id=f"open-{open_lot_id}",
        terminal_event_id=f"term-{fact_id}" if state == "terminated" else None,
        account="lx",
        broker="futu",
        symbol="NVDA",
        currency="USD",
        membership=OptionStrategyMembership(
            strategy="sell_put",
            leg_type="sell_put",
            parent_universe="csp",
            strategy_group_id=None,
        ),
        opened_at_ms=1_700_000_000_000,
        terminal_at_ms=1_700_500_000_000 if state == "terminated" else None,
        expiration_ymd="2026-12-18",
        terminal_kind=terminal_kind,
        state=state,
        strike=Decimal("100"),
        multiplier=Decimal("100"),
        contracts=contracts,
        opening_option_cash=Decimal("200"),
        opening_actual_fee=Decimal("2") if not cash_missing else None,
        terminal_option_cash=Decimal("-100") if state == "terminated" else None,
        terminal_actual_fee=Decimal("2") if state == "terminated" and not cash_missing else None,
        option_net_cashflow=net_cash,
        occupied_capital=Decimal("10000"),
        capital_days=Decimal("50000"),
        win_eligible=win_eligible,
        win=win,
        status=MetricStatus.PARTIAL if cash_missing else MetricStatus.OBSERVED,
        missing=cash_missing,
        cash_missing=cash_missing,
    )


def test_cash_distribution_decoupled_from_lifecycle_win_merges_split_lots_and_guards_partial() -> None:
    facts = [
        # Assigned Short Put: lifecycle win=False, but net option cashflow is +300 -> cash profit!
        _fact(
            fact_id="f-assigned",
            open_lot_id="lot-assigned",
            terminal_kind="assignment",
            contracts=1,
            net_cash=Decimal("300.00"),
            win=False,
        ),
        # Split-lot partial close loss: two slices of the SAME open_lot_id (-120 and -180 -> single lot -300!)
        _fact(
            fact_id="f-split-1",
            open_lot_id="lot-split",
            terminal_kind="buy_to_close",
            contracts=1,
            net_cash=Decimal("-120.00"),
            win=False,
        ),
        _fact(
            fact_id="f-split-2",
            open_lot_id="lot-split",
            terminal_kind="buy_to_close",
            contracts=2,
            net_cash=Decimal("-180.00"),
            win=False,
        ),
        # Open leg in opening_cohort -> MUST be excluded from realized cash distribution!
        _fact(
            fact_id="f-open",
            open_lot_id="lot-open",
            state="open",
            terminal_kind=None,
            contracts=2,
            net_cash=Decimal("250.00"),
            win=None,
            win_eligible=False,
        ),
    ]
    bundle = _aggregate_bundle(facts, statistic_days=Decimal("30"))
    # Lifecycle win rate unchanged: 0 wins / 4 eligible contracts
    assert bundle["sell_option_win_rate"]["winning_contracts"] == 0
    assert bundle["sell_option_win_rate"]["eligible_contracts"] == 4

    dist = bundle["sell_option_cash_distribution"]
    assert dist["status"] == MetricStatus.OBSERVED
    usd = dist["by_currency"]["USD"]
    assert usd["lot_count"] == 2
    assert usd["winning_lots"] == 1
    assert usd["losing_lots"] == 1
    assert usd["excluded_open_contracts"] == 2
    assert usd["max_single_loss"] == Decimal("-300.00")
    assert usd["avg_win_per_contract"] == Decimal("300.00")
    assert usd["avg_loss_per_contract"] == Decimal("100.00")  # 300 loss / 3 contracts
    assert usd["payoff_ratio"] == Decimal("3.0000")
    assert usd["zero_losses_confirmed"] is False

    rendered = _canonical_cash_distribution_lines(
        {
            "status": "observed",
            "disclaimer": dist["disclaimer"],
            "by_currency": {
                "USD": {
                    "status": "observed",
                    "lot_count": 2,
                    "payoff_ratio": 3.0,
                    "avg_win_per_contract": 300.0,
                    "avg_loss_per_contract": 100.0,
                    "max_single_loss": -300.0,
                    "zero_losses_confirmed": False,
                }
            },
        },
        label="卖方期权现金盈亏分布",
    )
    assert len(rendered) == 1
    assert "盈亏比 3.0" in rendered[0]
    assert "最大单笔亏损 -300.0" in rendered[0]
    assert "不含指派后正股持有损益" in rendered[0]

    # Missing fee/cash evidence -> status=PARTIAL and NEVER confirms zero losses!
    partial_bundle = _aggregate_bundle(
        [
            _fact(fact_id="f-ok", open_lot_id="lot-ok", net_cash=Decimal("100.00")),
            _fact(fact_id="f-miss", open_lot_id="lot-miss", net_cash=None, cash_missing=("fee_missing",)),
        ],
        statistic_days=Decimal("30"),
    )
    p_dist = partial_bundle["sell_option_cash_distribution"]
    assert p_dist["status"] == MetricStatus.PARTIAL
    assert p_dist["by_currency"]["USD"]["zero_losses_confirmed"] is False


def test_guardrails_bans_1_minus_delta_win_rate_claim_but_allows_negation() -> None:
    assert _has_forbidden_delta_win_rate_claim("使用 1 - |Delta| 作为策略胜率参考") is True
    assert _has_forbidden_delta_win_rate_claim("1-|Delta| win rate is 80%") is True
    assert _has_forbidden_delta_win_rate_claim("严禁把 1 - |Delta| 表述为胜率") is False
    assert _has_forbidden_delta_win_rate_claim("1 - |Delta| 不是真实胜率") is False


def test_optional_concentration_caps_preserve_021_identity_hash_and_enforce_hard_reject() -> None:
    baseline = resolve_strategy(
        mode="put",
        config=InsuranceUnderwritingConfig(
            min_dte=DEFAULT_SELL_PUT_WINDOW.min_dte,
            max_dte=DEFAULT_SELL_PUT_WINDOW.max_dte,
            max_abs_delta=default_max_abs_delta("put"),
        ),
        account="lx",
        market="us",
    )
    ident = baseline.identity
    assert ident["policy_kind"] == "baseline"
    assert "max_symbol_concentration_after" not in ident["effective_parameters"]
    assert "max_total_short_put_concentration_after" not in ident["effective_parameters"]
    # Round-trip restore of identity omitting both optional fields passes exact hash check
    restored = _restore_strategy(ident)
    assert restored.config.max_symbol_concentration_after is None
    assert restored.identity["effective_policy_hash"] == ident["effective_policy_hash"]

    # Non-None cap -> custom policy_kind + included in effective_parameters + hard policy reject
    capped = resolve_strategy(
        mode="put",
        config=InsuranceUnderwritingConfig(
            min_dte=14,
            max_dte=60,
            max_symbol_concentration_after=0.25,
            max_total_short_put_concentration_after=0.60,
        ),
        account="lx",
        market="us",
    )
    assert capped.identity["policy_kind"] == "custom"
    assert capped.identity["effective_parameters"]["max_symbol_concentration_after"] == 0.25
    assert _restore_strategy(capped.identity).config.max_symbol_concentration_after == 0.25

    row = {
        "symbol": "NVDA",
        "contract_symbol": "US.NVDA261218P100000",
        "dte": 30,
        "strike": 100.0,
        "spot": 115.0,
        "annualized_net_return_on_cash_basis": 0.25,
        "net_income_cny": 1000.0,
        "spread_ratio": 0.05,
        "iv_rv_ratio": 1.3,
        "iv_minus_rv": 0.10,
        "delta": -0.25,
        "max_new_contracts": 1,
        "symbol_concentration_after": 0.30,
        "option_market_concentration_after": 0.65,
    }
    decision = evaluate_opening_candidate_policy(
        row,
        mode="put",
        max_symbol_concentration_after=0.25,
        max_total_short_put_concentration_after=0.60,
        require_earnings_evidence=False,
    )
    assert decision["accepted"] is False
    reasons = {r["reason"] for r in decision["rejects"]}
    assert "risk_symbol_concentration_cap" in reasons
    assert "risk_total_short_put_concentration_cap" in reasons

    # Missing concentration evidence while cap is active -> fail closed
    row_missing = {k: v for k, v in row.items() if "concentration" not in k}
    dec_missing = evaluate_opening_candidate_policy(
        row_missing,
        mode="put",
        max_symbol_concentration_after=0.25,
        require_earnings_evidence=False,
    )
    assert dec_missing["accepted"] is False
    assert any(r["reason"] == "risk_concentration_evidence_unavailable" for r in dec_missing["rejects"])


def test_cross_currency_fx_haircut_discounts_only_positive_non_native_and_binds_wheel_hash() -> None:
    assert normalize_cross_currency_fx_haircut_pct(None) == 0.0
    assert normalize_cross_currency_fx_haircut_pct(0.10) == 0.10
    with pytest.raises(ValueError):
        normalize_cross_currency_fx_haircut_pct(0.60)
    with pytest.raises(ValueError):
        normalize_cross_currency_fx_haircut_pct(-0.01)

    converter = CurrencyConverter(ExchangeRates(usd_per_cny=1.0 / 7.0, cny_per_hkd=0.9))
    convert = lambda amt, src, dst: converter.convert(amt, from_ccy=src, to_ccy=dst)

    # Native USD 1000 + positive non-native CNY 7000 (=1000 USD) with 10% haircut -> 1000 + 900 = 1900 USD
    eff_pos = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 1000.0, "CNY": 7000.0},
        cash_secured_by_currency={},
        native_currency="USD",
        convert_currency=convert,
        cross_currency_fx_haircut_pct=0.10,
    )
    assert eff_pos.available is True
    assert eff_pos.cash_free == pytest.approx(1900.0)

    # Negative non-native CNY (-7000 = -1000 USD) MUST NOT be shrunk by haircut! 2000 - 1000 = 1000 USD
    eff_neg = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 2000.0, "CNY": 0.0},
        cash_secured_by_currency={"CNY": 7000.0},
        native_currency="USD",
        convert_currency=convert,
        cross_currency_fx_haircut_pct=0.10,
    )
    assert eff_neg.available is True
    assert eff_neg.cash_free == pytest.approx(1000.0)

    # Shared PutCapacityInputs propagates haircut identically
    cap = calculate_capacity(
        {"strike": 10.0, "multiplier": 100, "currency": "USD"},
        mode="put",
        capacity_inputs=PutCapacityInputs(
            cash_by_currency=(("USD", 1000.0), ("CNY", 7000.0)),
            cross_currency_fx_haircut_pct=0.10,
        ),
        exchange_rate_converter=converter,
    )
    assert cap["put_cash_free"] == pytest.approx(1900.0)
    assert cap["max_new_contracts"] == 1

    # Wheel capacity fact binds non-zero haircut into capacity_identity_hash
    base_portfolio = {
        "cash_by_currency": {"USD": 10000.0, "CNY": 7000.0},
        "cash_snapshot": {"status": "available", "source_observed_at": "2026-12-02T15:00:00Z"},
        "cash_source_observed_at": "2026-12-02T15:00:00Z",
        "capacity_authority": {"status": "available", "account": "lx"},
    }
    opt_ctx = {"context_status": "available", "decision_snapshot_status": "trusted", "decision_state_fingerprint": "f" * 64}
    fx_snap = {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}, "as_of": "2026-12-02"}
    fact_zero = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=base_portfolio,
        option_context=opt_ctx,
        wheel_read_model={},
        fx_snapshot=fx_snap,
    )
    fact_hc = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context={**base_portfolio, "cross_currency_fx_haircut_pct": 0.10},
        option_context=opt_ctx,
        wheel_read_model={},
        fx_snapshot=fx_snap,
    )
    assert "cross_currency_fx_haircut_pct" not in fact_zero
    assert fact_hc["cross_currency_fx_haircut_pct"] == 0.10
    assert fact_zero["capacity_identity_hash"] != fact_hc["capacity_identity_hash"]
