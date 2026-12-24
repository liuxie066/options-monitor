"""Attribution proof must change neither economic behavior nor collateral evidence."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from domain.domain.combo_identity import build_combo_identity
from domain.domain.ledger import TradeEvent
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.trade_execution import EXECUTION_INPUT_VERSION, execution_identity_from_input, normalize_execution_input
from src.application.futu_position_book import evidence_digest
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_combo_membership import _assignment_pair
from test_evaluation_phase1 import SCOPE, START, option, report, val


PAIR_WINDOW = EvaluationWindow("statement", 500, 5000)
V1 = {"schema_version": "performance_evaluation_evidence.v1"}
BOUND = {**SCOPE, "environment": "REAL", "physical_account_ref": evidence_digest(["futu", "REAL", "1001"])}


def _pair(writer, mode="", suffix=""):
    _, events, (identity,) = _assignment_pair("csp_lc")
    group = identity["group_id"] + suffix
    identity["group_id"] = group
    for n, (role, row) in enumerate(zip(("funding_put", "participation_call"), events)):
        event = TradeEvent.from_dict(row)
        payload = {**event.raw_payload, "strategy_group_id": group,
                   "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}
        if mode in ("physical", "matching", "simulation", "nested_owner", "alias", "legacy_native") or (
                mode == "legacy_partial" and not n):
            payload.update(futu_account_id="1002" if n and mode == "physical" else "1001",
                           trd_env="SIMULATE" if mode == "simulation" and n else "REAL")
        if n and mode == "nested_owner":
            payload["broker_account_ref"] = {"external_account_id": "1002", "environment": "REAL"}
        event = replace(event, raw_payload=payload, lot_id=event.lot_id+suffix, event_id=event.event_id+suffix)
        if n and mode == "multiplier":
            event = replace(event, multiplier=200)
        if n and mode == "reversed":
            event = replace(event, contract_key=replace(event.contract_key, strike=Decimal("95")))
        if mode == "legacy_derived":
            event = replace(event, lot_id=None)
        lot_id = event.lot_id or "lot_" + event.event_id
        if n and mode in ("legacy_strike", "legacy_qty"):
            raw = (replace(event, contracts=2) if mode == "legacy_qty"
                   else replace(event, contract_key=replace(event.contract_key, strike=Decimal("115"))))
            writer.upsert_trade_event(raw)
            update = {"contracts": 1} if mode == "legacy_qty" else {"strike": "110"}
            writer.upsert_trade_event(replace(raw, event_id="repair", event_type="adjust", event_time_ms=1500,
                price=0, contracts=0, target_lot_id=lot_id, lot_id=None, raw_payload={"patch": update}))
        else:
            writer.upsert_trade_event(event)
        end_payload = {**payload, "side": "sell" if n else "buy"}
        if n and mode == "allocation":
            end_payload["broker_deal_completion"] = {"missing": "fill"}
        writer.upsert_trade_event(replace(event, event_type="close", event_id="exit-"+event.event_id,
            price=Decimal(1+2*n), event_time_ms=3000+n, target_lot_id=lot_id, lot_id=None, raw_payload=end_payload))
        contract = event.contract_key.to_dict()
        if mode.startswith("legacy"):
            contract.pop("asset_type")
            contract.update(strike=float(contract["strike"]), position_key=event.position_key, position_side=event.position_side)
            if n and mode == "legacy_key":
                contract["position_key"] = "wrong"
            if n and mode == "legacy_side":
                contract["position_side"] = "short"
            if n and mode == "legacy_extra":
                contract["unknown_identity"] = True
        identity[role+"_record_id"] = lot_id
        identity[role+"_open_event_id"] = event.event_id
        identity[role+"_contract_key"] = contract
    if mode == "swapped":
        for field in ("_record_id", "_open_event_id", "_contract_key"):
            left, right = "funding_put"+field, "participation_call"+field
            identity[left], identity[right] = identity[right], identity[left]
    signed = {**build_combo_identity(identity), "created_at_ms": 1200}
    writer.insert_strategy_group_identity(signed)
    return signed


@pytest.mark.parametrize(("mode", "verified", "total"), [
    ("", True, 200), ("legacy", True, 200), ("legacy_derived", True, 200), ("legacy_key", False, 200), ("legacy_side", False, 200),
    ("legacy_extra", False, 200), ("swapped", False, 200), ("multiplier", False, 300), ("reversed", False, 200),
    ("physical", False, 200), ("simulation", False, 200), ("nested_owner", False, 200), ("alias", False, 200),
    ("matching", True, 200), ("legacy_strike", False, 200), ("legacy_qty", False, 200),
    ("legacy_native", True, 200), ("legacy_partial", False, 200), ("legacy_unbound", False, 200),
    ("decision", False, 200), ("allocation", True, 100),
])
def test_only_complete_pairs_can_claim_economic_facts(tmp_path, mode, verified, total):
    writer = SQLiteOptionPositionsRepository(tmp_path / "pair.sqlite3")
    signed = _pair(writer, mode)
    data = {**V1, "physical_account_bindings": [BOUND]}
    if mode in ("legacy_native", "legacy_partial", "legacy_unbound"):
        data.pop("physical_account_bindings")
    if mode == "alias":
        data["physical_account_bindings"].append({**BOUND, "account": "another"})
    if mode == "decision":
        data["strategy_attribution_links"] = [{**SCOPE, "open_event_id": "put-open", "run_id": "no-proof"}]
    home = report(writer, data, period=PAIR_WINDOW)["homepage"][0]
    rejected = 2 if mode == "alias" else int(mode in {"physical", "simulation", "nested_owner"})
    assert home["behavior"]["unverified_execution_lots"] == rejected + int(mode == "allocation")
    assert home["behavior"]["documented_lots"] == (2 if verified else 0)
    assert home["behavior"]["classified_lots"] == 2 - rejected
    assert bool(home["by_group"]) == verified
    earnings = home["earnings"]
    if rejected == 2:
        assert home["behavior"]["known_subtotal"]["value"] is earnings["verified_subtotal"]["value"] is None
    else:
        known = 100 if rejected else total
        assert val(home["behavior"], "known_subtotal") == val(earnings, "verified_subtotal") == known
    assert earnings["coverage"]["verified_sources"] == 2 - rejected
    assert earnings["coverage"]["pending_sources"] == rejected
    if mode == "allocation":
        # Both openings are proven. Only the long leg's exit lacks a valid split.
        assert earnings["coverage"]["amounts_missing"] == 1
        group, = home["by_group"]
        assert group["net_pnl"]["value"] is None and val(group, "verified_subtotal") == 100
    assert writer.get_strategy_group_identity(signed["group_id"]) == signed


@pytest.mark.parametrize("competition", [False, True])
def test_shared_leg_does_not_leave_a_verified_orphan(tmp_path, competition):
    writer = SQLiteOptionPositionsRepository(tmp_path / "pair.sqlite3")
    first = _pair(writer)
    _pair(writer, suffix="-unrelated")
    _, (_, call), _ = _assignment_pair("csp_lc")
    third = replace(TradeEvent.from_dict(call), event_id="C", lot_id="C-lot", raw_payload={"side": "buy",
                    "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    writer.upsert_trade_event(third)
    writer.upsert_trade_event(replace(third, event_id="exit-C", lot_id=None, target_lot_id="C-lot",
        event_type="close", event_time_ms=3003, raw_payload={**third.raw_payload, "side": "sell"}))
    if competition:
        claim = build_combo_identity({**first, "group_id": "AC", "participation_call_record_id": "C-lot",
                                      "participation_call_open_event_id": "C"})
        writer.insert_strategy_group_identity({**claim, "created_at_ms": 1201})
    result = report(writer, period=PAIR_WINDOW, eval_view="trade")
    home = result["homepage"][0]
    assert val(home["behavior"], "known_subtotal") == 400
    assert val(home["earnings"], "verified_subtotal") == 400
    assert val(home["by_group"][0], "verified_subtotal") == (200 if competition else 400)
    assert home["behavior"]["documented_lots"] == (2 if competition else 4)
    for row in result["detail"]["rows"]:
        assert row["attribution"] == "verified"
        if row["open_event_id"].endswith("-unrelated"):
            assert row["intent"]["attribution"] == "verified"
        elif competition:
            assert row["intent"]["attribution"] == "pending" and "group_strategy" not in row


def _history(writer, *, at=START-1, kind="put", strategy=None, suffix="", assignment=False):
    identity = "old"+suffix
    execution = normalize_execution_input({"schema_version": EXECUTION_INPUT_VERSION,
        "broker_account_ref": {"broker_account_id": "synthetic", "broker_id": "futu", "external_account_id": "1001",
                               "account_label": "lx", "environment": "REAL"},
        "instrument_ref": {"asset_type": "option", "symbol": "NVDA", "option_type": kind, "market": "US",
                           "strike": 100, "expiration_ymd": "2026-08-21", "currency": "USD", "multiplier": 100},
        "external_id_namespace": "futu.deal", "external_execution_id": "private-fill"+suffix,
        "external_order_namespace": "futu.order", "external_order_id": "private-order"+suffix, "side": "sell",
        "quantity": 2, "price": "1.50", "occurred_at_utc": datetime.fromtimestamp(at/1000, timezone.utc).isoformat(),
        "position_effect": "open", "currency": "USD"})
    assert not execution["errors"]
    key = execution_identity_from_input(execution)
    terms = dict(symbol="NVDA", strike="100", option_type=kind, expiration="2026-08-21", contracts=2)
    event = option(identity, "open", 0, price="1.50", strategy=strategy, **terms)
    writer.upsert_trade_event(replace(event, event_time_ms=at, raw_payload={**event.raw_payload,
                                                   "execution_input": execution, "execution_id": key}))
    writer.upsert_trade_event(option("close"+suffix, "assignment" if assignment else "close", 2, target=identity,
                                     price="0" if assignment else "1.20", **terms))
    return {**BOUND, "kind": "user_history", "open_event_id": identity, "execution_key": key, "revision": 1,
            "strategy": "csp" if kind == "put" else "cc", "opened_before_ms": START, "contracts": 2,
            "evidence_refs": ["private-declaration"]}


@pytest.mark.parametrize("kind", ["put", "call"])
def test_declared_history_is_context_only_and_bound_to_the_original_fill(tmp_path, kind):
    writer = SQLiteOptionPositionsRepository(tmp_path / "history.sqlite3")
    link = _history(writer, kind=kind)
    facts = {**V1, "physical_account_bindings": [BOUND]}
    before = report(writer, facts, eval_view="trade")
    facts.update(strategy_attribution_links=[link, link])
    after = report(writer, facts, eval_view="trade")
    row, = after["detail"]["rows"]
    assert row["history_declaration"] == {"source": "user_history", "strategy": link["strategy"]}
    intent = row["intent"]
    assert intent["attribution"] == "pending" and intent["attribution_reasons"] == ["strategy_ownership_unproven"]
    assert intent["strategy"] == "unattributed"
    assert row["attribution"] == "verified" and row["strategy"] == link["strategy"]
    assert before["quality"]["input_digest"] != after["quality"]["input_digest"]
    assert before["homepage"] == after["homepage"]
    assert before["quality"]["strategy_coverage"] == after["quality"]["strategy_coverage"]
    assert "private-" not in json.dumps(row) and BOUND["physical_account_ref"] not in json.dumps(row)


@pytest.mark.parametrize("variant", ["boundary", "new", "assigned", "proven", "other", "conflict", "binding",
    "wrong_binding", "account", "broker", "currency", "physical_account_ref", "environment", "execution_key",
    "contracts", "strategy", "opened_before_ms", "evidence_refs", "revoked", "withdrawn", "revision", "decision"])
def test_history_cannot_override_conflicts_or_revive_an_old_claim(tmp_path, variant):
    writer = SQLiteOptionPositionsRepository(tmp_path / "history.sqlite3")
    link = _history(writer, at={"boundary": START, "new": START+1}.get(variant, START-1),
                    strategy={"proven": "csp", "other": "other"}.get(variant), assignment=variant == "assigned")
    bindings, links = [BOUND], [link]
    if variant == "binding":
        bindings.append({**BOUND, "account": "sy"})
    if variant == "wrong_binding":
        bindings = [{**BOUND, "physical_account_ref": "different"}]
    if variant in ("account", "broker", "currency", "physical_account_ref"):
        links = [{**link, variant: "other"}]
    if variant in ("environment", "execution_key", "strategy", "contracts", "evidence_refs", "opened_before_ms",
                   "withdrawn", "revoked", "revision"):
        changed = {"revision": True, "contracts": 1, "strategy": "cc", "evidence_refs": [],
                   "environment": "SIMULATE", "opened_before_ms": START+1}.get(variant, True)
        links.append({**link, "revision": 2, variant: changed})
    if variant == "conflict":
        links.append({**link, "strategy": "cc"})
    if variant == "decision":
        links.append({**SCOPE, "open_event_id": "old", "action_id": "unknown"})
    result = report(writer, {**V1, "physical_account_bindings": bindings, "strategy_attribution_links": links},
                    accounts=("lx",), eval_view="trade")
    row = next(r for r in result["detail"]["rows"] if r["source_kind"] == "option")
    assert "history_declaration" not in row
    assert "decision_execution_chain_unverified" not in row["intent"]["attribution_reasons"] or variant == "decision"
    assert (row["intent"]["attribution"] == "verified") == (variant == "proven")
    assert (row["attribution"] == "verified") == (variant not in {"binding", "wrong_binding", "other"})


@pytest.mark.parametrize("market", ["hk", "us"])
def test_history_scope_survives_every_page_and_revision_invalidates_cursor(tmp_path, monkeypatch, market):
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.agent_tools import positions
    from src.application.performance import query_http
    from src.interfaces.cli import option_performance as cli
    from src.interfaces.cli.main import parse_args
    from test_evaluation_dispatch import bound, call_bot, YTD
    from test_performance_query_service import TOKEN, _running

    from test_evaluation_attribution import decision_case

    writer, config, evidence = bound(tmp_path, monkeypatch, market=market, mixed=True)
    decided, source = decision_case(tmp_path)
    assert decided.db_path == writer.db_path
    decision, = source["strategy_attribution_links"]
    links = [_history(writer, suffix=f"-{i}", kind="put" if i % 2 else "call") for i in range(8)] + [decision]
    facts = {**V1, "physical_account_bindings": [BOUND], "strategy_attribution_links": links}
    evidence.write_text(json.dumps(facts))
    with writer._connect() as conn:
        before = list(conn.iterdump())
    payload = {**YTD, "as_of_date": "2026-07-30", "eval_view": "trade", "config_key": market,
               "eval_symbol": "NVDA", "account": "lx"}
    cli_args = ["option-performance", "report", "--basis", "evaluation", "--config-key", market, "--account", "lx",
                "--eval-view", "trade", "--eval-symbol", "NVDA", "--as-of-date", payload["as_of_date"]]

    def verify(*extra):
        whole = cli.handle_option_performance_command(parse_args([*cli_args, *extra]))
        full_rows = whole["detail"]["rows"]
        assert len(full_rows) == 9
        current, = [row for row in full_rows if row["intent"]["attribution"] == "verified"]
        assert current["attribution_sources"][0].startswith("decision:ref_")
        assert all(r["intent"]["attribution"] == "pending" and r["attribution"] == "verified" and r["history_declaration"] == {
            "source": "user_history", "strategy": "csp" if r["option_type"] == "put" else "cc"}
            for r in full_rows if r != current)
        expected = [r.get("history_declaration") for r in full_rows]
        page = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
        first = page["next_cursor"]
        assert first and page["quality"]["input_digest"] == whole["quality"]["input_digest"]
        request = payload
        seen = []
        while True:
            tool, model = call_bot(request)
            assert page["rows"] == tool["rows"]
            seen.extend(r.get("history_declaration") for r in model["rows"])
            for field in ("run_id", "action_id"):
                assert decision[field] not in json.dumps([whole, page, tool, model])
            assert len(seen) <= len(expected)
            assert "private-" not in json.dumps([whole, page, tool, model])
            assert BOUND["physical_account_ref"] not in json.dumps([whole, page, tool, model])
            if not page["next_cursor"]:
                break
            request = {**payload, "cursor": page["next_cursor"]}
            page = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        assert expected == seen
        return first

    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    verify("--evidence-file", str(evidence))
    monkeypatch.delenv("OM_PERFORMANCE_EVIDENCE_FILE")
    server = query_http.create_performance_query_server(config_key=market, config_path=config, token=TOKEN,
                                                        port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        cursor = verify()
        withdrawal = {**links[0], "revision": 2, "withdrawn": True}
        withdrawal.pop("account")
        links.append(withdrawal)
        if market == "hk":
            links.reverse()
        evidence.write_text(json.dumps(facts))
        with pytest.raises(AgentToolError, match="cursor_invalidated"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**payload, "cursor": cursor})
        rows = cli.handle_option_performance_command(parse_args(cli_args))["detail"]["rows"]
        assert len(rows) == 9 and sum("history_declaration" in r for r in rows) == 7
    with writer._connect() as conn:
        assert before == list(conn.iterdump())


@pytest.mark.parametrize("amount, continuous, opening, lifetime", [
    (20000, False, "sufficient", "unknown"), (20000, True, "sufficient", "sufficient"),
    (19999, False, "insufficient_observed", "insufficient_observed"),
])
def test_same_obligations_with_or_without_a_statement(tmp_path, amount, continuous, opening, lifetime):
    from test_evaluation_collateral import cash, when

    writer = SQLiteOptionPositionsRepository(tmp_path / "physical.sqlite3")
    claim = _history(writer)
    book = {**cash(0, amount, amount), **BOUND, "observed_at_ms": START-1,
            "continuous_verified": continuous, "valid_until_ms": when(2)}
    facts = {**V1, "physical_account_bindings": [BOUND], "custody_observations": [book]}
    before = report(writer, facts, eval_view="collateral")
    facts["strategy_attribution_links"] = [claim]
    result = report(writer, facts, eval_view="collateral")
    assert result["detail"] == before["detail"]
    row, = result["detail"]["rows"]
    assert row["strategy"] == "csp" and (row["opening"], row["lifetime"]) == (opening, lifetime)
    assert result["homepage"] == before["homepage"]
    assert result["homepage"][0]["behavior"]["documented_lots"] == 0
    assert result["homepage"][0]["trade_quality"]["closed_n"] == 1


@pytest.mark.parametrize("problem", ["clean", "before_pair", "source_key", "index", "hash", "overlap", "void",
                                    "receipt_owner", "receipt_size"])
def test_legacy_assignment_proves_both_members_at_each_delivery(tmp_path, monkeypatch, problem):
    from copy import deepcopy
    from src.application.ledger.read_only_evidence import open_performance_query_repo
    from src.application.performance.service import build_option_period_performance
    from test_evaluation_inventory_proof import settlement
    from test_evaluation_behavior import void

    writer = SQLiteOptionPositionsRepository(tmp_path / "legacy.sqlite3")
    assignment, events, (identity,) = _assignment_pair("csp_lc", long_at=2500 if problem == "before_pair" else 1100)
    fee = {"basis": "actual", "amount": "0", "source": "synthetic"}
    openings = []
    for role, row in zip(("funding_put", "participation_call"), events):
        e = TradeEvent.from_dict(row)
        opening = replace(e, contracts=2, raw_payload={**e.raw_payload, "fee_provenance": fee,
                                                      "futu_account_id": "1001", "trd_env": "REAL"})
        writer.upsert_trade_event(opening)
        openings.append(opening)
        key = dict(row["contract_key"])
        key.pop("asset_type")
        key.update(position_side=e.position_side, position_key=e.position_key, strike=float(key["strike"]))
        identity[role+"_contract_key"] = key
    for n, at in enumerate((2000, 3000)):
        receipt = {**settlement("buy"), "price": "100", "event_time_ms": at, "futu_account_id": "1001"}
        if n and problem == "receipt_owner":
            receipt["futu_account_id"] = "1002"
        if n and problem == "receipt_size":
            receipt["shares"] = 99
        writer.upsert_trade_event(replace(assignment, event_id="settle-"+str(n), event_time_ms=at,
            raw_payload={"side": "buy", "stock_settlement": receipt, "fee_provenance": fee}))
    signed = {**build_combo_identity({**identity, "original_contracts": 2}), "created_at_ms": 2600 if problem == "before_pair" else 1200}
    writer.insert_strategy_group_identity(signed)
    if problem == "overlap":
        writer.upsert_trade_event(replace(openings[1], event_id="other-open", lot_id="other-record",
            event_time_ms=3200, raw_payload={"side": "buy", "fee_provenance": fee}))
        other = build_combo_identity({**signed, "group_id": "second", "participation_call_open_event_id": "other-open",
                                      "participation_call_record_id": "other-record"})
        writer.insert_strategy_group_identity({**other, "created_at_ms": 3200})

    if problem == "void":
        writer.upsert_trade_event(replace(void(openings[1]), lot_id=None, event_time_ms=5200))
    with writer._connect() as conn:
        before = list(conn.iterdump())
    # Only the synthetic read snapshot has the old stored key. The real writer
    # deliberately emits canonical keys and never revises an existing event.
    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs()
    index = next(r for r in frozen["strategy_group_identities"] if r["group_id"] == signed["group_id"])
    if problem == "index":
        index["funding_put_record_id"] = "other-record"
    if problem == "hash":
        index["identity_hash"] = "wrong-hash"
    for role in ("funding_put", "participation_call"):
        source = next(r for r in frozen["trade_events"] if r["event_id"] == signed[role+"_open_event_id"])
        source["contract_key"] = dict(signed[role+"_contract_key"])
        if problem == "source_key" and role == "participation_call":
            source["contract_key"]["position_key"] = "invalid"
    monkeypatch.setattr(repo, "read_evaluation_inputs", lambda **kw: deepcopy(frozen))

    def query(period):
        return build_option_period_performance(repo, basis="evaluation", configured_accounts=("lx",), config_key="us",
                                               period=period, eval_view="trade")

    if problem == "overlap":
        assert query(EvaluationWindow("statement", 500, 3199))["homepage"][0]["behavior"]["verified_strategy_lots"] == 2
    result = query(PAIR_WINDOW)
    selected = result["accounting"]["contributions"]
    stocks = selected["assigned_stock"]["lots"]
    expected_batches = 1 if problem.startswith("receipt_") else 2
    assert len(stocks) == expected_batches and sum(r["shares_remaining"] for r in stocks) == 100 * expected_batches
    if expected_batches == 1:
        gap, = [r for r in result["detail"]["rows"] if r["source_kind"] == "delivery"]
        assert gap["intent"]["attribution"] == "pending" and gap["value"]["value"] is None
        assert val(result["homepage"][0]["earnings"], "verified_subtotal") == 400
    assert {r["attribution"] for r in [*selected["option_lots"], *stocks]} == {"verified"}
    assert {r["intent"]["attribution"] for r in [*selected["option_lots"], *stocks]} == {
        "verified" if problem == "clean" else "pending"}
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == 400
    with writer._connect() as conn:
        assert before == list(conn.iterdump())


@pytest.mark.parametrize("field", ["position_side", "position_key"])
def test_an_opening_cannot_disagree_with_the_signed_legacy_key(tmp_path, monkeypatch, field):
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    writer = SQLiteOptionPositionsRepository(tmp_path / "source.sqlite3")
    identity = _pair(writer, "legacy")
    repo = open_performance_query_repo(writer.db_path)
    snapshot = repo.read_evaluation_inputs()
    call = next(row for row in snapshot["trade_events"] if row["event_id"] == "call-open")
    call["contract_key"] = {**identity["participation_call_contract_key"], field: "invalid"}
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: snapshot)
    home, = report(writer, {**V1, "physical_account_bindings": [BOUND]}, period=PAIR_WINDOW)["homepage"]
    assert val(home["behavior"], "known_subtotal") == 200
    assert home["behavior"]["documented_lots"] == 0 and not home["by_group"]
    assert val(home["earnings"], "verified_subtotal") == 200


@pytest.mark.parametrize(("openings", "mode", "bound", "verified"), [
    ({"put-open"}, "", False, False), ({"call-open"}, "", False, False),
    ({"put-open", "call-open"}, "", False, False), ({"put-open"}, "", True, True),
    ({"call-open"}, "matching", False, True),
])
def test_stored_legacy_pair_needs_physical_proof_even_when_signature_is_current(
        tmp_path, monkeypatch, openings, mode, bound, verified):
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    writer = SQLiteOptionPositionsRepository(tmp_path / "pair.sqlite3")
    identity = _pair(writer, mode)
    assert all("position_key" not in identity[role+"_contract_key"] for role in ("funding_put", "participation_call"))
    repo = open_performance_query_repo(writer.db_path)
    snapshot = repo.read_evaluation_inputs()
    for row in snapshot["trade_events"]:
        if row["event_id"] in openings:
            leg = TradeEvent.from_dict(row)
            row["contract_key"].update(position_key=leg.position_key, position_side=leg.position_side)
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: snapshot)
    data = {**V1, "physical_account_bindings": [BOUND] if bound else []}
    home, = report(writer, data, period=PAIR_WINDOW)["homepage"]
    assert val(home["behavior"], "known_subtotal") == 200
    assert val(home["earnings"], "verified_subtotal") == 200
    assert bool(home["by_group"]) == verified and home["behavior"]["documented_lots"] == (2 if verified else 0)
    assert writer.get_strategy_group_identity(identity["group_id"]) == identity


@pytest.mark.parametrize(("put_at", "receipt_account", "execution_env", "verified"), [
    (1000, "1001", None, True), (2000, "1001", None, False), (2500, "1001", None, False),
    (1000, "1002", None, False), (1000, "1001", "REAL", True), (1000, "1002", "REAL", False),
    (1000, "1001", "SIMULATE", False),
])
def test_exercise_requires_the_pair_before_delivery_and_the_bound_owner(
        tmp_path, put_at, receipt_account, execution_env, verified):
    from domain.domain.performance.models import StockInstrumentKey
    from test_evaluation_inventory_proof import settlement

    writer = SQLiteOptionPositionsRepository(tmp_path / "exercise.sqlite3")
    _, events, (identity,) = _assignment_pair("csp_lc")
    fee = {"basis": "actual", "amount": "0", "source": "synthetic"}
    put, call = (TradeEvent.from_dict(row) for row in events)
    put = replace(put, event_time_ms=put_at)
    for event in (put, call):
        writer.upsert_trade_event(replace(event, raw_payload={**event.raw_payload, "fee_provenance": fee}))
    writer.insert_strategy_group_identity({**identity, "created_at_ms": max(put_at, call.event_time_ms) + 100})
    receipt = {**settlement("buy"), "price": "110", "event_time_ms": 2000}
    if execution_env:
        execution = normalize_execution_input({
            "schema_version": EXECUTION_INPUT_VERSION, "broker_account_ref": {"broker_account_id": "synthetic",
                "broker_id": "futu", "external_account_id": receipt_account, "account_label": "lx",
                "environment": execution_env},
            "instrument_ref": {"asset_type": "stock", "market": "US", "currency": "USD", "symbol": "NVDA",
                               "multiplier": 1},
            "external_id_namespace": "futu.deal", "external_execution_id": "exercise-share",
            "external_order_namespace": "futu.order", "external_order_id": "exercise-order",
            "side": "buy", "price": "110", "quantity": 100, "position_effect": "open",
            "occurred_at_utc": "1970-01-01T00:00:02+00:00", "currency": "USD"})
        assert not execution["errors"]
        receipt.update(execution_input=execution, execution_id=execution_identity_from_input(execution))
    else:
        receipt["futu_account_id"] = receipt_account
    writer.upsert_trade_event(replace(call, event_id="use", event_type="exercise", event_time_ms=2000,
        lot_id=None, target_lot_id=call.lot_id, price=0,
        raw_payload={"side": "sell", "stock_settlement": receipt, "fee_provenance": fee}))
    writer.upsert_trade_event(replace(put, event_id="exit", event_type="close", event_time_ms=3600,
        lot_id=None, target_lot_id=put.lot_id, price=1, raw_payload={"side": "buy", "fee_provenance": fee}))
    facts = {**V1, "physical_account_bindings": [BOUND], "supplemental_valuation_marks": [{
        **SCOPE, "fact_id": "stock", "effective_at_ms": 5000, "price_basis": "broker_book", "price": "115",
        "instrument_key": StockInstrumentKey("NVDA", "USD").instrument_key}]}
    result = report(writer, facts, period=PAIR_WINDOW, accounts=("lx",))
    home, = result["homepage"]
    receipt_valid = receipt_account == "1001" and execution_env in (None, "REAL")
    expected_subtotal = 400 if receipt_valid else -100
    assert val(home["behavior"], "known_subtotal") == expected_subtotal
    assert val(home["earnings"], "verified_subtotal") == expected_subtotal and bool(home["by_group"]) == verified
    rows = result["accounting"]["contributions"]
    assert bool(rows["assigned_stock"]["lots"]) == receipt_valid
    assert {r["intent"]["attribution"] for r in [*rows["option_lots"], *rows["assigned_stock"]["lots"]]} == {
        "verified" if verified else "pending"}
