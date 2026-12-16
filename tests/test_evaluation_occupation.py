"""Capital uses time intervals and identified physical resources, not maxima or summed claims."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.ledger import TradeEvent, ContractKey
from test_evaluation_phase1 import START, END, DAY, SCOPE, BATCH, example, option, report, val


@pytest.mark.parametrize("damage", ["no_history", "account_only", "missing_start", "overlap", "bad_call",
    "wrong_shares", "wrong_asset", "wrong_source", "missing_price", "duplicate_collateral", "zero_when_open",
    "malformed_assets", "out_of_range", "negative_start", "null_terms_ref", "empty_asset_ref"])
def test_unknown_is_not_flat_and_invalid_occupation_cannot_change_earnings(tmp_path, damage):
    writer, facts = example(tmp_path)
    rows = facts["cross_broker_asset_snapshots"]
    coverage = rows[3]["assets"][0]
    if damage == "no_history":
        rows.clear()
    elif damage == "account_only":
        rows[0].pop("strategy_occupation_complete_verified")
    elif damage == "missing_start":
        rows.pop(0)
    elif damage == "overlap":
        rows[1]["start_at_ms"] -= 1
    elif damage == "bad_call":
        coverage["strategy_exposures"][-1]["open_event_id"] = "not-this-cc"
    elif damage == "wrong_shares":
        coverage["shares"] = 99
    elif damage == "wrong_asset":
        coverage["stock_lot_id"] = "active"
    elif damage == "wrong_source":
        rows[1]["assets"][0]["strategy_exposures"][0]["open_event_id"] = "another"
    elif damage == "missing_price":
        coverage["valuation_verified"] = False
    elif damage == "duplicate_collateral":
        rows[1]["assets"].append({**rows[1]["assets"][0], "asset_id": "different-name-same-guarantee"})
    elif damage == "zero_when_open":
        rows[1]["assets"] = []
    elif damage == "malformed_assets":
        rows[0]["assets"] = None
    elif damage in {"out_of_range", "negative_start"}:
        coverage["strategy_exposures"][-1]["allocations"] = [
            {"open_event_id": "cc", "shares": 100, "share_start": 100 if damage == "out_of_range" else -1}]
    elif damage == "null_terms_ref":
        facts["settlement_confirmations"][0]["evidence_refs"] = [None]
    elif damage == "empty_asset_ref":
        coverage["evidence_refs"] = [" "]
    home = report(writer, facts)["homepage"][0]
    assert val(home["earnings"], "net_pnl") == 154
    capital = home["capital_efficiency"]
    assert capital["holding_days"] is None
    assert capital["full_period_average"]["value"] is None and capital["full_period_return"]["value"] is None


def test_same_currency_assets_reused_across_accounts_overlap_time_only(tmp_path):
    writer, facts = example(tmp_path)
    writer.upsert_trade_event(option("sy-put", "open", 10, price="1", account="sy"))
    writer.upsert_trade_event(option("sy-close", "close", 28, target="sy-put", price=".70", account="sy"))
    rows = facts["cross_broker_asset_snapshots"]
    flat = {**rows[0], "account": "sy"}
    collateral = deepcopy(rows[1])
    collateral.update(account="sy", end_exclusive_at_ms=START + DAY * 28)
    collateral["assets"][0]["strategy_exposures"][0]["open_event_id"] = "sy-put"
    rows += [flat, collateral, {**flat, "start_at_ms": START + DAY * 28, "end_exclusive_at_ms": END}]
    facts["settlement_confirmations"].append({**SCOPE, "account": "sy", "kind": "contract_terms",
        "source_trade_event_id": "sy-put", "delivery_shares_per_contract": 100})
    result = report(writer, facts, eval_view="account")
    home, = result["homepage"]
    assert val(home["earnings"], "net_pnl") == 184
    capital = home["capital_efficiency"]
    assert Decimal(capital["capital_days"]) == 189000 + 9500 * 18
    assert val(capital, "full_period_average") == 12000
    assert val(capital, "holding_period_average") == 18000
    assert val(capital, "full_period_return") == Decimal(184) / 12000
    assert Decimal(capital["holding_days"]) == 20
    assert {Decimal(r["capital_efficiency"]["holding_days"]) for r in result["detail"]["rows"]} == {18, 20}


def test_derive_occupied_times_from_opening_terms_and_verified_price_intervals_only(tmp_path):
    writer, facts = example(tmp_path)
    segments = facts["cross_broker_asset_snapshots"]
    segments[:] = [segments[0], segments[3]]  # Explicitly flat, then exact CC coverage.
    facts["supplemental_valuation_marks"].append({**SCOPE, "fact_id": "holding", "instrument_key":
        facts["supplemental_valuation_marks"][0]["instrument_key"], "price_basis": "broker_book",
        "effective_at_ms": START + 20 * DAY, "balance_boundary": "both", "valid_until_ms": END, "price": "94"})
    capital = report(writer, facts)["homepage"][0]["capital_efficiency"]
    assert val(capital, "full_period_average") == 6300
    facts["supplemental_valuation_marks"][-1].pop("valid_until_ms")
    capital = report(writer, facts)["homepage"][0]["capital_efficiency"]
    assert capital["full_period_average"]["missing_reasons"] == ["stock_interval_valuation_missing"]


def test_cc_split_across_assigned_and_active_stock_does_not_take_active_pnl(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    coverage = facts["cross_broker_asset_snapshots"][3]["assets"]
    coverage[0]["strategy_exposures"][1].update(shares=90, value="8460")
    coverage.append({**coverage[0], "asset_id": "active-backup", "stock_lot_id": "active", "shares": 10,
                     "occupied_value": "940", "strategy_exposures": [{"strategy": "cc", "open_event_id": "cc",
                                                                      "shares": 10, "value": "940"}]})
    home = report(writer, facts)["homepage"][0]
    assert val(home["earnings"], "net_pnl") == 154
    assert Decimal(home["capital_efficiency"]["capital_days"]) == 189000 + 940 * 7
    coverage[0]["strategy_exposures"][0]["shares"] = 70
    assert report(writer, facts)["homepage"][0]["capital_efficiency"]["capital_days"] is None


def test_two_calls_on_same_active_lot_must_prove_disjoint_coverage(tmp_path):
    writer, facts = example(tmp_path)
    raw = {"side": "buy", "acquisition_method": "active_buy",
           "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}
    writer.upsert_trade_event(TradeEvent(event_id="held", lot_id="held", event_type="open", event_time_ms=START - DAY,
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol="SYNTH", asset_type="stock",
                                              option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(300), price=Decimal(74), currency="USD", source="synthetic", asset_type="stock", raw_payload=raw))
    cc = option("cc2", "open", 21, option_type="call", strike="110", price=".90", fee="1")
    writer.upsert_trade_event(cc)
    writer.upsert_trade_event(replace(cc, event_id="endcc2", lot_id=None, target_lot_id="cc2", event_type="close",
        event_time_ms=START + 28 * DAY, raw_payload={**cc.raw_payload, "side": "buy"}))
    facts["settlement_confirmations"].append({**SCOPE, "kind": "contract_terms",
        "source_trade_event_id": "cc2", "delivery_shares_per_contract": 100})
    coverage = facts["cross_broker_asset_snapshots"][3]["assets"]
    assert coverage[0]["stock_lot_id"] == BATCH
    coverage[0]["strategy_exposures"].pop()
    claims = [{"open_event_id": "cc", "shares": 100}, {"open_event_id": "cc2", "shares": 100}]
    coverage.append({**coverage[0], "asset_id": "active-batch", "stock_lot_id": "held", "shares": 300,
                     "occupied_value": "28200", "strategy_exposures": [{"strategy": "cc", "value": "18800", "allocations": claims}]})
    assert report(writer, facts)["homepage"][0]["capital_efficiency"]["capital_days"] is None
    claims[0]["share_start"], claims[1]["share_start"] = 0, 50
    assert report(writer, facts)["homepage"][0]["capital_efficiency"]["capital_days"] is None
    claims[1]["share_start"] = 100
    assert Decimal(report(writer, facts)["homepage"][0]["capital_efficiency"]["capital_days"]) == 189000 + 18800 * 7


def test_explicit_flat_strategy_without_options_differs_from_empty_history(tmp_path):
    writer, facts = example(tmp_path)
    flat = {**facts["cross_broker_asset_snapshots"][0], "account": "sy", "end_exclusive_at_ms": END}
    facts["cross_broker_asset_snapshots"] = [flat]
    home, = report(writer, facts, accounts=("sy",))["homepage"]
    capital = home["capital_efficiency"]
    assert val(capital, "full_period_average") == 0 and capital["holding_days"] == "0"
    assert capital["holding_period_average"]["status"] == "not_applicable"
    assert capital["full_period_return"]["value"] is None
    assert home["earnings"]["net_pnl"]["value"] is None
    flat.pop("strategy_occupation_complete_verified")
    unproven = report(writer, facts, accounts=("sy",))
    assert not unproven["homepage"]
    assert unproven["quality"]["strategy_coverage"]["missing_reasons"] == ["strategy_activity_unproven"]
