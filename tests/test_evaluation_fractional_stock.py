"""Fractional Futu shares are inventory, not evidence of deliverability."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json

import pytest

from src.application.performance import evaluation_archive, evaluation_retention
from domain.domain.performance.evaluation_window import EvaluationWindow
from test_evaluation_archive import EXTERNAL, TICK, archive, evaluate, runtime
from test_evaluation_collateral import lock, stock as stock_proof
from test_evaluation_dynamic_pool import active, details, point, statement
from test_evaluation_futu_stock_value import assigned, lots, stock
from test_evaluation_phase1 import START, WINDOW, option, report, val
from test_evaluation_resource_observations import PHYSICAL, configure, funds, lots as collateral, resources, scoped
from test_evaluation_retention import _collect, _db, _fresh_query, _homes, _rotate, _state, _STOCK, option_row


@pytest.mark.parametrize("market", ["us", "hk"])
def test_two_real_bindings_regular_scans_then_restart_without_run_directory(tmp_path, monkeypatch, market):
    config, _ = runtime(tmp_path, monkeypatch, market)
    configure(config, "SYNTH" if market == "us" else "00700", True)
    cfg = json.loads(config.read_bytes())
    second = "27182818"
    cfg["accounts"].append("beta")
    cfg["account_settings"]["beta"] = {"type": "futu", "futu": {"account_id": second, "trd_env": "REAL"}}
    config.write_text(json.dumps(cfg))
    writer = _db(tmp_path)
    before = {}
    for account in cfg["accounts"]:
        writer.upsert_trade_event(option(account+"-p", "open", 0, price="2", account=account))
        writer.upsert_trade_event(replace(option(account+"-h", "open", 1, symbol="00700", currency="HKD",
                                                 price="4", account=account), multiplier=500))
    for account, external, qty, ask in (("lx", EXTERNAL, "100", 1), ("beta", second, "0.625", 1.5)):
        rows = [dict(_STOCK, qty=qty, can_sell_qty=qty, market_val=str(94*Decimal(qty))),
                dict(stock("HKD", shares=500, price="90", total="45000"), acc_id=external, can_sell_qty=500),
                option_row(price=ask), option_row(hk=True)]
        with monkeypatch.context() as patch:
            assert _collect(tmp_path, patch, rows, account=account, external=external, run="tick-" + account,
                            balance=[funds(acc_id=external)], balance_at=TICK-2, market=market) == ["ok"]
        path, = (tmp_path / "output_accounts" / account / "state/evaluation_books").glob("*/*.json")
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        saved = json.loads(path.read_bytes())
        assert saved["account"] == account and saved["revision"] == 1
        usd, = [r for r in saved["observations"] if r["currency"] == "USD"]
        assert usd["positions"][0]["total_shares"] == qty
        assert Decimal(usd["resources"]["stocks"]["SYNTH"]["sellable"]) == Decimal(qty)
        assert all(r["account"] == account for r in saved["observations"])
        assert not any(x in path.read_text() for x in (external, "acc_id", "source_row", "order_id"))
        data = _fresh_query(tmp_path, market, account)
        assert data["period"]["valuation_end_at_ms"] == TICK
        assert data["quality"]["archive"]["observations"] == 2
        assert val(_homes(data)["USD"], "net_pnl") == (2 - Decimal(ask))*100
        assert val(_homes(data)["HKD"], "net_pnl") == 1500
        points = resources(data)
        assert all(pt["account"] == account for pt in points.values())
        assert points["USD", "SYNTH"]["sellable_count"] == 1
        assert points["USD" if market == "us" else "HKD", None]["last_observed_at_ms"] == TICK-2
        before[account] = data
    _rotate(tmp_path)
    for account in before:
        assert _fresh_query(tmp_path, market, account) == before[account]


@pytest.mark.parametrize("qty,expected", [
    ("0.5", "insufficient_observed"), ("99.99999999", "insufficient_observed"),
    ("100", "unknown"), ("100.00000001", "unknown"), ("130.125", "unknown"),
])
def test_sellable_and_held_never_certify_the_cc(tmp_path, monkeypatch, qty, expected):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    row = dict(_STOCK, qty=qty, market_val=str(94*Decimal(qty)), can_sell_qty=qty)
    assert _collect(tmp_path, monkeypatch, [row]) == ["ok"]
    _rotate(tmp_path)
    data = evaluate(writer)
    item = collateral(data)["c"]
    assert item["opening"] == "unknown" and item["lifetime"] == expected
    assert item["sufficient_count"] == 0 and item["observation_count"] == 1
    assert resources(data)["USD", "SYNTH"]["sellable_count"] == 1


@pytest.mark.parametrize("currency", ["USD", "HKD"])
@pytest.mark.parametrize("qty,priced", [("199.999999", False), ("209.875", False), ("210.625", True)])
@pytest.mark.parametrize("delta", [0, 1])
def test_fractional_book_prices_only_backed_assigned_lots(tmp_path, monkeypatch, currency, qty, priced, delta):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, currency)
    symbol = "SYNTH" if currency == "USD" else "00700"
    writer.upsert_trade_event(active("held", -2, 10, 74, symbol=symbol, currency=currency))
    value = Decimal(qty)*96 + Decimal(delta)/100
    archive(tmp_path, raw_rows=[stock(currency, shares=qty, price="96", total=str(value))])
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    rows = lots(result)
    assert len(rows) == 2
    amount = val(_homes(result)[currency], "known_subtotal")
    if not priced:
        assert all(row["closing_signed_value"]["value"] is None for row in rows)
        assert amount == 400
        return
    expected = (value*200/Decimal(qty)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    assert sum(val(row, "closing_signed_value") for row in rows) == expected
    assert amount == 400 + expected - 19000
    for row in rows:
        mark = row["stock_book_allocation"]["closing"]
        assert mark["total_shares"] == qty and Decimal(mark["market_value"]) == value


def test_original_pair_is_readable_but_a_same_revision_barrier_is_not_repair_authority(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    rows = [dict(_STOCK, qty="0.125", market_val="11.75"), option_row()]
    assert _collect(tmp_path, monkeypatch, rows) == ["ok"]
    payload, digest, config = evaluation_archive._receipt(tmp_path, "tick-1", "lx", with_config=True)
    book, = _state(tmp_path)
    recovered = evaluation_archive._observations(payload, digest, "lx", EXTERNAL, TICK, 1, config)
    assert json.loads(book.read_bytes())["observations"] == recovered
    evaluation_retention.retain_generation(tmp_path, "lx", recovered[0]["physical_account_ref"],
                                           recovered[0]["snapshot_id"], TICK, 1, None)
    for rotated in (False, True):
        if rotated:
            _rotate(tmp_path)
        data = evaluate(writer)
        assert data["quality"]["archive"]["rejected"]["archive_position_unverified"] == 1
        assert data["period"]["snapshot_status"] == "unavailable"
        assert _homes(data)["USD"]["known_subtotal"]["value"] is None


@pytest.mark.parametrize("free,reserved,expected", [
    (100, 0, "sufficient"), (0, 100, "sufficient"), (0, 0, "unknown"),
    ("100.5", 0, "unknown"), (0, "100.5", "unknown"), (1, 100, "unknown"),
])
def test_only_explicit_whole_share_proofs_can_satisfy_a_call(tmp_path, monkeypatch, free, reserved, expected):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    row = dict(_STOCK, qty="100.5", market_val="9447", can_sell_qty="100.5")
    assert _collect(tmp_path, monkeypatch, [row]) == ["ok"]
    credential = stock_proof(1, free, 100.5, reservations=[lock("c", reserved)] if reserved else [])
    credential.update(continuous_verified=True, valid_until_ms=WINDOW.effective_end_exclusive_at_ms)
    result = collateral(scoped(writer, [credential]))["c"]
    assert result["opening"] == result["lifetime"] == expected


@pytest.mark.parametrize("issue", [
    "wrong-account", "currency", "simulated", "mismatch", "negative", "alias", "non-native", "withdrawn",
])
def test_fractional_stock_cannot_bypass_source_and_revision_checks(tmp_path, monkeypatch, issue):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, count=1)
    old = stock(shares="100.125", price=96, total=9612)
    archive(tmp_path, raw_rows=[old])
    assert val(lots(evaluate(writer))[0], "closing_signed_value") == 9600

    def change(_, book):
        row = book["rows"][0]
        src = row["source_row"]
        book["revision"] = 2
        if issue == "wrong-account":
            src["acc_id"] = "27182818"
        elif issue == "currency":
            src["currency"] = "HKD"
        elif issue == "simulated":
            src["trd_env"] = "SIMULATE"
        elif issue == "mismatch":
            row["quantity"] = "100"
        elif issue == "negative":
            src["qty"] = "-100.125"
        elif issue == "alias":
            src["quantity"] = "100.126"
        elif issue == "non-native":
            book["source_evidence"][0]["source"] = "unknown"
        else:
            book["withdrawn"] = True

    archive(tmp_path, "revision", raw_rows=[old], mutate=change)
    result = evaluate(writer)
    assert result["period"]["snapshot_status"] == "unavailable"
    assert lots(result)[0]["closing_signed_value"]["value"] is None
    assert val(_homes(result)["USD"], "known_subtotal") == 200


@pytest.mark.parametrize("problem", ["time", "value", "partial-option", "bad-sellable"])
def test_independent_fields_remain_visible_but_do_not_invent_prices(tmp_path, monkeypatch, problem):
    writer = assigned(tmp_path, count=1)
    writer.upsert_trade_event(option("open", "open", 1, price="2"))
    item = dict(_STOCK, qty="100.25", market_val="9423.50", can_sell_qty="100.25")
    contract = option_row()
    if problem == "time":
        item["source_as_of_utc"] = datetime.fromtimestamp((TICK-1)/1000, timezone.utc).isoformat()
    elif problem == "value":
        item["market_val"] = "9423.56"  # one cent beyond the quote and value rounding envelope
    elif problem == "partial-option":
        contract = option_row(size=1.25)
    else:
        item["sellable_qty"] = "100.125"
    assert _collect(tmp_path, monkeypatch, [item, contract], balance=[funds()], balance_at=TICK-1) == ["ok"]
    _rotate(tmp_path)
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert resources(result)["USD", None]["last_observed_at_ms"] == TICK-1
    assert resources(result)["USD", "SYNTH"]["sellable_count"] == int(problem not in ("time", "bad-sellable"))
    value = lots(result)[0]["closing_signed_value"]["value"]
    if problem in ("time", "value"):
        assert value is None
    else:
        assert Decimal(value) == 9400
    assert val(_homes(result)["USD"]["components"]["option"], "known_subtotal") == (
        200 if problem == "partial-option" else 300)


@pytest.mark.parametrize("market,currency,symbol,size", [("us", "USD", "SYNTH", 100), ("hk", "HKD", "00700", 500)])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_row_clock_binds_fractional_price_and_cover_after_rotation(tmp_path, monkeypatch, market, currency,
                                                                 symbol, size, offset):
    writer = assigned(tmp_path, currency, count=1)
    writer.upsert_trade_event(option("c", "open", 7, symbol=symbol, currency=currency, option_type="call", contracts=2))
    writer.upsert_trade_event(replace(option("p", "open", 8, symbol=symbol, currency=currency, price="2"),
                                      multiplier=size))
    row = dict(stock(currency, shares="100.25", price="94", total="9423.51"), can_sell_qty="100.25",
               observed_at_utc=datetime.fromtimestamp(TICK/1000, timezone.utc).isoformat(),
               as_of_utc=datetime.fromtimestamp((TICK+offset)/1000, timezone.utc).isoformat())
    assert _collect(tmp_path, monkeypatch, [row, option_row(hk=market == "hk")], market=market,
                    balance=[funds()], balance_at=TICK-1) == ["ok"]
    before = evaluate(writer, config_key=market)
    _rotate(tmp_path)
    data = _fresh_query(tmp_path, market)
    assert data == before and data["period"]["valuation_end_at_ms"] == TICK
    assert resources(data)[currency, None]["last_observed_at_ms"] == TICK-1
    stock_point = resources(data)[currency, "0700.HK" if market == "hk" else symbol]
    assert stock_point["missing"].get("stock_time_conflict", 0) == int(bool(offset))
    assert collateral(data)["c"]["lifetime"] == ("unknown" if offset else "insufficient_observed")
    ending = lots(data)[0]["closing_signed_value"]["value"]
    assert ending == (None if offset else "9400.009975")
    assert val(_homes(data)[currency], "known_subtotal") == 200 + size + (0 if offset else Decimal("-99.990025"))


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_active_fraction_in_pool_valued_once_and_never_a_delivery_proof(tmp_path, monkeypatch, offset):
    runtime(tmp_path, monkeypatch)
    writer = _db(tmp_path)
    writer.upsert_trade_event(active("held", -1, "100.5", 90, symbol="SYNTH"))
    period = EvaluationWindow("observation", START - 1, TICK)
    points = []
    for n, (t, price) in enumerate(((START-1, 90), (TICK, 96))):
        row = stock(shares="100.5", price=price, total=str(Decimal("100.5")*price))
        row["as_of_utc"] = datetime.fromtimestamp((t+n*offset)/1000, timezone.utc).isoformat()
        archive(tmp_path, f"tick-{n}", at=t, raw_rows=[row])
        points.append(point(t, 10000, ("held", "SYNTH", "100.5", "100.5")))
    history = statement(period, points, monitors={"SYNTH": True})
    history["physical_account_ref"] = PHYSICAL
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_pool_history": [history]}
    result = report(writer, facts, accounts=("lx",), period=period, eval_view="capital")
    row, = details(result, "allocation")
    if offset:
        assert row.get("closing_equity") is None and row.get("excluded_active_pnl") is None
        assert row["allocated_return"]["value"] is None
    else:
        assert Decimal(row["strategy_pnl"]) == 0 and Decimal(row["excluded_active_pnl"]) == 603
    holding, = details(result, "shares")
    assert Decimal(holding["allocated_active_shares"]) == Decimal("100.5")
    assert holding["unlocked_deliverable_shares"]["value"] is None


@pytest.mark.parametrize("available,allocation,basis,expected", [
    ("105.5", 100, False, None), (105, 100, False, 5), (None, 100, False, None),
    (105, "99.5", False, None), (105, 100, None, None), (5, 100, True, 5),
    ("5.5", 100, True, None), (5, 100, "unverified-lock", None), (105, 100, "no-proof", None),
])
def test_cc_coverage_requires_proven_whole_shares(tmp_path, available, allocation, basis, expected):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    baseline = {"account": "lx", "broker": "futu", "symbol": "SYNTH", "at_ms": WINDOW.effective_end_exclusive_at_ms,
                "total_shares": "105.5", "can_sell_qty": available, "lots": [{"stock_lot_id": "a", "shares": 100}],
                "contract_terms": [{"open_event_id": "c", "delivery_shares_per_contract": 100}],
                "cc_allocations": [{"open_event_id": "c", "stock_lot_id": "a", "shares": allocation}]}
    if basis != "no-proof":
        baseline["evidence_refs"] = ["synthetic-coverage"]
    if basis is not None:
        baseline["can_sell_excludes_locked"] = basis in (True, "unverified-lock")
    if basis is True:
        baseline.update(locked_deliverable_verified=True, locked_deliverable=100)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "stock_inventory_baselines": [baseline]}
    data = report(writer, facts, account="lx")
    row, = data["analysis"]["capital"]["cc_coverage"]
    free = row["unlocked_deliverable_shares"]["value"]
    assert (Decimal(free) if free is not None else None) == expected
    assert row["held_shares"] == "105.5"
    assert row["unattributed_shares"] == "5.5"


def test_can_sell_without_a_delivery_basis_is_not_an_offer_even_without_an_open_call(tmp_path):
    writer = _db(tmp_path)
    baseline = {"account": "lx", "broker": "futu", "symbol": "SYNTH", "at_ms": WINDOW.effective_end_exclusive_at_ms,
                "total_shares": "105.5", "can_sell_qty": 105}
    data = report(writer, {"schema_version": "performance_evaluation_evidence.v1",
                           "stock_inventory_baselines": [baseline]}, account="lx")
    row, = data["analysis"]["capital"]["cc_coverage"]
    assert row["held_shares"] == row["unattributed_shares"] == "105.5"
    assert row["unlocked_deliverable_shares"]["value"] is None


@pytest.mark.parametrize("delta", [
    {"withdrawn": True},
    {"revoked": True},
    {"environment": "SIMULATE"},
    {"trd_env": "SIMULATE"},
    {"trade_env": "SIMULATE"},
    {"broker_account_ref": {"environment": "SIMULATE"}},
    {"broker_account_ref": "bad"},
    {"_trade_intake_source": {"trade_env": "SIMULATE"}},
    {"execution_input": {"broker_account_ref": {"environment": "SIMULATE"}}},
    {"lots": [{"stock_lot_id": "a", "shares": 100, "withdrawn": True}]},
    {"cc_allocations": [{"open_event_id": "c", "stock_lot_id": "a", "shares": 100, "environment": "SIMULATE"}]},
    {"contract_terms": [{"open_event_id": "c", "delivery_shares_per_contract": 100, "broker_account_ref": {"trd_env": "SIMULATE"}}]},
])
def test_cc_coverage_rejects_withdrawn_revoked_or_simulated_baseline_without_leaking_held_shares(tmp_path, delta):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    base = {
        "account": "lx", "broker": "futu", "symbol": "SYNTH", "at_ms": WINDOW.effective_end_exclusive_at_ms,
        "total_shares": 100, "can_sell_qty": 100, "can_sell_excludes_locked": False, "evidence_refs": ["proof"],
        "lots": [{"stock_lot_id": "a", "shares": 100}],
        "contract_terms": [{"open_event_id": "c", "delivery_shares_per_contract": 100}],
        "cc_allocations": [{"open_event_id": "c", "stock_lot_id": "a", "shares": 100}],
    }
    data = report(writer, {"schema_version": "performance_evaluation_evidence.v1",
                           "stock_inventory_baselines": [{**base, **delta}]}, account="lx")
    row, = data["analysis"]["capital"]["cc_coverage"]
    assert "held_shares" not in row and "unattributed_shares" not in row
    assert row["locked_shares"]["missing_reasons"] == ["stock_inventory_evidence_invalid"]
    assert row["unlocked_deliverable_shares"]["missing_reasons"] == ["stock_inventory_evidence_invalid"]

    # Valid + withdrawn/simulated conflict also must not leak held_shares.
    conflict = report(writer, {"schema_version": "performance_evaluation_evidence.v1",
                               "stock_inventory_baselines": [base, {**base, **delta}]}, account="lx")
    crow, = conflict["analysis"]["capital"]["cc_coverage"]
    assert "held_shares" not in crow and "unattributed_shares" not in crow
    assert crow["locked_shares"]["missing_reasons"] == ["stock_inventory_baseline_conflict"]
