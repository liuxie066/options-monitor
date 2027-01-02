"""Property-based invariant tests (INV-1 through INV-7) for cash & share capacity domains.

Direct import of ``hypothesis`` is intentional: missing dev dependency must fail loudly.
Storage (including Hypothesis local constants cache) is redirected to the OS temp directory
so no ``.hypothesis/`` artifacts are ever created inside the repository checkout.
"""

from __future__ import annotations

from decimal import Decimal
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Iterable, Mapping

_UID_SUFFIX = str(os.getuid()) if hasattr(os, "getuid") else "user"
_HYPOTHESIS_STORAGE_DIR = Path(
    (os.environ.get("HYPOTHESIS_STORAGE_DIRECTORY") or "").strip()
    or str(Path(tempfile.gettempdir()) / f"options-monitor-hypothesis-{_UID_SUFFIX}")
)
if not (os.environ.get("HYPOTHESIS_STORAGE_DIRECTORY") or "").strip():
    os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = str(_HYPOTHESIS_STORAGE_DIR)

from hypothesis import example, given, settings, strategies as st  # noqa: E402
from hypothesis.configuration import set_hypothesis_home_dir  # noqa: E402
from hypothesis.database import DirectoryBasedExampleDatabase  # noqa: E402
import pytest  # noqa: E402

from domain.domain.cash_occupancy import (  # noqa: E402
    classify_cash_secured_availability,
    project_cash_occupancy,
)
from domain.domain.risk_capacity import (  # noqa: E402
    _convert_foreign_cash_contribution,
    allocate_opening_share_capacity,
    allocate_wheel_put_cash_capacity,
    compute_sell_put_cash_capacity,
    compute_sell_put_effective_cash,
    exact_put_contract_requirement,
    exact_whole_contracts_affordable,
    normalize_cross_currency_fx_haircut_pct,
    revalidate_opening_share_coverage,
    split_layered_cash_for_capacity,
    withdraw_opening_share_capacity_grants,
)

# Redirect Hypothesis home directory (example DB + constants cache) outside the repo.
set_hypothesis_home_dir(str(_HYPOTHESIS_STORAGE_DIR))

_DEFAULT_PROFILE = "om-default"
_LOCAL_DEEP_PROFILE = "local-deep"

settings.register_profile(
    _DEFAULT_PROFILE,
    derandomize=True,
    database=None,
    deadline=None,
    print_blob=True,
    max_examples=60,
)
settings.register_profile(
    _LOCAL_DEEP_PROFILE,
    derandomize=False,
    database=DirectoryBasedExampleDatabase(str(_HYPOTHESIS_STORAGE_DIR / "examples")),
    deadline=None,
    print_blob=True,
    max_examples=500,
)

_ENV_PROFILE = (os.environ.get("HYPOTHESIS_PROFILE") or "").strip()
if _ENV_PROFILE == _LOCAL_DEEP_PROFILE:
    settings.load_profile(_LOCAL_DEEP_PROFILE)
elif _ENV_PROFILE and _ENV_PROFILE != "default":
    settings.load_profile(_ENV_PROFILE)
else:
    settings.load_profile(_DEFAULT_PROFILE)


CURRENCIES = ("CNY", "HKD", "USD")
DEFAULT_SYMBOL_BY_CCY = {"CNY": "600519", "HKD": "0700.HK", "USD": "NVDA"}
# Exact terminating pairwise conversion ratios (CNY=1, HKD=0.8, USD=8.0).
EXACT_RATES_TO_CNY: dict[str, Decimal] = {
    "CNY": Decimal("1"),
    "HKD": Decimal("0.8"),
    "USD": Decimal("8"),
}


def _cents_to_float(cents: int) -> float:
    return float(Decimal(cents) / Decimal(100))


def _make_linear_fx(
    *,
    rates_to_cny: Mapping[str, Decimal] | None = None,
    missing_sources: Iterable[str] = (),
):
    rates = dict(rates_to_cny or EXACT_RATES_TO_CNY)
    missing = {ccy.upper() for ccy in missing_sources}

    def _convert(amount: float, source: str, target: str) -> float | None:
        src = source.upper()
        dst = target.upper()
        if src == dst:
            return float(amount)
        if src in missing or src not in rates or dst not in rates:
            return None
        return float(Decimal(str(amount)) * rates[src] / rates[dst])

    return _convert


def _opening_share_order_key(row: Mapping[str, Any], index: int) -> tuple[int, float, str, int]:
    is_wheel = 0 if str(row.get("strategy_family") or "").lower() == "wheel" else 1
    ts = row.get("assignment_at_ms")
    ts_val = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0.0
    lot_id = str(row.get("stock_lot_id") or "")
    return (is_wheel, ts_val, lot_id, index)


# ---------------------------------------------------------------------------
# INV-1: Futu layered split zero double-counting & single-currency isolation
#        never borrows positive foreign or positive aggregate balances.
# ---------------------------------------------------------------------------


@given(
    native=st.sampled_from(CURRENCIES),
    disp_ccy=st.sampled_from(CURRENCIES),
    cn_native_cents=st.integers(-5_000_000, 10_000_000),
    hk_native_cents=st.integers(-5_000_000, 10_000_000),
    us_native_cents=st.integers(-5_000_000, 10_000_000),
    agg_cents=st.integers(-5_000_000, 10_000_000),
    cn_sec_cents=st.integers(0, 2_000_000),
    hk_sec_cents=st.integers(0, 2_000_000),
    us_sec_cents=st.integers(0, 2_000_000),
)
@example(
    native="USD",
    disp_ccy="CNY",
    cn_native_cents=1_000_000,
    hk_native_cents=0,
    us_native_cents=100_000,
    agg_cents=1_500_000,
    cn_sec_cents=0,
    hk_sec_cents=0,
    us_sec_cents=0,
)
def test_inv1_futu_layered_split_zero_double_count_when_reconcilable(
    native: str,
    disp_ccy: str,
    cn_native_cents: int,
    hk_native_cents: int,
    us_native_cents: int,
    agg_cents: int,
    cn_sec_cents: int,
    hk_sec_cents: int,
    us_sec_cents: int,
) -> None:
    native_eff = {
        "CNY": _cents_to_float(cn_native_cents),
        "HKD": _cents_to_float(hk_native_cents),
        "USD": _cents_to_float(us_native_cents),
    }
    agg_totals = {disp_ccy: _cents_to_float(agg_cents)}
    combined = {
        ccy: float(
            Decimal(str(native_eff[ccy])) + Decimal(str(agg_totals.get(ccy, 0.0)))
        )
        for ccy in CURRENCIES
    }
    secured = {
        "CNY": _cents_to_float(cn_sec_cents),
        "HKD": _cents_to_float(hk_sec_cents),
        "USD": _cents_to_float(us_sec_cents),
    }
    ctx = {
        "portfolio_source_name": "futu",
        "cash_by_currency": combined,
        "cash_native_effective_by_currency": native_eff,
        "cash_aggregate_total_by_display_currency": agg_totals,
    }
    split_cash, split_agg = split_layered_cash_for_capacity(ctx)
    assert split_cash == native_eff
    assert split_agg == agg_totals

    # Irreconcilable cash_by_currency must fall back without splitting/double-counting.
    mismatched_combined = dict(combined)
    mismatched_combined[disp_ccy] = float(Decimal(str(mismatched_combined[disp_ccy])) + Decimal("1"))
    fallback_cash, fallback_agg = split_layered_cash_for_capacity(
        {**ctx, "cash_by_currency": mismatched_combined}
    )
    assert fallback_cash == mismatched_combined
    assert fallback_agg is None

    fx = _make_linear_fx()
    res_unsplit = compute_sell_put_effective_cash(
        cash_by_currency=combined,
        cash_secured_by_currency=secured,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=0.0,
    )
    res_split = compute_sell_put_effective_cash(
        cash_by_currency=split_cash,
        cash_secured_by_currency=secured,
        aggregate_cash_by_currency=split_agg,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=0.0,
    )
    assert res_split.available is True
    assert res_unsplit.available is True
    assert res_split.cash_free is not None and res_unsplit.cash_free is not None
    assert math.isclose(res_split.cash_free, res_unsplit.cash_free, rel_tol=1e-9, abs_tol=1e-6)


@st.composite
def _inv1_isolation_scenario(draw: st.DrawFn) -> dict[str, Any]:
    native = draw(st.sampled_from(CURRENCIES))
    others = [c for c in CURRENCIES if c != native]
    blocked = tuple(
        sorted(
            draw(
                st.lists(
                    st.sampled_from(others),
                    min_size=1,
                    max_size=len(others),
                    unique=True,
                )
            )
        )
    )
    native_cash = _cents_to_float(draw(st.integers(-500_000, 5_000_000)))
    native_secured = _cents_to_float(draw(st.integers(0, 1_000_000)))
    # Base non-native balances: may be negative (deficit) or non-negative,
    # while extra positive additions are applied only to non-negative positions so
    # we test borrowing positive cash (not erasing an existing deficit).
    base_cash: dict[str, float] = {native: native_cash}
    base_secured: dict[str, float] = {native: native_secured}
    extra_foreign: dict[str, float] = {}
    for ccy in others:
        base_net_cents = draw(st.integers(-200_000, 500_000))
        if ccy in blocked and base_net_cents < 0:
            # Keep blocked currency non-negative in base unless explicitly testing deficit;
            # negative blocked currency immediately fails closed either way.
            base_net_cents = abs(base_net_cents)
        base_cash[ccy] = _cents_to_float(base_net_cents)
        if base_net_cents >= 0:
            extra_foreign[ccy] = _cents_to_float(draw(st.integers(0, 5_000_000)))
    base_agg: dict[str, float] = {}
    extra_agg: dict[str, float] = {}
    for ccy in CURRENCIES:
        agg_cents = draw(st.integers(-200_000, 200_000))
        if agg_cents < 0:
            base_agg[ccy] = _cents_to_float(agg_cents)
        else:
            if agg_cents > 0:
                base_agg[ccy] = _cents_to_float(agg_cents)
            extra_agg[ccy] = _cents_to_float(draw(st.integers(0, 5_000_000)))
    # Always add positive aggregate in native display currency to target disp_ccy == native.
    if native in extra_agg and extra_agg[native] == 0.0:
        extra_agg[native] = _cents_to_float(draw(st.integers(100, 1_000_000)))
    required = draw(st.one_of(st.none(), st.integers(100, 5_000_000).map(_cents_to_float)))
    return {
        "native": native,
        "blocked": blocked,
        "base_cash": base_cash,
        "base_secured": base_secured,
        "base_agg": base_agg,
        "extra_foreign": extra_foreign,
        "extra_agg": extra_agg,
        "required": required,
    }


@given(scenario=_inv1_isolation_scenario())
@example(
    # L003 / CE-02 counterexample: HKD blocked, USD display positive aggregate +5000 must never be borrowed.
    scenario={
        "native": "USD",
        "blocked": ("HKD",),
        "base_cash": {"USD": 10_000.0, "HKD": 0.0, "CNY": 0.0},
        "base_secured": {"USD": 0.0},
        "base_agg": {},
        "extra_foreign": {"HKD": 50_000.0, "CNY": 20_000.0},
        "extra_agg": {"USD": 5_000.0},
        "required": 12_000.0,
    }
)
@example(
    # L003 / CE-02 counterexample (required=None): HKD blocked, USD display +5000 stays 10,000.
    scenario={
        "native": "USD",
        "blocked": ("HKD",),
        "base_cash": {"USD": 10_000.0, "HKD": 0.0, "CNY": 0.0},
        "base_secured": {"USD": 0.0},
        "base_agg": {},
        "extra_foreign": {"HKD": 50_000.0, "CNY": 20_000.0},
        "extra_agg": {"USD": 5_000.0},
        "required": None,
    }
)
@example(
    # CE-02 exact CNY counterexample: HKD blocked, CNY display aggregate +15000 must not be borrowed.
    scenario={
        "native": "CNY",
        "blocked": ("HKD",),
        "base_cash": {"CNY": 10_000.0, "USD": 1_000.0},
        "base_secured": {},
        "base_agg": {},
        "extra_foreign": {"USD": 5_000.0},
        "extra_agg": {"CNY": 15_000.0},
        "required": None,
    }
)
def test_inv1_blocked_isolation_never_borrows_positive_foreign_or_aggregate(
    scenario: dict[str, Any],
) -> None:
    fx = _make_linear_fx()
    base_res = compute_sell_put_effective_cash(
        cash_by_currency=scenario["base_cash"],
        cash_secured_by_currency=scenario["base_secured"],
        aggregate_cash_by_currency=scenario["base_agg"] or None,
        native_currency=scenario["native"],
        convert_currency=fx,
        cash_required_native=scenario["required"],
        blocked_currencies=scenario["blocked"],
    )

    aug_cash = dict(scenario["base_cash"])
    for ccy, delta in scenario["extra_foreign"].items():
        aug_cash[ccy] = float(Decimal(str(aug_cash.get(ccy, 0.0))) + Decimal(str(delta)))
    aug_agg = dict(scenario["base_agg"])
    for ccy, delta in scenario["extra_agg"].items():
        if delta > 0:
            aug_agg[ccy] = float(Decimal(str(aug_agg.get(ccy, 0.0))) + Decimal(str(delta)))

    aug_res = compute_sell_put_effective_cash(
        cash_by_currency=aug_cash,
        cash_secured_by_currency=scenario["base_secured"],
        aggregate_cash_by_currency=aug_agg or None,
        native_currency=scenario["native"],
        convert_currency=fx,
        cash_required_native=scenario["required"],
        blocked_currencies=scenario["blocked"],
    )

    if not base_res.available:
        assert aug_res.available is False
        assert aug_res.cash_free is None
    else:
        assert aug_res.available is True
        assert base_res.cash_free is not None and aug_res.cash_free is not None
        assert aug_res.cash_free <= base_res.cash_free + 1e-9
        assert math.isclose(aug_res.cash_free, base_res.cash_free, rel_tol=1e-9, abs_tol=1e-6)


# ---------------------------------------------------------------------------
# INV-2: Asymmetric fail-closed for missing FX on foreign deficits vs positives
# ---------------------------------------------------------------------------


@st.composite
def _inv2_deficit_scenario(draw: st.DrawFn) -> dict[str, Any]:
    native = draw(st.sampled_from(CURRENCIES))
    others = [c for c in CURRENCIES if c != native]
    deficit_ccy = draw(st.sampled_from(others))
    third_ccy = [c for c in others if c != deficit_ccy][0]
    isolate_third = draw(st.booleans())
    deficit_in_aggregate = draw(st.booleans())
    native_cash = _cents_to_float(draw(st.integers(100_000, 100_000_000)))
    deficit_abs = _cents_to_float(draw(st.integers(1, 5_000_000)))
    third_pos = _cents_to_float(draw(st.integers(0, 5_000_000)))
    required = _cents_to_float(draw(st.integers(100, 100_000)))
    return {
        "native": native,
        "deficit_ccy": deficit_ccy,
        "third_ccy": third_ccy,
        "blocked": (third_ccy,) if isolate_third else (),
        "deficit_in_aggregate": deficit_in_aggregate,
        "native_cash": native_cash,
        "deficit_abs": deficit_abs,
        "third_pos": third_pos,
        "required": required,
    }


@given(scenario=_inv2_deficit_scenario())
@example(
    # Major-4 / L003 counterexample: USD +100k covers order, but HKD -7800 missing FX blocks immediately.
    scenario={
        "native": "USD",
        "deficit_ccy": "HKD",
        "third_ccy": "CNY",
        "blocked": (),
        "deficit_in_aggregate": False,
        "native_cash": 100_000.0,
        "deficit_abs": 7_800.0,
        "third_pos": 0.0,
        "required": 10_000.0,
    }
)
@example(
    # Partial third-currency deficit missing FX while another currency is isolated.
    scenario={
        "native": "HKD",
        "deficit_ccy": "CNY",
        "third_ccy": "USD",
        "blocked": ("USD",),
        "deficit_in_aggregate": False,
        "native_cash": 22_000.0,
        "deficit_abs": 15_000.0,
        "third_pos": 4_000.0,
        "required": 9_900.0,
    }
)
@example(
    # Negative foreign aggregate missing FX blocks even when native cash is ample.
    scenario={
        "native": "USD",
        "deficit_ccy": "CNY",
        "third_ccy": "HKD",
        "blocked": (),
        "deficit_in_aggregate": True,
        "native_cash": 100_000.0,
        "deficit_abs": 3_500.0,
        "third_pos": 0.0,
        "required": 10_000.0,
    }
)
def test_inv2_foreign_deficit_missing_fx_always_fails_closed(
    scenario: dict[str, Any],
) -> None:
    native = scenario["native"]
    deficit_ccy = scenario["deficit_ccy"]
    third_ccy = scenario["third_ccy"]
    cash: dict[str, float] = {native: scenario["native_cash"], third_ccy: scenario["third_pos"]}
    secured: dict[str, float] = {}
    aggregate: dict[str, float] | None = None
    if scenario["deficit_in_aggregate"]:
        aggregate = {deficit_ccy: -scenario["deficit_abs"]}
    else:
        cash[deficit_ccy] = -scenario["deficit_abs"]

    fx = _make_linear_fx(missing_sources=(deficit_ccy,))
    res = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency=secured,
        aggregate_cash_by_currency=aggregate,
        native_currency=native,
        convert_currency=fx,
        cash_required_native=scenario["required"],
        blocked_currencies=scenario["blocked"],
    )
    assert res.available is False
    assert res.cash_free is None
    assert f"{deficit_ccy}->{native}" in res.reason


@st.composite
def _inv2_positive_missing_fx_scenario(draw: st.DrawFn) -> dict[str, Any]:
    native = draw(st.sampled_from(CURRENCIES))
    others = [c for c in CURRENCIES if c != native]
    pos_ccy = draw(st.sampled_from(others))
    in_aggregate = draw(st.booleans())
    native_cash_cents = draw(st.integers(-500_000, 5_000_000))
    native_secured_cents = draw(st.integers(0, 2_000_000))
    pos_cents = draw(st.integers(1, 5_000_000))
    req_cents = draw(st.integers(1, 5_000_000))
    return {
        "native": native,
        "pos_ccy": pos_ccy,
        "in_aggregate": in_aggregate,
        "native_cash_cents": native_cash_cents,
        "native_secured_cents": native_secured_cents,
        "pos_cents": pos_cents,
        "req_cents": req_cents,
    }


@given(scenario=_inv2_positive_missing_fx_scenario())
@example(
    # L003 counterexample: USD 10,000, HKD +7,800 missing FX, req 10,000 -> available.
    scenario={
        "native": "USD",
        "pos_ccy": "HKD",
        "in_aggregate": False,
        "native_cash_cents": 1_000_000,
        "native_secured_cents": 0,
        "pos_cents": 780_000,
        "req_cents": 1_000_000,
    }
)
@example(
    # L003 counterexample: USD 10,000, HKD +7,800 missing FX, req 10,001 -> blocked.
    scenario={
        "native": "USD",
        "pos_ccy": "HKD",
        "in_aggregate": False,
        "native_cash_cents": 1_000_000,
        "native_secured_cents": 0,
        "pos_cents": 780_000,
        "req_cents": 1_000_100,
    }
)
def test_inv2_foreign_positive_missing_fx_skips_and_blocks_only_when_known_pool_insufficient(
    scenario: dict[str, Any],
) -> None:
    native = scenario["native"]
    pos_ccy = scenario["pos_ccy"]
    known_cents = scenario["native_cash_cents"] - scenario["native_secured_cents"]
    cash: dict[str, float] = {native: _cents_to_float(scenario["native_cash_cents"])}
    secured: dict[str, float] = {native: _cents_to_float(scenario["native_secured_cents"])}
    aggregate: dict[str, float] | None = None
    if scenario["in_aggregate"]:
        aggregate = {pos_ccy: _cents_to_float(scenario["pos_cents"])}
    else:
        cash[pos_ccy] = _cents_to_float(scenario["pos_cents"])

    fx = _make_linear_fx(missing_sources=(pos_ccy,))
    res = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency=secured,
        aggregate_cash_by_currency=aggregate,
        native_currency=native,
        convert_currency=fx,
        cash_required_native=_cents_to_float(scenario["req_cents"]),
    )
    assert pos_ccy in res.skipped_positive_currencies
    if known_cents >= scenario["req_cents"]:
        assert res.available is True
        assert res.cash_free is not None
        assert math.isclose(
            res.cash_free,
            max(0.0, _cents_to_float(known_cents)),
            rel_tol=1e-9,
            abs_tol=1e-6,
        )
    else:
        assert res.available is False
        assert res.cash_free is None


# ---------------------------------------------------------------------------
# INV-3: FX haircut monotonic non-increasing, never shrinks deficits, invalid fails closed
# ---------------------------------------------------------------------------


@given(
    native=st.sampled_from(CURRENCIES),
    cn_cents=st.integers(-2_000_000, 5_000_000),
    hk_cents=st.integers(-2_000_000, 5_000_000),
    us_cents=st.integers(-2_000_000, 5_000_000),
    agg_ccy=st.sampled_from(CURRENCIES),
    agg_cents=st.integers(-2_000_000, 5_000_000),
    h_a_bps=st.integers(0, 5000),
    h_b_bps=st.integers(0, 5000),
)
@example(
    native="USD",
    cn_cents=1_600_000,
    hk_cents=1_000_000,
    us_cents=1_000_000,
    agg_ccy="CNY",
    agg_cents=800_000,
    h_a_bps=0,
    h_b_bps=2500,
)
def test_inv3_fx_haircut_monotone_nonincreasing(
    native: str,
    cn_cents: int,
    hk_cents: int,
    us_cents: int,
    agg_ccy: str,
    agg_cents: int,
    h_a_bps: int,
    h_b_bps: int,
) -> None:
    h1_bps, h2_bps = sorted((h_a_bps, h_b_bps))
    h1 = h1_bps / 10_000.0
    h2 = h2_bps / 10_000.0
    cash = {
        "CNY": _cents_to_float(cn_cents),
        "HKD": _cents_to_float(hk_cents),
        "USD": _cents_to_float(us_cents),
    }
    agg = {agg_ccy: _cents_to_float(agg_cents)}
    fx = _make_linear_fx()

    res1 = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency={},
        aggregate_cash_by_currency=agg,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=h1,
    )
    res2 = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency={},
        aggregate_cash_by_currency=agg,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=h2,
    )
    assert res1.available is True and res2.available is True
    assert res1.cash_free is not None and res2.cash_free is not None
    assert res2.cash_free <= res1.cash_free + 1e-9


@given(
    native=st.sampled_from(CURRENCIES),
    native_cents=st.integers(0, 10_000_000),
    foreign_a_deficit_cents=st.integers(0, 2_000_000),
    foreign_b_deficit_cents=st.integers(0, 2_000_000),
    agg_foreign_deficit_cents=st.integers(0, 2_000_000),
    h_bps=st.integers(0, 5000),
)
@example(
    # Counterexample: shrinking a -10,000 USD foreign deficit by (1 - 0.20) would inflate cash_free from 10k to 12k.
    native="USD",
    native_cents=2_000_000,
    foreign_a_deficit_cents=8_000_000,  # -80,000 CNY = -10,000 USD at 1/8
    foreign_b_deficit_cents=0,
    agg_foreign_deficit_cents=0,
    h_bps=2000,
)
def test_inv3_fx_haircut_never_shrinks_foreign_deficits(
    native: str,
    native_cents: int,
    foreign_a_deficit_cents: int,
    foreign_b_deficit_cents: int,
    agg_foreign_deficit_cents: int,
    h_bps: int,
) -> None:
    others = [c for c in CURRENCIES if c != native]
    cash = {
        native: _cents_to_float(native_cents),
        others[0]: -_cents_to_float(foreign_a_deficit_cents),
        others[1]: -_cents_to_float(foreign_b_deficit_cents),
    }
    agg = {others[0]: -_cents_to_float(agg_foreign_deficit_cents)}
    haircut = h_bps / 10_000.0
    fx = _make_linear_fx()

    res_zero = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency={},
        aggregate_cash_by_currency=agg,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=0.0,
    )
    res_haircut = compute_sell_put_effective_cash(
        cash_by_currency=cash,
        cash_secured_by_currency={},
        aggregate_cash_by_currency=agg,
        native_currency=native,
        convert_currency=fx,
        cross_currency_fx_haircut_pct=haircut,
    )
    assert res_zero.available is True and res_haircut.available is True
    assert res_haircut.cash_free == res_zero.cash_free

    if foreign_a_deficit_cents > 0:
        neg_val = -_cents_to_float(foreign_a_deficit_cents)
        assert _convert_foreign_cash_contribution(
            net_amount=neg_val,
            currency=others[0],
            native=native,
            convert_currency=fx,
            haircut_pct=haircut,
        ) == _convert_foreign_cash_contribution(
            net_amount=neg_val,
            currency=others[0],
            native=native,
            convert_currency=fx,
            haircut_pct=0.0,
        )


@given(
    bad_haircut=st.one_of(
        st.booleans(),
        st.floats(max_value=-1e-9, allow_nan=False, allow_infinity=True),
        st.floats(min_value=0.500001, allow_nan=False, allow_infinity=True),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.sampled_from(["bad", "nan", "-0.01", "0.51", "inf"]),
    )
)
@example(bad_haircut=True)
@example(bad_haircut=False)
@example(bad_haircut=float("nan"))
@example(bad_haircut=-0.01)
@example(bad_haircut=0.5001)
def test_inv3_invalid_fx_haircut_fails_closed(bad_haircut: Any) -> None:
    with pytest.raises(ValueError):
        normalize_cross_currency_fx_haircut_pct(bad_haircut)

    res = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 50_000.0, "CNY": 10_000.0},
        cash_secured_by_currency={},
        native_currency="USD",
        convert_currency=_make_linear_fx(),
        cross_currency_fx_haircut_pct=bad_haircut,
    )
    assert res.available is False
    assert res.cash_free is None
    assert res.reason == "cross_currency_fx_haircut_invalid"


# ---------------------------------------------------------------------------
# INV-4: Exact Decimal collateral & whole-contract floor division (zero float drift)
# ---------------------------------------------------------------------------


@st.composite
def _inv4_exact_capacity_inputs(draw: st.DrawFn) -> tuple[Decimal, int, int, Decimal]:
    strike_ticks = draw(st.integers(1, 200_000))  # 0.01 .. 2000.00
    strike = Decimal(strike_ticks) / Decimal(100)
    multiplier = draw(st.sampled_from((1, 10, 50, 100, 200, 400, 500, 1000, 2000)))
    k = draw(st.integers(0, 500))
    req = strike * Decimal(multiplier)
    # Build exact 0 <= eps < req with 4 decimal places.
    max_eps_units = int((req * Decimal(10_000))) - 1
    eps_units = draw(st.integers(0, max_eps_units))
    eps = Decimal(eps_units) / Decimal(10_000)
    return strike, multiplier, k, eps


@given(data=_inv4_exact_capacity_inputs())
@example(
    # Counterexample: binary float 2.20 * 100 == 220.00000000000003 would miscompute 0 contracts.
    data=(Decimal("2.20"), 100, 1, Decimal("0.00"))
)
@example(
    data=(Decimal("2.20"), 100, 0, Decimal("219.9999"))
)
@example(
    data=(Decimal("19.99"), 100, 3, Decimal("0.00"))
)
def test_inv4_exact_decimal_collateral_and_whole_contract_floor(
    data: tuple[Decimal, int, int, Decimal],
) -> None:
    strike, multiplier, k, eps = data
    req = exact_put_contract_requirement(strike, multiplier)
    expected_req = strike * Decimal(multiplier)
    assert req == expected_req
    assert Decimal("0") <= eps < expected_req

    free = Decimal(k) * expected_req + eps
    assert exact_whole_contracts_affordable(free, expected_req) == k
    assert exact_whole_contracts_affordable(str(free), str(expected_req)) == k

    cap = compute_sell_put_cash_capacity(
        cash_required_native=expected_req,
        cash_free_effective_native=free,
        cash_native_currency="USD",
    )
    assert cap.max_new_contracts == k
    assert cap.accepted is (k >= 1)


@given(
    bad_req=st.one_of(
        st.none(),
        st.booleans(),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.sampled_from(["", "bad", "0", "-100"]),
        st.integers(-10_000, 0),
    ),
    bad_mult=st.one_of(
        st.none(),
        st.booleans(),
        st.just(float("nan")),
        st.sampled_from(["bad", 0, -100, 99.5, 0.5]),
    ),
    bad_free=st.one_of(
        st.none(),
        st.booleans(),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.sampled_from(["", "bad"]),
        st.integers(-10_000, -1),
    ),
)
@example(bad_req=0, bad_mult=0, bad_free=-1)
@example(bad_req=float("nan"), bad_mult=99.5, bad_free=True)
def test_inv4_invalid_or_nonpositive_inputs_fail_closed(
    bad_req: Any,
    bad_mult: Any,
    bad_free: Any,
) -> None:
    assert exact_put_contract_requirement(bad_req, 100) is None
    assert exact_put_contract_requirement(Decimal("100.00"), bad_mult) is None
    assert exact_whole_contracts_affordable(Decimal("10000"), bad_req) == 0
    assert exact_whole_contracts_affordable(bad_free, Decimal("100")) == 0

    cap_bad_req = compute_sell_put_cash_capacity(
        cash_required_native=bad_req,
        cash_free_effective_native=Decimal("10000"),
        cash_native_currency="USD",
    )
    assert cap_bad_req.accepted is False
    assert cap_bad_req.max_new_contracts == 0

    cap_bad_free = compute_sell_put_cash_capacity(
        cash_required_native=Decimal("100"),
        cash_free_effective_native=bad_free,
        cash_native_currency="USD",
    )
    assert cap_bad_free.accepted is False
    assert cap_bad_free.max_new_contracts == 0


# ---------------------------------------------------------------------------
# INV-5: Three-bucket occupancy conservation & unknown None never degrades to 0.0
# ---------------------------------------------------------------------------


@st.composite
def _inv5_occupancy_scenario(draw: st.DrawFn) -> dict[str, Any]:
    cash_by_ccy: dict[str, float] = {}
    confirmed_by_ccy: dict[str, int] = {}
    pending_by_ccy: dict[str, int] = {}
    assigned_by_ccy: dict[str, int] = {}
    for ccy in CURRENCIES:
        cash_by_ccy[ccy] = _cents_to_float(draw(st.integers(-2_000_000, 10_000_000)))
        confirmed_by_ccy[ccy] = draw(st.integers(0, 2_000_000))
        pending_by_ccy[ccy] = draw(st.integers(0, 2_000_000))
        assigned_by_ccy[ccy] = draw(st.integers(0, 2_000_000))
    blocked_option_ccys = tuple(
        sorted(draw(st.lists(st.sampled_from(CURRENCIES), min_size=0, max_size=2, unique=True)))
    )
    blocked_assigned_ccys = tuple(
        sorted(draw(st.lists(st.sampled_from(CURRENCIES), min_size=0, max_size=1, unique=True)))
    )
    return {
        "cash_by_ccy": cash_by_ccy,
        "confirmed_by_ccy": confirmed_by_ccy,
        "pending_by_ccy": pending_by_ccy,
        "assigned_by_ccy": assigned_by_ccy,
        "blocked_option_ccys": blocked_option_ccys,
        "blocked_assigned_ccys": blocked_assigned_ccys,
    }


@given(scenario=_inv5_occupancy_scenario())
@example(
    scenario={
        "cash_by_ccy": {"CNY": 10_000.0, "HKD": 50_000.0, "USD": 20_000.0},
        "confirmed_by_ccy": {"CNY": 0, "HKD": 500_000, "USD": 800_000},
        "pending_by_ccy": {"CNY": 0, "HKD": 200_000, "USD": 100_000},
        "assigned_by_ccy": {"CNY": 0, "HKD": 300_000, "USD": 250_000},
        "blocked_option_ccys": ("CNY",),
        "blocked_assigned_ccys": (),
    }
)
def test_inv5_three_bucket_conservation_and_disjoint_currency_sets(
    scenario: dict[str, Any],
) -> None:
    total_by_ccy = {
        ccy: _cents_to_float(scenario["confirmed_by_ccy"][ccy] + scenario["pending_by_ccy"][ccy])
        for ccy in CURRENCIES
    }
    pending_by_sym_by_ccy = {
        DEFAULT_SYMBOL_BY_CCY[ccy]: {ccy: _cents_to_float(scenario["pending_by_ccy"][ccy])}
        for ccy in CURRENCIES
        if scenario["pending_by_ccy"][ccy] > 0
    }
    unavail_by_sym: dict[str, str] = {}
    unavail_by_ccy: dict[str, list[str]] = {}
    for ccy in scenario["blocked_option_ccys"]:
        sym = f"BLK_{ccy}"
        unavail_by_sym[sym] = "short_put_cash_secured_basis_missing"
        unavail_by_ccy[ccy] = [sym]

    option_ctx: dict[str, Any] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_total_by_ccy": total_by_ccy,
        "cash_secured_pending_by_symbol_by_ccy": pending_by_sym_by_ccy,
        "cash_secured_unavailable_by_symbol": unavail_by_sym,
    }
    if unavail_by_ccy:
        option_ctx["cash_secured_unavailable_by_ccy"] = unavail_by_ccy

    assigned_map = {
        ccy: _cents_to_float(scenario["assigned_by_ccy"][ccy])
        for ccy in CURRENCIES
        if scenario["assigned_by_ccy"][ccy] > 0
    }

    proj = project_cash_occupancy(
        account="lx",
        cash_by_currency=scenario["cash_by_ccy"],
        option_ctx=option_ctx,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_by_currency=assigned_map,
        assigned_blocked_currencies=scenario["blocked_assigned_ccys"],
        assigned_usable=True,
    )

    assert set(proj.available_currencies).isdisjoint(set(proj.blocked_currencies))
    expected_blocked = set(scenario["blocked_option_ccys"]) | set(scenario["blocked_assigned_ccys"])
    expected_available = set(CURRENCIES) - expected_blocked
    assert set(proj.blocked_currencies) == expected_blocked
    assert set(proj.available_currencies) == expected_available

    for ccy in expected_available:
        row = proj.by_currency[ccy]
        assert row["status"] == "available"
        expected_cash = Decimal(str(scenario["cash_by_ccy"][ccy]))
        expected_confirmed = Decimal(scenario["confirmed_by_ccy"][ccy]) / Decimal(100)
        expected_pending = Decimal(scenario["pending_by_ccy"][ccy]) / Decimal(100)
        expected_assigned = Decimal(scenario["assigned_by_ccy"][ccy]) / Decimal(100)
        expected_total = expected_confirmed + expected_pending + expected_assigned
        expected_conservative = expected_cash - expected_total

        confirmed = Decimal(str(row["confirmed"]))
        pending = Decimal(str(row["pending_reserved_cap"]))
        assigned = Decimal(str(row["assigned_reserved"]))
        total_sec = Decimal(str(row["total_secured"]))
        cash_avail = Decimal(str(row["cash_available"]))
        conservative = Decimal(str(row["conservative_available"]))

        assert confirmed == expected_confirmed
        assert pending == expected_pending
        assert assigned == expected_assigned
        assert total_sec == expected_total
        assert cash_avail == expected_cash
        assert conservative == expected_conservative
        assert Decimal(str(proj.confirmed_by_currency[ccy])) == expected_confirmed
        assert Decimal(str(proj.pending_reserved_cap_by_currency[ccy])) == expected_pending
        assert Decimal(str(proj.assigned_reserved_by_currency[ccy])) == expected_assigned
        assert Decimal(str(proj.conservative_available_by_currency[ccy])) == expected_conservative

    for ccy in proj.blocked_currencies:
        row = proj.by_currency[ccy]
        assert row["status"] == "unavailable"
        assert row["confirmed"] is None
        assert row["pending_reserved_cap"] is None
        assert row["assigned_reserved"] is None
        assert row["total_secured"] is None
        assert row["conservative_available"] is None


@given(
    usd_cash_cents=st.integers(0, 10_000_000),
    usd_confirmed_cents=st.integers(0, 2_000_000),
    usd_pending_cents=st.integers(0, 2_000_000),
    assigned_input=st.one_of(
        st.none(),
        st.just({}),
        st.integers(0, 1_000_000).map(lambda c: {"USD": _cents_to_float(c)}),
    ),
)
@example(
    # R7-04 counterexample: assigned_usable=False with {} must emit None, never 0.0.
    usd_cash_cents=2_000_000,
    usd_confirmed_cents=800_000,
    usd_pending_cents=0,
    assigned_input={},
)
@example(
    usd_cash_cents=2_000_000,
    usd_confirmed_cents=800_000,
    usd_pending_cents=0,
    assigned_input=None,
)
def test_inv5_unknown_assigned_reserve_emits_none_never_zero(
    usd_cash_cents: int,
    usd_confirmed_cents: int,
    usd_pending_cents: int,
    assigned_input: Mapping[str, float] | None,
) -> None:
    total_usd = _cents_to_float(usd_confirmed_cents + usd_pending_cents)
    option_ctx: dict[str, Any] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_total_by_ccy": {"USD": total_usd},
        "cash_secured_pending_by_symbol_by_ccy": (
            {"NVDA": {"USD": _cents_to_float(usd_pending_cents)}}
            if usd_pending_cents > 0
            else {}
        ),
        "cash_secured_unavailable_by_symbol": {},
    }
    proj = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": _cents_to_float(usd_cash_cents)},
        option_ctx=option_ctx,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_by_currency=assigned_input,
        assigned_usable=False,
        assigned_unavailable_reason="assignment_reserve_read_unavailable:DatabaseError",
    )
    assert proj.scope_status == "unavailable"
    assert proj.available_currencies == ()
    assert proj.assigned_reserved_by_currency == {}
    assert proj.conservative_available_by_currency == {}
    assert "USD" in proj.by_currency
    for row in proj.by_currency.values():
        assert row["status"] == "unavailable"
        assert row["assigned_reserved"] is None
        assert row["total_secured"] is None
        assert row["conservative_available"] is None


@given(
    ccy=st.sampled_from(CURRENCIES),
    total_cents=st.integers(0, 2_000_000),
    excess_micro=st.integers(2, 5_000_000),  # strictly > 1e-6 above total
    unknown_ccy_label=st.sampled_from((None, "UNKNOWN", "EUR", "JPY", "")),
)
@example(ccy="USD", total_cents=100_000, excess_micro=10, unknown_ccy_label="UNKNOWN")
@example(ccy="HKD", total_cents=0, excess_micro=2, unknown_ccy_label=None)
def test_inv5_pending_exceeds_total_and_unknown_currency_gap_fail_closed(
    ccy: str,
    total_cents: int,
    excess_micro: int,
    unknown_ccy_label: str | None,
) -> None:
    # 1) pending > total + 1e-6 blocks the affected currency fail-closed.
    total_val = _cents_to_float(total_cents)
    pending_val = float(Decimal(str(total_val)) + Decimal(excess_micro) / Decimal(1_000_000))
    opt_pending_over = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_total_by_ccy": {ccy: total_val},
        "cash_secured_pending_by_symbol_by_ccy": {DEFAULT_SYMBOL_BY_CCY[ccy]: {ccy: pending_val}},
        "cash_secured_unavailable_by_symbol": {},
    }
    proj_over = project_cash_occupancy(
        account="lx",
        cash_by_currency={c: 50_000.0 for c in CURRENCIES},
        option_ctx=opt_pending_over,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_usable=True,
    )
    assert ccy in proj_over.blocked_currencies
    assert ccy not in proj_over.available_currencies
    assert set(proj_over.available_currencies).isdisjoint(set(proj_over.blocked_currencies))
    row_over = proj_over.by_currency[ccy]
    assert row_over["status"] == "unavailable"
    assert row_over["unavailable_reason"] == "cash_secured_pending_exceeds_total"
    assert row_over["confirmed"] is None
    assert row_over["pending_reserved_cap"] is None
    assert row_over["assigned_reserved"] is None
    assert row_over["total_secured"] is None
    assert row_over["conservative_available"] is None

    # 2) Unavailable symbol without a known supported currency mapping fails closed globally.
    opt_unknown: dict[str, Any] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_total_by_ccy": {ccy: total_val},
        "cash_secured_unavailable_by_symbol": {"NVDA": "short_put_cash_secured_basis_missing"},
    }
    if unknown_ccy_label is not None:
        opt_unknown["cash_secured_unavailable_by_ccy"] = {unknown_ccy_label: ["NVDA"]}

    avail = classify_cash_secured_availability(opt_unknown)
    assert avail.scope_status == "unavailable"
    assert avail.blocked_currencies == ()
    assert avail.global_reason

    proj_unknown = project_cash_occupancy(
        account="lx",
        cash_by_currency={c: 50_000.0 for c in CURRENCIES},
        option_ctx=opt_unknown,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_usable=True,
    )
    assert proj_unknown.scope_status == "unavailable"
    assert proj_unknown.available_currencies == ()
    assert proj_unknown.conservative_available_by_currency == {}
    for row in proj_unknown.by_currency.values():
        assert row["status"] == "unavailable"
        assert row["confirmed"] is None
        assert row["pending_reserved_cap"] is None
        assert row["assigned_reserved"] is None
        assert row["total_secured"] is None
        assert row["conservative_available"] is None


# ---------------------------------------------------------------------------
# INV-6: Wheel Put cash allocation — permutation invariance, conservation,
#        rejection release, duplicate/blank claim blocking, prior invalid blocking
# ---------------------------------------------------------------------------


def _base_wheel_put_fact(
    cash_by_currency: Mapping[str, float],
    cash_secured_by_currency: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    return {
        "account": "lx",
        "status": "available",
        "cash_authority": {"status": "available", "logical_account": "lx"},
        "cash_authority_hash": "authority-prop-1",
        "cash_by_currency": dict(cash_by_currency),
        "cash_secured_by_currency": dict(cash_secured_by_currency or {}),
        "fx_snapshot": {"rates": {"HKDCNY": 0.8, "USDCNY": 8.0}},
    }


@st.composite
def _inv6_allocation_scenario(draw: st.DrawFn) -> dict[str, Any]:
    cash = {
        "CNY": float(draw(st.integers(0, 200_000))),
        "HKD": float(draw(st.integers(0, 200_000))),
        "USD": float(draw(st.integers(0, 100_000))),
    }
    init_secured = {
        ccy: float(draw(st.integers(0, 10_000)))
        for ccy in CURRENCIES
    }
    n_ord = draw(st.integers(0, 3))
    ordinary = [
        {
            "claim_id": f"ord-{i}",
            "account": "lx",
            "currency": draw(st.sampled_from(CURRENCIES)),
            "strike": float(draw(st.integers(10, 150))),
            "multiplier": draw(st.sampled_from((10, 50, 100))),
            "requested_contracts": draw(st.integers(1, 2)),
        }
        for i in range(n_ord)
    ]
    n_int = draw(st.integers(0, 3))
    intents = [
        {
            "intent_id": f"int-{i}",
            "account": "lx",
            "currency": draw(st.sampled_from(CURRENCIES)),
            "cash_reservation_amount": float(draw(st.integers(500, 15_000))),
        }
        for i in range(n_int)
    ]
    n_wheel = draw(st.integers(1, 5))
    wheel_claims = [
        {
            "claim_id": f"wheel-{i}",
            "wheel_branch_id": f"branch-{i}",
            "assignment_at_ms": draw(st.integers(1, 10)),
            "direction": "put",
            "account": "lx",
            "currency": draw(st.sampled_from(CURRENCIES)),
            "strike": float(draw(st.integers(10, 200))),
            "multiplier": draw(st.sampled_from((10, 50, 100))),
            "requested_contracts": draw(st.integers(1, 3)),
        }
        for i in range(n_wheel)
    ]
    ord_perm = draw(st.permutations(ordinary))
    int_perm = draw(st.permutations(intents))
    wheel_perm = draw(st.permutations(wheel_claims))
    rejected_ids = set(
        draw(
            st.lists(
                st.sampled_from([c["claim_id"] for c in wheel_claims]),
                min_size=0,
                max_size=n_wheel,
                unique=True,
            )
        )
    )
    return {
        "cash": cash,
        "init_secured": init_secured,
        "ordinary": ordinary,
        "intents": intents,
        "wheel_claims": wheel_claims,
        "ord_perm": ord_perm,
        "int_perm": int_perm,
        "wheel_perm": wheel_perm,
        "rejected_ids": rejected_ids,
    }


@given(scenario=_inv6_allocation_scenario())
@example(
    # Historical real bug 69ae3e68b: rejected Put grant 'a' must release cash so 'b' is not starved.
    scenario={
        "cash": {"USD": 30_000.0},
        "init_secured": {},
        "ordinary": [
            {
                "claim_id": "ordinary",
                "account": "lx",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 1,
            }
        ],
        "intents": [
            {
                "intent_id": "intent-1",
                "account": "lx",
                "currency": "USD",
                "cash_reservation_amount": 5_000.0,
            }
        ],
        "wheel_claims": [
            {
                "claim_id": "wheel-c",
                "wheel_branch_id": "c",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 80.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
            {
                "claim_id": "wheel-b",
                "wheel_branch_id": "b",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
            {
                "claim_id": "wheel-a",
                "wheel_branch_id": "a",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        "ord_perm": [
            {
                "claim_id": "ordinary",
                "account": "lx",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 1,
            }
        ],
        "int_perm": [
            {
                "intent_id": "intent-1",
                "account": "lx",
                "currency": "USD",
                "cash_reservation_amount": 5_000.0,
            }
        ],
        "wheel_perm": [
            {
                "claim_id": "wheel-a",
                "wheel_branch_id": "a",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
            {
                "claim_id": "wheel-b",
                "wheel_branch_id": "b",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
            {
                "claim_id": "wheel-c",
                "wheel_branch_id": "c",
                "direction": "put",
                "account": "lx",
                "currency": "USD",
                "strike": 80.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        "rejected_ids": {"wheel-a"},
    }
)
def test_inv6_wheel_put_permutation_invariance_conservation_and_reject_release(
    scenario: dict[str, Any],
) -> None:
    fact = _base_wheel_put_fact(scenario["cash"], scenario["init_secured"])
    fx = _make_linear_fx()
    rejected = scenario["rejected_ids"]
    accept_fn = lambda row: row["claim_id"] not in rejected  # noqa: E731

    res_orig = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=scenario["ordinary"],
        active_wheel_put_intents=scenario["intents"],
        wheel_put_claims=scenario["wheel_claims"],
        convert_currency=fx,
        accept_grant=accept_fn,
    )
    res_perm = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=scenario["ord_perm"],
        active_wheel_put_intents=scenario["int_perm"],
        wheel_put_claims=scenario["wheel_perm"],
        convert_currency=fx,
        accept_grant=accept_fn,
    )

    # 1) Permutation invariance for both fingerprint hashes and per-claim grants.
    assert res_perm["capacity_identity_hash"] == res_orig["capacity_identity_hash"]
    assert res_perm["allocation_input_hash"] == res_orig["allocation_input_hash"]
    grants_orig = {r["claim_id"]: r["granted_contracts"] for r in res_orig["allocations"]}
    grants_perm = {r["claim_id"]: r["granted_contracts"] for r in res_perm["allocations"]}
    assert grants_perm == grants_orig
    assert res_perm["cash_secured_after_by_currency"] == res_orig["cash_secured_after_by_currency"]

    # 2) Conservation of cash_secured_after_by_currency, shared pool upper bound & rejected claim release.
    prior_secured: dict[str, Decimal] = {
        ccy: Decimal(str(amt)) for ccy, amt in scenario["init_secured"].items()
    }
    for row in scenario["ordinary"]:
        ccy = row["currency"]
        amt = Decimal(str(row["strike"])) * Decimal(row["multiplier"]) * Decimal(row["requested_contracts"])
        prior_secured[ccy] = prior_secured.get(ccy, Decimal("0")) + amt
    for row in scenario["intents"]:
        ccy = row["currency"]
        amt = Decimal(str(row["cash_reservation_amount"]))
        prior_secured[ccy] = prior_secured.get(ccy, Decimal("0")) + amt

    initial_cash_cny = sum(
        (Decimal(str(scenario["cash"].get(ccy, 0.0))) * EXACT_RATES_TO_CNY[ccy] for ccy in CURRENCIES),
        Decimal("0"),
    )
    prior_secured_cny = sum(
        (prior_secured.get(ccy, Decimal("0")) * EXACT_RATES_TO_CNY[ccy] for ccy in CURRENCIES),
        Decimal("0"),
    )
    shared_pool_cap_cny = max(Decimal("0"), initial_cash_cny - prior_secured_cny)

    expected_secured: dict[str, Decimal] = dict(prior_secured)
    new_granted_cny = Decimal("0")
    for alloc in res_orig["allocations"]:
        cid = alloc["claim_id"]
        assert 0 <= alloc["granted_contracts"] <= alloc["requested_contracts"]
        if cid in rejected:
            assert alloc["granted_contracts"] == 0
            assert alloc["cash_reservation_amount"] == 0.0
            assert alloc["allocation_status"] == "blocked"
            if alloc["allocation_reason"] == "wheel_capacity_grant_candidate_rejected":
                assert alloc["capacity_after"] == alloc["capacity_before"]
        elif alloc["granted_contracts"] > 0:
            ccy = alloc["cash_reservation_currency"]
            unit = Decimal(str(alloc["strike"])) * Decimal(alloc["multiplier"])
            reserved = unit * Decimal(alloc["granted_contracts"])
            assert math.isclose(alloc["cash_reservation_amount"], float(reserved), rel_tol=1e-9, abs_tol=1e-6)
            expected_secured[ccy] = expected_secured.get(ccy, Decimal("0")) + reserved
            new_granted_cny += Decimal(str(alloc["cash_reservation_amount"])) * EXACT_RATES_TO_CNY[ccy]
        else:
            assert alloc["cash_reservation_amount"] == 0.0

    assert new_granted_cny <= shared_pool_cap_cny

    for ccy in CURRENCIES:
        actual = res_orig["cash_secured_after_by_currency"].get(ccy, 0.0)
        expected = float(expected_secured.get(ccy, Decimal("0")))
        assert math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-6)

    # 3) Rejecting claims releases 100% of their cash: remaining claims get identical grants
    #    and cash_secured_after_by_currency as if the rejected claims were absent.
    remaining_claims = [c for c in scenario["wheel_claims"] if c["claim_id"] not in rejected]
    res_without_rejected = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=scenario["ordinary"],
        active_wheel_put_intents=scenario["intents"],
        wheel_put_claims=remaining_claims,
        convert_currency=fx,
        accept_grant=None,
    )
    rem_orig = {
        r["claim_id"]: (r["granted_contracts"], r["capacity_before"], r["capacity_after"])
        for r in res_orig["allocations"]
        if r["claim_id"] not in rejected
    }
    rem_absent = {
        r["claim_id"]: (r["granted_contracts"], r["capacity_before"], r["capacity_after"])
        for r in res_without_rejected["allocations"]
    }
    assert rem_orig == rem_absent
    assert res_orig["cash_secured_after_by_currency"] == res_without_rejected["cash_secured_after_by_currency"]


def test_inv6_rejected_wheel_grant_releases_cash_exact_allocation() -> None:
    # Historical bug 69ae3e68b: 30,000 USD cash with 10,000 ordinary + 5,000 intent leaves 15,000.
    # Rejecting wheel-a (10,000) releases cash so wheel-b (12,000) gets 1, wheel-c (8,000) gets 0,
    # and final secured occupancy is 27,000 USD.
    fact = _base_wheel_put_fact({"USD": 30_000.0}, {})
    ordinary = [
        {
            "claim_id": "ordinary",
            "account": "lx",
            "currency": "USD",
            "strike": 100.0,
            "multiplier": 100,
            "requested_contracts": 1,
        }
    ]
    intents = [
        {
            "intent_id": "intent-1",
            "account": "lx",
            "currency": "USD",
            "cash_reservation_amount": 5_000.0,
        }
    ]
    wheel_claims = [
        {
            "claim_id": "wheel-c",
            "wheel_branch_id": "c",
            "direction": "put",
            "account": "lx",
            "currency": "USD",
            "strike": 80.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
        {
            "claim_id": "wheel-b",
            "wheel_branch_id": "b",
            "direction": "put",
            "account": "lx",
            "currency": "USD",
            "strike": 120.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
        {
            "claim_id": "wheel-a",
            "wheel_branch_id": "a",
            "direction": "put",
            "account": "lx",
            "currency": "USD",
            "strike": 100.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
    ]
    res = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=ordinary,
        active_wheel_put_intents=intents,
        wheel_put_claims=wheel_claims,
        convert_currency=_make_linear_fx(),
        accept_grant=lambda row: row["claim_id"] != "wheel-a",
    )
    by_id = {row["claim_id"]: row for row in res["allocations"]}
    assert res["status"] == "available"
    assert by_id["wheel-a"]["granted_contracts"] == 0
    assert by_id["wheel-a"]["cash_reservation_amount"] == 0.0
    assert by_id["wheel-a"]["allocation_reason"] == "wheel_capacity_grant_candidate_rejected"
    assert by_id["wheel-b"]["granted_contracts"] == 1
    assert by_id["wheel-b"]["cash_reservation_amount"] == 12_000.0
    assert by_id["wheel-c"]["granted_contracts"] == 0
    assert by_id["wheel-c"]["cash_reservation_amount"] == 0.0
    assert by_id["wheel-c"]["allocation_reason"] == "effective_native_cash_insufficient"
    assert res["cash_secured_after_by_currency"] == {"USD": 27_000.0}


@given(
    dup_id=st.sampled_from(("dup-1", "claim-x")),
    pad_second=st.booleans(),
    blank_id=st.sampled_from(("", "   ", None)),
    bad_prior=st.sampled_from(
        (
            {"claim_id": "bad-0", "account": "lx", "currency": "USD", "cash_reservation_amount": 0},
            {"claim_id": "bad-neg", "account": "lx", "currency": "USD", "cash_reservation_amount": -500},
            {"claim_id": "bad-ccy", "account": "lx", "currency": "", "cash_reservation_amount": 1000},
            {"claim_id": "bad-acct", "account": "other", "currency": "USD", "cash_reservation_amount": 1000},
            {
                "claim_id": "bad-mult",
                "account": "lx",
                "currency": "USD",
                "strike": 100,
                "multiplier": 0,
                "requested_contracts": 1,
            },
        )
    ),
    prior_in_intents=st.booleans(),
)
@example(
    dup_id="dup-1",
    pad_second=True,
    blank_id="   ",
    bad_prior={"claim_id": "bad-acct", "account": "other", "currency": "USD", "cash_reservation_amount": 1000},
    prior_in_intents=False,
)
def test_inv6_duplicate_or_blank_claim_ids_and_invalid_prior_claims_fail_closed(
    dup_id: str,
    pad_second: bool,
    blank_id: Any,
    bad_prior: dict[str, Any],
    prior_in_intents: bool,
) -> None:
    fact = _base_wheel_put_fact({"USD": 50_000.0})
    fx = _make_linear_fx()

    # 1) Every occurrence of a duplicate or blank claim_id is blocked.
    second_id = f" {dup_id} " if pad_second else dup_id
    claims_with_dups = [
        {
            "claim_id": dup_id,
            "wheel_branch_id": "b1",
            "account": "lx",
            "currency": "USD",
            "strike": 50.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
        {
            "claim_id": second_id,
            "wheel_branch_id": "b2",
            "account": "lx",
            "currency": "USD",
            "strike": 50.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
        {
            "claim_id": blank_id,
            "wheel_branch_id": "b3",
            "account": "lx",
            "currency": "USD",
            "strike": 50.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
        {
            "claim_id": "valid-unique",
            "wheel_branch_id": "b4",
            "account": "lx",
            "currency": "USD",
            "strike": 50.0,
            "multiplier": 100,
            "requested_contracts": 1,
        },
    ]
    res_dup = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=claims_with_dups,
        convert_currency=fx,
    )
    for bad_idx in (0, 1, 2):
        row = res_dup["allocations"][bad_idx]
        assert row["granted_contracts"] == 0
        assert row["allocation_status"] == "blocked"
        assert row["allocation_reason"] == "cash_capacity_claim_invalid"
    assert res_dup["allocations"][3]["granted_contracts"] == 1
    assert res_dup["cash_secured_after_by_currency"] == {"USD": 5_000.0}

    # 2) Any invalid prior claim (ordinary or active intent) blocks the entire round.
    ordinary_claims = [] if prior_in_intents else [bad_prior]
    intent_claims = [bad_prior] if prior_in_intents else []
    res_prior = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=ordinary_claims,
        active_wheel_put_intents=intent_claims,
        wheel_put_claims=[
            {
                "claim_id": "good-1",
                "wheel_branch_id": "g1",
                "account": "lx",
                "currency": "USD",
                "strike": 50.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
            {
                "claim_id": "good-2",
                "wheel_branch_id": "g2",
                "account": "lx",
                "currency": "USD",
                "strike": 60.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        convert_currency=fx,
    )
    assert res_prior["status"] == "unavailable"
    for row in res_prior["allocations"]:
        assert row["granted_contracts"] == 0
        assert row["allocation_status"] == "blocked"
        assert row["allocation_reason"] == "prior_cash_claim_invalid"


# ---------------------------------------------------------------------------
# INV-7: Opening share pool allocation, withdrawal conservation & no reallocation
# ---------------------------------------------------------------------------


@st.composite
def _inv7_share_pool_scenario(draw: st.DrawFn) -> dict[str, Any]:
    locked = draw(st.integers(0, 1000))
    reserved = draw(st.integers(0, 1000))
    free_shares = draw(st.integers(0, 2000))
    eligible = locked + reserved + free_shares
    n_claims = draw(st.integers(1, 5))
    claims = []
    for i in range(n_claims):
        family = draw(st.sampled_from(("wheel", "covered_call")))
        claim: dict[str, Any] = {
            "claim_id": f"{family}:{i}",
            "strategy_family": family,
            "account": "lx",
            "symbol": "NVDA",
            "requested_contracts": draw(st.integers(1, 4)),
            "multiplier": draw(st.sampled_from((10, 50, 100, 500))),
        }
        if family == "wheel":
            claim["assignment_at_ms"] = draw(st.integers(1, 10))
            claim["stock_lot_id"] = f"lot-{i}"
        claims.append(claim)
    rejected_ids = set(
        draw(
            st.lists(
                st.sampled_from([c["claim_id"] for c in claims]),
                min_size=0,
                max_size=n_claims,
                unique=True,
            )
        )
    )
    return {
        "eligible": eligible,
        "locked": locked,
        "reserved": reserved,
        "claims": claims,
        "rejected_ids": rejected_ids,
    }


@given(scenario=_inv7_share_pool_scenario())
@example(
    # Counterexample: withdrawing wheel:early must NEVER reallocate its 100 shares to covered_call:NVDA.
    scenario={
        "eligible": 300,
        "locked": 0,
        "reserved": 100,
        "claims": [
            {
                "claim_id": "covered_call:NVDA",
                "strategy_family": "covered_call",
                "account": "lx",
                "symbol": "NVDA",
                "requested_contracts": 1,
                "multiplier": 100,
            },
            {
                "claim_id": "wheel:late",
                "strategy_family": "wheel",
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": "late",
                "assignment_at_ms": 2,
                "requested_contracts": 1,
                "multiplier": 100,
            },
            {
                "claim_id": "wheel:early",
                "strategy_family": "wheel",
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": "early",
                "assignment_at_ms": 1,
                "requested_contracts": 1,
                "multiplier": 100,
            },
        ],
        "rejected_ids": {"wheel:early"},
    }
)
def test_inv7_share_pool_allocation_and_withdrawal_conservation_without_reallocation(
    scenario: dict[str, Any],
) -> None:
    pool_cap = scenario["eligible"] - scenario["locked"] - scenario["reserved"]
    pool = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": scenario["eligible"],
        "shares_locked": scenario["locked"],
        "shares_reserved": scenario["reserved"],
    }
    allocs = allocate_opening_share_capacity([pool], scenario["claims"])
    assert len(allocs) == len(scenario["claims"])
    assert sum(r["granted_shares"] for r in allocs) <= pool_cap

    order_idx = sorted(
        range(len(allocs)),
        key=lambda i: _opening_share_order_key(allocs[i], i),
    )
    assert allocs[order_idx[0]]["capacity_before"] == pool_cap
    for pos, idx in enumerate(order_idx):
        row = allocs[idx]
        assert 0 <= row["granted_contracts"] <= row["requested_contracts"]
        assert row["granted_shares"] == row["granted_contracts"] * row["multiplier"]
        assert row["capacity_before"] - row["granted_shares"] == row["capacity_after"]
        assert row["capacity_after"] >= 0
        if pos > 0:
            assert row["capacity_before"] == allocs[order_idx[pos - 1]]["capacity_after"]
    assert allocs[order_idx[-1]]["capacity_after"] == pool_cap - sum(r["granted_shares"] for r in allocs)

    # Withdraw rejected grants: non-rejected claims keep identical granted_contracts (zero reallocation).
    rejected = scenario["rejected_ids"]
    orig_claim_ids = [r["claim_id"] for r in allocs]
    orig_grants_by_id = {
        r["claim_id"]: (r["granted_contracts"], r["granted_shares"])
        for r in allocs
    }
    any_rejected_had_grant = any(orig_grants_by_id[cid][0] > 0 for cid in rejected)

    withdrawn = withdraw_opening_share_capacity_grants(allocs, rejected)
    assert [r["claim_id"] for r in allocs] == orig_claim_ids
    assert {
        r["claim_id"]: (r["granted_contracts"], r["granted_shares"])
        for r in allocs
    } == orig_grants_by_id
    assert [r["claim_id"] for r in withdrawn] == orig_claim_ids

    for row in withdrawn:
        cid = row["claim_id"]
        if cid in rejected:
            assert row["granted_contracts"] == 0
            assert row["granted_shares"] == 0
            assert row["allocation_status"] == "blocked"
            if any_rejected_had_grant:
                assert row["allocation_reason"] == "wheel_capacity_grant_candidate_rejected"
        else:
            orig_contracts, orig_shares = orig_grants_by_id[cid]
            assert row["granted_contracts"] == orig_contracts
            assert row["granted_shares"] == orig_shares

    assert sum(r["granted_shares"] for r in withdrawn) <= pool_cap
    assert withdrawn[order_idx[0]]["capacity_before"] == pool_cap
    for pos, idx in enumerate(order_idx):
        row = withdrawn[idx]
        assert row["capacity_before"] - row["granted_shares"] == row["capacity_after"]
        assert row["capacity_after"] >= 0
        if pos > 0:
            assert row["capacity_before"] == withdrawn[order_idx[pos - 1]]["capacity_after"]
    assert withdrawn[order_idx[-1]]["capacity_after"] == pool_cap - sum(
        r["granted_shares"] for r in withdrawn
    )


@given(
    mode=st.sampled_from(("duplicate_id", "bad_requested", "bad_multiplier", "blank_id")),
    bad_requested=st.sampled_from((0, -1, True, "bad", 1.5)),
    bad_multiplier=st.sampled_from((0, -100, 99.5, "bad")),
    blank_id=st.sampled_from(("", "   ")),
)
@example(mode="duplicate_id", bad_requested=0, bad_multiplier=0, blank_id="")
@example(mode="bad_requested", bad_requested="bad", bad_multiplier=100, blank_id="")
def test_inv7_invalid_or_duplicate_claim_blocks_whole_pool_only(
    mode: str,
    bad_requested: Any,
    bad_multiplier: Any,
    blank_id: str,
) -> None:
    pool_nvda = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": 1000,
        "shares_locked": 0,
        "shares_reserved": 0,
    }
    pool_aapl = {
        "account": "lx",
        "symbol": "AAPL",
        "status": "available",
        "shares_eligible": 500,
        "shares_locked": 0,
        "shares_reserved": 0,
    }
    nvda_valid = {
        "claim_id": "nvda-valid",
        "strategy_family": "covered_call",
        "account": "lx",
        "symbol": "NVDA",
        "requested_contracts": 1,
        "multiplier": 100,
    }
    nvda_bad: dict[str, Any] = {
        "claim_id": "nvda-bad",
        "strategy_family": "wheel",
        "account": "lx",
        "symbol": "NVDA",
        "requested_contracts": 1,
        "multiplier": 100,
    }
    if mode == "duplicate_id":
        nvda_bad["claim_id"] = "nvda-valid"
    elif mode == "bad_requested":
        nvda_bad["requested_contracts"] = bad_requested
    elif mode == "bad_multiplier":
        nvda_bad["multiplier"] = bad_multiplier
    else:
        nvda_bad["claim_id"] = blank_id

    aapl_valid = {
        "claim_id": "aapl-valid",
        "strategy_family": "covered_call",
        "account": "lx",
        "symbol": "AAPL",
        "requested_contracts": 1,
        "multiplier": 100,
    }
    allocs = allocate_opening_share_capacity(
        [pool_nvda, pool_aapl],
        [nvda_valid, nvda_bad, aapl_valid],
    )
    for row in allocs[:2]:
        assert row["granted_contracts"] == 0
        assert row["granted_shares"] == 0
        assert row["allocation_status"] == "blocked"
        assert row["allocation_reason"] in {"share_capacity_claim_invalid", "share_capacity_pool_invalid"}
    assert allocs[2]["granted_contracts"] == 1
    assert allocs[2]["granted_shares"] == 100
    assert allocs[2]["allocation_status"] == "allocated"


@st.composite
def _inv7_revalidation_scenario(draw: st.DrawFn) -> dict[str, Any]:
    eligible = draw(st.integers(0, 2000))
    n_lots = draw(st.integers(0, 4))
    lots = [
        {
            "account": "lx",
            "symbol": "NVDA",
            "option_type": "call",
            "side": "short",
            "status": "open",
            "contracts_open": draw(st.integers(0, 3)),
            "multiplier": draw(st.sampled_from((50, 100, 200))),
        }
        for _ in range(n_lots)
    ]
    n_batches = draw(st.integers(0, 4))
    batches = [
        {
            "account": "lx",
            "symbol": "NVDA",
            "lifecycle_status": "active",
            "active_intent_reserved_shares": draw(st.integers(0, 300)),
        }
        for _ in range(n_batches)
    ]
    return {
        "eligible": eligible,
        "lots": lots,
        "lots_perm": draw(st.permutations(lots)),
        "batches": batches,
        "batches_perm": draw(st.permutations(batches)),
        "requested_contracts": draw(st.integers(1, 5)),
    }


@given(scenario=_inv7_revalidation_scenario())
@example(
    scenario={
        "eligible": 500,
        "lots": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "option_type": "call",
                "side": "short",
                "status": "open",
                "contracts_open": 2,
                "multiplier": 100,
            }
        ],
        "lots_perm": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "option_type": "call",
                "side": "short",
                "status": "open",
                "contracts_open": 2,
                "multiplier": 100,
            }
        ],
        "batches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "lifecycle_status": "active",
                "active_intent_reserved_shares": 100,
            }
        ],
        "batches_perm": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "lifecycle_status": "active",
                "active_intent_reserved_shares": 100,
            }
        ],
        "requested_contracts": 3,
    }
)
def test_inv7_revalidate_opening_share_coverage_conservation_and_order_invariance(
    scenario: dict[str, Any],
) -> None:
    base_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": scenario["eligible"],
        "shares_locked": 0,
        "shares_reserved": 0,
        "capacity_identity_hash": "prior-id",
    }
    expected_locked = sum(lot["contracts_open"] * lot["multiplier"] for lot in scenario["lots"])
    expected_reserved = sum(b["active_intent_reserved_shares"] for b in scenario["batches"])

    reval1 = revalidate_opening_share_coverage(
        base_fact, scenario["lots"], scenario["batches"], account="lx", symbol="NVDA"
    )
    reval2 = revalidate_opening_share_coverage(
        base_fact, scenario["lots_perm"], scenario["batches_perm"], account="lx", symbol="NVDA"
    )
    assert reval1 == reval2
    assert reval1["shares_locked"] == expected_locked
    assert reval1["shares_reserved"] == expected_reserved
    assert reval1["shares_available_for_cover"] == max(
        0, scenario["eligible"] - expected_locked - expected_reserved
    )

    claim = {
        "claim_id": "cc-after-reval",
        "strategy_family": "covered_call",
        "account": "lx",
        "symbol": "NVDA",
        "requested_contracts": scenario["requested_contracts"],
        "multiplier": 100,
    }
    alloc = allocate_opening_share_capacity([reval1], [claim])[0]
    if expected_locked + expected_reserved <= scenario["eligible"]:
        assert reval1["status"] == "available"
        expected_cap = scenario["eligible"] - expected_locked - expected_reserved
        assert alloc["granted_shares"] <= expected_cap
        assert alloc["capacity_before"] == expected_cap
        assert alloc["capacity_before"] - alloc["granted_shares"] == alloc["capacity_after"]
    else:
        assert reval1["status"] == "unavailable"
        assert reval1["reason"] == "share_capacity_oversubscribed"
        assert alloc["granted_contracts"] == 0
        assert alloc["granted_shares"] == 0
