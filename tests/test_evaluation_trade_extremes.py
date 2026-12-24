"""Single-trade risk reuses native complete-cycle amounts and branch identity."""
from dataclasses import replace
from decimal import Decimal
import json

from domain.domain.performance.period import PeriodRequest, normalize_performance_period
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.performance.service import build_option_period_performance
from test_evaluation_hand_calculation import _option


def test_native_trade_extremes_without_equity_bindings_and_capital_proof_boundaries(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "extremes.sqlite3")
    for identity, day, price in [("a", 10, "7"), ("b", 11, "3"), ("c", 12, "1"), ("d", 13, "2")]:
        writer.upsert_trade_event(_option(identity, "open", "2026-09-01T10:00:00", price="2"))
        writer.upsert_trade_event(_option(identity + "-close", "close", f"2026-09-{day:02}T10:00:00", target=identity, price=price))
    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    evidence = tmp_path / "capital.json"
    facts = {"schema_version": "performance_evaluation_evidence.v1", "settlement_confirmations": []}
    def report():
        evidence.write_text(json.dumps(facts))
        return build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
            configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    result = report()
    risk = result["analysis"]["account_risk"]["accounts"][0]["metrics"]
    assert risk["max_drawdown"]["value"] is None  # no equity/calendar binding
    extreme = risk["single_trade_extremes"]["populations"][0]
    assert extreme["sample_n"] == 4
    assert Decimal(extreme["max_loss_amount"]["value"]) == 500
    assert extreme["max_loss_rate"]["value"] is None
    assert extreme["longest_losing_count"]["value"] == 2
    assert extreme["longest_losing_count"]["periods"][0]["cumulative_loss_amount"] == "600.000000"
    samples = result["analysis"]["trade_quality"]["sample_groups"][0]["samples"]
    assert len({r["sample_id"] for r in samples}) == 4
    for sample in samples:
        if Decimal(sample["net_pnl"]) >= 0:
            continue
        facts["settlement_confirmations"].append({"kind": "opening_occupied_capital", "account": "lx", "broker": "futu", "currency": "CNY",
            **{key: sample[key] for key in ("sample_id", "contracts", "source_open_event_id", "opening_at_ms")},
            "occupied_capital": "10000", "actual_verified": True, "evidence_refs": ["actual-opening"]})
    rows = facts["settlement_confirmations"]
    rows.append(dict(rows[0]))
    assert Decimal(report()["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]["max_loss_rate"]["value"]) == Decimal("0.05")
    rows.pop()
    rows[-1]["occupied_capital"] = "0"
    assert report()["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]["max_loss_rate"]["status"] == "not_applicable"
    rows[-1]["occupied_capital"] = "-1"
    failed = report()["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]
    assert failed["max_loss_rate"]["value"] is None and failed["max_loss_amount"]["value"] == "500.000000"
    rows[-1].update(occupied_capital="10000", contracts=2)
    assert report()["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]["max_loss_rate"]["value"] is None
    rows[-1]["contracts"] = 1
    rows.append({**rows[-1], "occupied_capital": "11000"})
    assert report()["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]["max_loss_rate"]["value"] is None


def test_pending_cycles_do_not_poison_other_accounts(tmp_path):
    from domain.domain.ledger import ContractKey
    writer = SQLiteOptionPositionsRepository(tmp_path / "scopes.sqlite3")
    for account in ("lx", "sy"):
        opened = _option(account, "open", "2026-09-01T10:00:00", price="2")
        closed = _option(account + "-close", "close", "2026-09-10T10:00:00", target=account, price="0.5")
        key = ContractKey.from_values(**{**opened.contract_key.to_dict(), "account": account})
        if account == "lx":
            closed = replace(closed, raw_payload={**closed.raw_payload, "close_type": "cause_pending"})
        writer.upsert_trade_event(replace(opened, contract_key=key))
        writer.upsert_trade_event(replace(closed, contract_key=key))
    result = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
        configured_accounts=["lx", "sy"], config_key="us", basis="evaluation")
    by_account = {r["account"]: r["metrics"]["single_trade_extremes"]["populations"][0] for r in result["analysis"]["account_risk"]["accounts"]}
    assert by_account["lx"]["max_loss_amount"]["value"] is None
    assert by_account["sy"]["max_loss_amount"]["value"] == "0"
    assert by_account["sy"]["max_loss_rate"]["value"] == "0"  # no loss needs no capital proof


def test_no_samples_and_simultaneous_loss_breakeven_are_distinct():
    from domain.domain.performance.evaluation_trade_extremes import trade_extremes
    group = {"account": "lx", "broker": "futu", "currency": "USD", "strategy": "csp", "evaluation_object": "strategy_cycle",
             "samples": [], "pending_n": 0, "historical_unresolved_n": 0}
    def evaluate():
        return trade_extremes([group], [], account="lx", broker="futu", currency="USD")["populations"][0]
    assert evaluate()["max_loss_amount"]["status"] == "not_applicable"
    group["samples"] = [{"sample_id": identity, "contracts": 1, "source_open_event_id": identity,
                         "opening_at_ms": 1000, "completed_at_ms": at, "net_pnl": pnl}
                        for identity, at, pnl in [("loss", 2000, "-100"), ("flat", 2000, "0"), ("later", 3000, "-50")]]
    result = evaluate()
    assert result["max_loss_amount"]["value"] == "100"
    assert result["longest_losing_count"]["value"] is None
    assert result["longest_run_loss_amount"]["value"] is None
    conflicted = trade_extremes([group], [], account="lx", broker="futu", currency="USD", projection_conflict=True)
    assert conflicted["coverage"]["value"] is None
    assert conflicted["populations"][0]["max_loss_amount"]["value"] is None
    assigned = trade_extremes([group], [], account="lx", broker="futu", currency="USD", assigned_conflict=True)
    assert assigned["populations"][0]["max_loss_amount"]["value"] is None


def test_daily_no_losses_is_observed_zero():
    from domain.domain.performance.evaluation_risk import evaluate_daily_risk
    rows = [{"twr": "0.01", "evidence_refs": ["synthetic"], "start_at_ms": 1000, "end_at_ms": 2000,
             "net_pnl": {"value": "10", "missing_reasons": []}}]
    risks, _ = evaluate_daily_risk(rows, complete=True, start=1000, end=2000)
    assert risks["daily_extremes"]["max_loss_rate"]["value"] == "0"
    assert risks["daily_extremes"]["max_loss_amount"]["value"] == "0"


def test_future_native_scope_does_not_enter_historical_risk(tmp_path):
    from domain.domain.ledger import ContractKey
    writer = SQLiteOptionPositionsRepository(tmp_path / "historical.sqlite3")
    writer.upsert_trade_event(_option("old", "open", "2026-09-01T10:00:00", price="2"))
    writer.upsert_trade_event(_option("old-close", "close", "2026-09-10T10:00:00", price="3", target="old"))
    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    def report():
        return build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
            configured_accounts=["lx"], config_key="us", basis="evaluation")
    original = report()["analysis"]["account_risk"]
    future = _option("future", "open", "2026-10-05T10:00:00", price="2")
    writer.upsert_trade_event(replace(future, currency="HKD", contract_key=ContractKey.from_values(
        **{**future.contract_key.to_dict(), "broker": "ibkr"})))
    assert report()["analysis"]["account_risk"] == original


def test_assigned_conflict_gates_csp_lc_and_blank_capital_evidence_refs_fail_closed():
    from domain.domain.performance.evaluation_trade_extremes import trade_extremes

    def make_group(strategy):
        return {
            "account": "lx", "broker": "futu", "currency": "USD", "strategy": strategy,
            "evaluation_object": "strategy_cycle" if strategy in {"csp", "cc"} else "option_trade",
            "samples": [{"sample_id": "s1", "contracts": 1, "source_open_event_id": "o1",
                         "opening_at_ms": 1000, "completed_at_ms": 2000, "net_pnl": "-100"}],
            "pending_n": 0, "historical_unresolved_n": 0,
        }

    for strategy in ("csp", "csp_lc"):
        blocked = trade_extremes([make_group(strategy)], [], account="lx", broker="futu",
                                 currency="USD", assigned_conflict=True)["populations"][0]
        for key in ("max_loss_amount", "max_loss_rate", "longest_losing_count", "longest_run_loss_amount"):
            assert blocked[key]["status"] == "paused_missing_evidence"
            assert "assigned_stock_projection_unverified" in blocked[key]["missing_reasons"]
        clear = trade_extremes([make_group(strategy)], [], account="lx", broker="futu",
                               currency="USD", assigned_conflict=False)["populations"][0]
        assert clear["max_loss_amount"]["status"] == "observed" and clear["max_loss_amount"]["value"] == "100"

    for strategy in ("cc", "cc_lp", "long_call", "long_put"):
        unaffected = trade_extremes([make_group(strategy)], [], account="lx", broker="futu",
                                    currency="USD", assigned_conflict=True)["populations"][0]
        assert unaffected["max_loss_amount"]["status"] == "observed" and unaffected["max_loss_amount"]["value"] == "100"

    base_proof = {"kind": "opening_occupied_capital", "account": "lx", "broker": "futu", "currency": "USD",
                  "sample_id": "s1", "contracts": 1, "source_open_event_id": "o1", "opening_at_ms": 1000,
                  "occupied_capital": "1000", "actual_verified": True}
    for bad_refs in (["   "], ["ok", "  "], "actual-opening", [None], []):
        failed = trade_extremes([make_group("csp")], [{**base_proof, "evidence_refs": bad_refs}],
                                account="lx", broker="futu", currency="USD")["populations"][0]
        assert failed["max_loss_rate"]["status"] == "paused_missing_evidence"
        assert failed["max_loss_rate"]["missing_reasons"] == ["actual_opening_occupation_missing_or_conflicting"]
    ok = trade_extremes([make_group("csp")], [{**base_proof, "evidence_refs": ["actual-opening"]}],
                        account="lx", broker="futu", currency="USD")["populations"][0]
    assert ok["max_loss_rate"]["status"] == "observed" and Decimal(ok["max_loss_rate"]["value"]) == Decimal("0.1")
