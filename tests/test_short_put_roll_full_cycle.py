"""Isolated ledger evidence and full-cycle acceptance, with no broker transport."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.short_put_roll_full_cycle import calculate_full_cycle
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.short_put_roll_history import build_roll_histories as scoped_roll_histories
from tests.test_order_fee_allocation_qa import _fixture, _apply


def build_roll_histories(snapshot, *, account="qa", broker="富途", **kwargs):
    from src.application.ledger.publisher import project_stored_trade_events_to_position_lots

    projection = project_stored_trade_events_to_position_lots(snapshot["trade_events"])
    snapshot = {
        **snapshot,
        "normalized_account": account,
        "account_position_lots": [
            lot.to_dict() for lot in projection.lots if lot.fields["contract_key"]["account"] == account
        ],
    }
    return scoped_roll_histories(snapshot, account=account, broker=broker, **kwargs)


def event(*, quantity=1, fee=19, symbol="0883.HK", multiplier=1000, opened="2026-11-17T03:30:21+00:00"):
    return TradeEvent(
        event_id="open",
        lot_id="lot-open",
        event_type="open",
        event_time_ms=int(datetime.fromisoformat(opened).timestamp() * 1000),
        contract_key=ContractKey.from_values(
            broker="富途",
            account="fixture",
            underlying_symbol=symbol,
            option_type="put",
            strike=21,
            expiration_ymd="2026-12-30",
        ),
        contracts=quantity,
        price=Decimal("0.28"),
        multiplier=multiplier,
        currency="HKD" if symbol.endswith("HK") else "USD",
        fees=fee,
        source="fixture",
        raw_payload={"side": "sell"},
    )


def history(tmp_path, events):
    repo = SQLiteOptionPositionsRepository(tmp_path / "fixture.sqlite3")
    for item in events:
        repo.upsert_trade_event(item)
    return build_roll_histories(
        {"snapshot_status": "trusted", "trade_events": repo.list_trade_events()}, account="fixture"
    )


def calc(h, quantity=1, multiplier=1000, credit=8, today=date(2026, 12, 7), expiry=date(2027, 2, 25), currency=None):
    return calculate_full_cycle(
        history=h,
        evaluation_date=today,
        expiration=expiry,
        strike=20,
        contracts=quantity,
        multiplier=multiplier,
        currency=currency or h.get("currency", "HKD"),
        net_credit=credit,
    )


def test_0883_recorded_open_and_nominal_capital_days(tmp_path):
    h = history(tmp_path, [event()])["lot-open"]
    assert h["status"] == "available", h
    assert Decimal(h["net_cash"]) == 261
    full = calc(h)
    assert full["net_cash_per_contract"] == 269
    assert full["capital_days"] == 21000 * 20 + 20000 * 80
    assert full["annualized_return"] == pytest.approx(269 * 365 / 2020000)
    assert full["opened_market_date"] == "2026-11-17"


@pytest.mark.parametrize(
    "today,expiry",
    [
        (date(2026, 11, 16), date(2027, 2, 25)),
        (date(2026, 12, 7), date(2026, 12, 7)),
        (date(2026, 12, 7), date(2026, 12, 6)),
    ],
)
def test_invalid_dates_fail_closed(tmp_path, today, expiry):
    h = history(tmp_path, [event()])["lot-open"]
    assert calc(h, today=today, expiry=expiry)["status"] == "unavailable"


@pytest.mark.parametrize("fee,available", [(0, False), (19, True)])
def test_legacy_fees_need_actual_evidence(tmp_path, fee, available):
    h = history(tmp_path, [event(fee=fee)])["lot-open"]
    assert (h["status"] == "available") == available


def test_partial_exit_only_counts_survivor_and_fee_remainder(tmp_path):
    opening = event(quantity=3, fee=19)
    close = replace(
        opening,
        event_id="close",
        lot_id=None,
        event_type="close",
        target_lot_id="lot-open",
        contracts=1,
        price=Decimal("0.4"),
        fees=21,
        event_time_ms=opening.event_time_ms + 86400000,
        raw_payload={"side": "buy"},
    )
    h = history(tmp_path, [opening, close])["lot-open"]
    assert h["status"] == "available", h
    # Closed cohort consumes 6.33 of opening fee; surviving two consume 12.67.
    assert Decimal(h["net_cash"]) == Decimal("547.333333")
    full = calc(h, quantity=2, credit=58)
    assert full["net_cash_per_contract"] == pytest.approx(605.333333 / 2)
    assert full["capital_days"] == 2 * (21000 * 20 + 20000 * 80)


def test_us_market_date_and_actual_multiplier(tmp_path):
    h = history(tmp_path, [event(symbol="NVDA", multiplier=100, opened="2026-11-18T01:30:00+00:00")])["lot-open"]
    assert h["current_opened_market_date"] == "2026-11-17"
    full = calc(h, multiplier=100)
    assert full["net_cash_per_contract"] == 17
    assert full["capital_days"] == 2100 * 20 + 2000 * 80


def test_formal_audited_two_leg_sqlite_chain(tmp_path):
    repo, request = _fixture(tmp_path)
    from src.application.ledger.position_projection_runtime import run_position_projection_forced_full

    run_position_projection_forced_full(repo)
    second_root = tmp_path / "second-allocation"
    second_root.mkdir()
    _apply(repo, request, second_root)
    h = build_roll_histories({"snapshot_status": "trusted", "trade_events": repo.list_trade_events()})[
        "lot-qa-roll-open"
    ]
    assert h["status"] == "available", h
    assert h["segment_count"] == 2
    assert h["chain_provenance"] == "confirmed_two_leg_roll_chain"
    assert Decimal(h["net_cash"]) == Decimal("350.4")
    assert Decimal(h["closed_capital_days"]) == 8000 * 7


def test_bare_same_order_is_not_a_roll_chain(tmp_path):
    repo, _ = _fixture(tmp_path)
    h = build_roll_histories({"snapshot_status": "trusted", "trade_events": repo.list_trade_events()})[
        "lot-qa-roll-open"
    ]
    assert h["status"] == "unavailable"


from test_short_put_roll_service import frozen_roll_ranges, quote  # noqa: F401,E402


@pytest.mark.parametrize("quantity", [1, 2])
def test_0883_normal_frozen_entry_csv_brief_and_both_outputs(tmp_path, monkeypatch, frozen_roll_ranges, quantity):
    """Verified economic excerpt + reconstructed sealed input envelope, never a production receipt."""
    import json
    import pandas as pd
    from datetime import timedelta
    from src.application import short_put_roll as service
    from src.application.daily_decision_brief_service import _load_close_advice, _position_view
    from src.application.daily_decision_brief_renderer import (
        render_fixed_report_text,
        render_fixed_report_card_markdown,
        select_rendered_position_roll_identities,
    )
    from domain.domain.daily_decision_brief import daily_brief_roll_notification_identities

    args, _ = frozen_roll_ranges
    from domain.domain import position_advice as real_policy

    monkeypatch.setattr(service, "require_position_advice_plugin", lambda: real_policy)
    now = datetime(2026, 12, 7, 2, 2, 59, tzinfo=timezone.utc)
    old, new = "2026-12-30", "2027-02-25"
    position = {
        **args["position"],
        "account": "fixture",
        "lot_id": "lot-open",
        "symbol": "0883.HK",
        "currency": "HKD",
        "expiration": old,
        "strike": 21,
        "multiplier": 1000,
        "contracts_open": quantity,
    }
    args.update(position=position, now=now)
    from src.application.ledger.publisher import project_stored_trade_events_to_position_lots
    from src.application.ledger.position_context import build_position_risk_context

    repo = SQLiteOptionPositionsRepository(tmp_path / "acceptance.sqlite3")
    repo.upsert_trade_event(event(quantity=quantity))
    events = repo.list_trade_events()
    projected = project_stored_trade_events_to_position_lots(events)
    snapshot = {
        "snapshot_status": "trusted",
        "normalized_account": "fixture",
        "trade_events": events,
        "account_position_lots": [lot.to_dict() for lot in projected.lots],
    }
    args["positions_context"] = build_position_risk_context(
        [],
        broker="富途",
        account="fixture",
        decision_snapshot=snapshot,
        observed_at=now,
        lifecycle_now_ms=int(now.timestamp() * 1000),
    )
    req = args["requirement"]
    req.update(
        quote_rights_market="HK",
        quote_rights_received_at_utc=now.isoformat(),
        market_state_received_at_utc=now.isoformat(),
        roll_scope={"max_new_expiration": new, "old_strike": 21, "directional_bound": 20},
    )
    plan = args["provenance"]["expected_fetch_contract"]["fetch_plan"]
    plan.update(
        spot_reference=20.8,
        expiration_discovery_complete=True,
        expiration_discovery={"outcome": "success_rows", "expirations": [old, new]},
        side_plans=[
            {
                "option_type": "put",
                "explicit_expirations": [old, new],
                "source_fields": ["position_advice.roll_scope"],
                "strike_window": {"min_strike": None, "max_strike": 21},
            }
        ],
    )
    args["provenance"].pop("required_data_coverage")
    args["provenance"]["expires_at"] = (now + timedelta(minutes=5)).isoformat()
    args["quotes"] = [
        quote(
            strike,
            expiry,
            bid=bid,
            ask=ask,
            symbol="0883.HK",
            market="HK",
            currency="HKD",
            multiplier=1000,
            chain_multiplier=1000,
            snapshot_multiplier=1000,
            spot=20.8,
            stock_owner="HK.00883",
            contract_symbol=f"HK.CNC{expiry[2:].replace('-', '')}P{strike * 1000}",
            dte=(date.fromisoformat(expiry) - now.date()).days,
            spot_observed_at_utc=now.isoformat(),
            snapshot_requested_at_utc=now.isoformat(),
            snapshot_received_at_utc=now.isoformat(),
        )
        for strike, expiry, bid, ask in [(21, old, 0.36, 0.37), (20, new, 0.42, 0.43)]
    ]
    result = service.evaluate_frozen_position_roll(**args)
    assert result["outcome"] == "found", result
    target = result["candidates"][0]
    assert target["per_contract"]["net_credit"] == 8
    assert target["full_cycle"]["net_cash_per_contract"] == (269 if quantity == 1 else 296.5)
    path = tmp_path / "close_advice.csv"
    pd.DataFrame(
        [
            {
                "account": "fixture",
                "quote_mode": "frozen_snapshot",
                "required_data_snapshot_manifest_sha256": "a" * 64,
                "close_advice_required_data_plan_sha256": "b" * 64,
                "symbol": "0883.HK",
                "option_type": "put",
                "expiration": old,
                "strike": 21,
                "position_lot_id": "lot-open",
                "position_side": "short",
                "strategy_family": "sell_put",
                "roll_advice": json.dumps(result),
            }
        ]
    ).to_csv(path, index=False)
    from src.application.close_advice_report_manifest import publish_close_advice_report_manifest

    text_path = tmp_path / "close_advice.txt"
    text_path.write_text("Offline reconstructed report envelope")
    publish_close_advice_report_manifest(
        csv_path=path,
        text_path=text_path,
        context_path=tmp_path / "context.json",
        context={"filters": {"account": "fixture"}},
        rows=pd.read_csv(path).to_dict("records"),
        markets_to_run=["HK"],
        run_id="fixture",
        quote_mode="frozen_snapshot",
        required_data_snapshot_manifest_sha256="a" * 64,
        close_advice_required_data_plan_sha256="b" * 64,
    )
    rows, loaded = _load_close_advice(
        path=path,
        run_account_dir=tmp_path,
        market="HK",
        account="fixture",
        run_id="fixture",
        source_artifacts=[],
        data_gaps=[],
    )
    assert loaded
    row = rows[0]
    view = _position_view(row, notification_eligible=False, close_actionable=False)
    brief = {
        "account": "fixture",
        "market": "HK",
        "generated_at_utc": now.isoformat(),
        "actionability": "live_actionable",
        "positions": [view],
    }
    expected = [
        "0883.HK｜向下移仓",
        "买回 12-30 HK$21 Put｜ask 0.37",
        "卖出 02-25 HK$20 Put｜bid 0.42",
        "1张 · 本次净收 HK$8/张 · 增量年化 0.2%",
        "全程预计净收 HK$269/张 · 年化 4.86%",
    ]
    for render in (render_fixed_report_text, render_fixed_report_card_markdown):
        message = render(brief, context={"query_time_utc": now.isoformat()})
        if quantity == 1:
            normalized = message.replace("**", "")
            assert "\n".join(expected) in normalized, message
        else:
            assert "2张 · 单张试算 · 本次净收 HK$8/张" in message
            assert "HK$296.50/张（整单均摊）" in message
        identities = daily_brief_roll_notification_identities(brief)
        assert identities
        assert (
            select_rendered_position_roll_identities(
                brief, delivery_kind="fixed_report", rendered_message=message, now_utc=now
            )
            == identities
        )
        assert not select_rendered_position_roll_identities(
            brief,
            delivery_kind="fixed_report",
            rendered_message=message.replace("0883.HK｜向下移仓", "0999.HK｜向下移仓"),
            now_utc=now,
        )


def test_three_segment_chain_uses_closed_middle_lot_and_formal_audit(tmp_path):
    from copy import deepcopy
    import hashlib
    from tests.test_order_fee_allocation_qa import _events, AT
    from src.application.ledger.event_codec import stored_trade_event_to_ledger_event

    repo, first_request = _fixture(tmp_path)
    raw = _events(repo.db_path)
    close = stored_trade_event_to_ledger_event(__import__("json").loads(raw["qa-roll-close"]))[0]
    opening = stored_trade_event_to_ledger_event(__import__("json").loads(raw["qa-roll-open"]))[0]
    _apply(repo, first_request, tmp_path)
    second_events = []
    for original, eid, expiry in [(close, "second-close", "2025-10-30"), (opening, "second-open", "2025-11-27")]:
        payload = {
            **original.raw_payload,
            "order_id": "qa-order-22",
            "source_deal_id": eid,
            "code": f"HK.QAT{expiry[2:].replace('-', '')}P80000",
        }
        updated = replace(
            original,
            event_id=eid,
            event_time_ms=AT + 7 * 86400000,
            contract_key=replace(original.contract_key, expiration_ymd=expiry),
            raw_payload=payload,
            lot_id="lot-second-open" if original.is_open else None,
            target_lot_id="lot-qa-roll-open" if original.is_close else None,
        )
        repo.upsert_trade_event(updated)
        second_events.append(updated)
    request = deepcopy(first_request)
    request.update(request_id="second-request", order_id="qa-order-22")
    raw = _events(repo.db_path)
    request["targets"] = [
        {"event_id": e.event_id, "before_sha256": hashlib.sha256(raw[e.event_id].encode()).hexdigest()}
        for e in second_events
    ]
    evidence = request["evidence"]
    evidence.update(day="2025-09-15", observed_at_ms=AT + 7 * 86400000 + 2000)
    evidence["order"].update(
        order_id="qa-order-22",
        combo_legs=[
            {"code": e.raw_payload["code"], "trd_side": e.raw_payload["trd_side"], "qty_ratio": "1"}
            for e in second_events
        ],
    )
    evidence["deals"] = [
        {
            "deal_id": e.event_id,
            "order_id": "qa-order-22",
            "code": e.raw_payload["code"],
            "trd_side": e.raw_payload["trd_side"],
            "qty": "1",
            "price": str(e.price),
            "create_time": "2025-09-15 11:07:09.123",
        }
        for e in second_events
    ]
    evidence["fee"]["order_id"] = "qa-order-22"
    from src.application.ledger.position_projection_runtime import run_position_projection_forced_full

    run_position_projection_forced_full(repo)
    second_root = tmp_path / "second-allocation"
    second_root.mkdir()
    _apply(repo, request, second_root)
    h = build_roll_histories({"snapshot_status": "trusted", "trade_events": repo.list_trade_events()})[
        "lot-second-open"
    ]
    assert h["status"] == "available", h
    assert h["segment_count"] == 3
    assert Decimal(h["net_cash"]) == Decimal("484.0")
    assert Decimal(h["closed_capital_days"]) == 8000 * 14


@pytest.mark.parametrize("state", ["partial", "missing", "wheel", "multi_lot"])
def test_card_evidence_boundaries_and_partial_metrics(state):
    from copy import deepcopy
    from test_daily_brief_roll_grouping import _roll_row, _brief
    from src.application.daily_decision_brief_renderer import (
        render_fixed_report_text,
        render_fixed_report_card_markdown,
        select_rendered_position_roll_identities,
    )

    row = _roll_row("fixture", contracts=2)
    target = row["roll_advice"]["candidates"][0]
    target["per_contract"]["incremental_annualized_return"] = 0.002
    target["full_cycle"] = {"status": "available", "net_cash_per_contract": 269, "annualized_return": 0.0486}
    rows = [row]
    if state == "partial":
        row["roll_advice"]["status"] = "partial"
    elif state == "missing":
        target["full_cycle"] = {"status": "unavailable"}
    elif state == "wheel":
        row.update(strategy="wheel", leg_role="wheel_put", source_wheel_branch_id="fixture-branch")
    else:
        other = deepcopy(row)
        other["position_lot_id"] = "another"
        other["roll_advice"]["position"]["lot_id"] = "another"
        rows.append(other)
    brief = _brief(rows)
    for render in (render_fixed_report_text, render_fixed_report_card_markdown):
        message = render(brief)
        if state == "wheel":
            assert "全程预计" not in message
        elif state in {"missing", "multi_lot"}:
            assert "全程预计净收（整单均摊） 暂不可用" in message
            assert "269" not in message
        else:
            assert "单张试算" in message and "增量年化 0.2%" in message
            assert "全程预计净收 $269/张（整单均摊） · 年化 4.86%" in message
            warning = "搜索覆盖不完整，展示当前已评估目标首选"
            assert warning in message
            assert not select_rendered_position_roll_identities(
                brief, delivery_kind="fixed_report", rendered_message=message.replace(warning, "")
            )
        assert select_rendered_position_roll_identities(brief, delivery_kind="fixed_report", rendered_message=message)


@pytest.mark.parametrize(
    "quantity,multiplier,credit", [(0, 1000, 8), (True, 1000, 8), (1, 0, 8), (1, 1000, float("nan"))]
)
def test_invalid_quantity_capital_and_cash_are_unavailable(tmp_path, quantity, multiplier, credit):
    h = history(tmp_path, [event()])["lot-open"]
    assert calc(h, quantity=quantity, multiplier=multiplier, credit=credit)["status"] == "unavailable"


def test_same_contract_different_strategy_never_borrows_first_full_cycle():
    from copy import deepcopy
    from test_daily_brief_roll_grouping import _roll_row, _brief
    from src.application.daily_decision_brief_renderer import build_daily_brief_user_view

    plain = _roll_row("plain")
    plain["roll_advice"]["candidates"][0]["full_cycle"] = {
        "status": "available",
        "net_cash_per_contract": 269,
        "annualized_return": 0.0486,
    }
    wheel = deepcopy(plain)
    wheel.update(position_lot_id="wheel", strategy="wheel", leg_role="wheel_put", source_wheel_branch_id="branch")
    wheel["roll_advice"]["position"]["lot_id"] = "wheel"
    cards = build_daily_brief_user_view(_brief([plain, wheel]))["positions"]
    assert len(cards) == 2
    assert sum("全程预计净收 $269/张" in "\n".join(c["details"]) for c in cards) == 1


def test_audited_deal_conflicting_with_effective_open_is_unavailable(tmp_path):
    import json
    from tests.test_order_fee_allocation_qa import _events
    from src.application.ledger.event_codec import stored_trade_event_to_ledger_event

    repo, request = _fixture(tmp_path)
    _apply(repo, request, tmp_path)
    original = stored_trade_event_to_ledger_event(json.loads(_events(repo.db_path)["qa-roll-open"]))[0]
    events = repo.list_trade_events()
    # Simulate contradictory frozen evidence without defeating immutable ledger writes.
    events = [
        replace(original, price=Decimal("1.9")).to_dict() if e.get("event_id") == original.event_id else e
        for e in events
    ]
    result = build_roll_histories({"snapshot_status": "trusted", "trade_events": events})
    assert result["lot-qa-roll-open"]["status"] == "unavailable"


def test_review_f1_scope_and_target_isolation(tmp_path):
    from src.application.ledger.publisher import project_stored_trade_events_to_position_lots

    own = event()
    foreign = replace(
        own, event_id="foreign", lot_id="lot-foreign", contract_key=replace(own.contract_key, account="other")
    )
    other_broker = replace(
        own, event_id="broker", lot_id="lot-broker", contract_key=replace(own.contract_key, broker="长桥")
    )
    repo = SQLiteOptionPositionsRepository(tmp_path / "scope.sqlite3")
    for e in (own, foreign, other_broker):
        repo.upsert_trade_event(e)
    events = repo.list_trade_events()
    projected = project_stored_trade_events_to_position_lots(events)
    snapshot = {
        "snapshot_status": "trusted",
        "normalized_account": "fixture",
        "trade_events": events,
        "account_position_lots": [r.to_dict() for r in projected.lots],
    }
    assert set(scoped_roll_histories(snapshot, account=" FIXTURE ", broker="futu")) == {"lot-open"}
    assert scoped_roll_histories(snapshot, account="other", broker="futu") == {}
    assert scoped_roll_histories(snapshot, account="", broker="futu") == {}
    assert scoped_roll_histories(snapshot, account="fixture", broker="futu", target_lot_ids={"absent"}) == {}
    assert set(scoped_roll_histories(snapshot, account="fixture", broker="长桥")) == {"lot-broker"}


def test_review_f1_shared_snapshot_reuses_projection_and_index(tmp_path, monkeypatch):
    import json
    from test_decision_snapshot_reuse import _rows, _many
    from src.application.ledger.position_context import build_shared_position_risk_context
    from src.application.ledger import short_put_roll_history as history_owner

    snapshots = _many(_rows(tmp_path))
    calls = []
    original = history_owner.RollHistoryIndex

    def index(*args):
        calls.append(1)
        return original(*args)

    def forbidden(*args, **kwargs):
        raise AssertionError("history repeated the frozen canonical projection")

    monkeypatch.setattr(history_owner, "RollHistoryIndex", index)
    monkeypatch.setattr(history_owner, "project_trade_event_log", forbidden)
    shared = build_shared_position_risk_context([], broker="futu", decision_snapshots_by_account=snapshots)
    assert calls == [1]
    assert shared["all_accounts"].get("roll_full_cycle_history_by_lot", {}) == {}
    for account, context in shared["by_account"].items():
        own = {r["lot_id"] for r in snapshots[account]["account_position_lots"]}
        foreign = {
            r["lot_id"] for other, snap in snapshots.items() if other != account for r in snap["account_position_lots"]
        }
        assert set(context["roll_full_cycle_history_by_lot"]) == own
        assert all(lot not in json.dumps(context["roll_full_cycle_history_by_lot"]) for lot in foreign)
    # A request restricts even the already indexed observation to its selected lot.
    own = next(iter(shared["by_account"]["lx"]["roll_full_cycle_history_by_lot"]))
    assert set(scoped_roll_histories(snapshots["lx"], account="lx", broker="futu", target_lot_ids={own})) == {own}
    assert calls == [1]


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"strategy": "wheel", "leg_role": "wheel_put", "source_wheel_branch_id": "branch"}, "not_applicable"),
        (
            {"strategy": "combo_yield", "leg_role": "funding_put", "strategy_group_id": "combo_yield:fixture"},
            "not_applicable",
        ),
        ({"strategy": "sell_put", "strategy_snapshot": {"strategy": "wheel"}}, "unavailable"),
        ({"strategy": "unassigned"}, "available"),
    ],
)
def test_review_f3_canonical_legacy_strategy_and_conflict(tmp_path, metadata, expected):
    from src.application.ledger.publisher import project_stored_trade_events_to_position_lots

    opening = replace(event(), raw_payload={"side": "sell", "fields": metadata})
    repo = SQLiteOptionPositionsRepository(tmp_path / "strategy.sqlite3")
    repo.upsert_trade_event(opening)
    events = repo.list_trade_events()
    projection = project_stored_trade_events_to_position_lots(events)
    snapshot = {
        "snapshot_status": "trusted",
        "normalized_account": "fixture",
        "trade_events": events,
        "account_position_lots": [r.to_dict() for r in projection.lots],
        "account_combo_group_memberships": [{"group_id": "combo_yield:fixture", "status": "exact"}],
    }
    full = scoped_roll_histories(snapshot, account="fixture", broker="futu")["lot-open"]
    assert full["status"] == expected, full
    if expected == "unavailable":
        assert full["reason_code"] == "strategy_attribution_conflict"


@pytest.mark.parametrize("render_kind", ["text", "markdown"])
@pytest.mark.parametrize("longer", ["csp", "partial"])
def test_review_f4_complete_blocks_do_not_sign_shorter_prefix(render_kind, longer):
    from copy import deepcopy
    from test_daily_brief_roll_grouping import _roll_row, _brief
    from src.application.daily_decision_brief_renderer import (
        render_fixed_report_text,
        render_fixed_report_card_markdown,
        select_rendered_position_roll_identities,
    )
    from domain.domain.daily_decision_brief import daily_brief_roll_notification_identities

    long = _roll_row("long")
    short = deepcopy(long)
    short["position_lot_id"] = "short"
    short["roll_advice"]["position"]["lot_id"] = "short"
    if longer == "csp":
        short.update(strategy="wheel", leg_role="wheel_put", source_wheel_branch_id="branch")
    else:
        long["roll_advice"]["status"] = "partial"
        short["roll_advice"]["candidates"][0]["contract"] = "another-visible-equivalent-target"
    render = render_fixed_report_text if render_kind == "text" else render_fixed_report_card_markdown
    message = render(_brief([long]))
    actual = select_rendered_position_roll_identities(
        _brief([long, short]), delivery_kind="fixed_report", rendered_message=message
    )
    assert actual == daily_brief_roll_notification_identities(_brief([long]))
    assert len(actual) == 1


@pytest.mark.parametrize("change", [{"contracts": 5}, {"multiplier": 100}, {"currency": "USD"}, {"net_cash": "1e400"}])
def test_review_f5_history_units_and_finite_output(tmp_path, change):
    h = history(tmp_path, [event()])["lot-open"]
    h.update(change)
    assert calc(h, currency="HKD")["status"] == "unavailable"


def test_review_f6_financial_formatting_at_zero_and_fraction():
    from test_daily_brief_roll_grouping import _roll_row
    from src.application.daily_decision_brief_renderer import _position_roll_details

    row = _roll_row("format")
    row["roll_advice"]["position"]["currency"] = "USD"
    target = row["roll_advice"]["candidates"][0]
    target.update(
        per_contract={"net_credit": -0.001, "incremental_annualized_return": -0.00001},
        full_cycle={"status": "available", "net_cash_per_contract": -0.001, "annualized_return": -0.00001},
    )
    target["evidence"]["old_ask"] = 0.00005
    lines = _position_roll_details(row, market="US", selected=("roll_down", target))
    assert lines[0].endswith("｜ask 0.00005")
    assert lines[2] == "1张 · 本次净收 $0/张 · 增量年化 0.0%"
    assert lines[3] == "全程预计净收 $0/张 · 年化 0.00%"
    target["per_contract"]["net_credit"] = 1.5
    target["full_cycle"]["net_cash_per_contract"] = -2.5
    lines = _position_roll_details(row, market="US", selected=("roll_down", target))
    assert "本次净收 $1.50/张" in lines[2]
    assert "全程预计净支 $2.50/张" in lines[3]


@pytest.mark.parametrize("conflicting", [False, True])
def test_review_f7_formal_audit_optional_raw_side(tmp_path, conflicting):
    import json
    import hashlib
    from tests.test_order_fee_allocation_qa import _events, TARGETS
    from tests.ledger_sqlite_test_support import connect_ledger_fixture
    from src.application.ledger.position_projection_runtime import run_position_projection_forced_full

    repo, request = _fixture(tmp_path)
    # Historical source rows may omit the optional field; keep the producer's
    # authoritative broker deals and trade-side fields for formal confirmation.
    with connect_ledger_fixture(repo.db_path) as conn:
        for eid, raw in _events(repo.db_path).items():
            if eid not in TARGETS:
                continue
            payload = json.loads(raw)
            payload["raw_payload"].pop("trd_side")
            conn.execute("UPDATE trade_events SET event_json=? WHERE event_id=?", (json.dumps(payload), eid))
    run_position_projection_forced_full(repo)
    current = _events(repo.db_path)
    request["targets"] = [
        {"event_id": eid, "before_sha256": hashlib.sha256(current[eid].encode()).hexdigest()} for eid in TARGETS
    ]
    _apply(repo, request, tmp_path)
    events = repo.list_trade_events()
    if conflicting:
        from copy import deepcopy
        events = deepcopy(events)
        next(e for e in events if e["event_id"] == "qa-roll-open")["raw_payload"]["trd_side"] = "BUY_BACK"
    h = build_roll_histories({"snapshot_status": "trusted", "trade_events": events})["lot-qa-roll-open"]
    if conflicting:
        assert h["status"] == "unavailable"
    else:
        assert h["status"] == "available", h
        assert h["segment_count"] == 2
        assert Decimal(h["net_cash"]) == Decimal("350.4")


@pytest.mark.parametrize('strategy,reason',[('unassigned',None),('wheel','strategy_attribution_conflict')])
def test_review_f3_unassigned_and_conflict_keep_unavailable_line(strategy,reason):
    from test_daily_brief_roll_grouping import _roll_row
    from src.application.daily_decision_brief_renderer import _position_roll_details
    row=_roll_row('conflict')
    row['strategy']=strategy
    target=row['roll_advice']['candidates'][0]
    target['full_cycle']={'status':'unavailable','reason_code':reason}
    assert _position_roll_details(row,market='US',selected=('roll_down',target))[-1]=='全程预计净收 暂不可用'


def test_public_history_facade_reuses_pure_projection_for_plain_frozen_snapshot(tmp_path, monkeypatch):
    import sqlite3
    from copy import deepcopy
    from src.application.ledger import api, short_put_roll_history as owner

    assert api.build_roll_histories is owner.build_roll_histories
    assert "build_roll_histories" in api.__all__
    repo = SQLiteOptionPositionsRepository(tmp_path / "public-history.sqlite3")
    repo.upsert_trade_event(event())
    events = repo.list_trade_events()
    published = api.project_trade_event_log(events)
    snapshot = {"snapshot_status": "trusted", "normalized_account": "fixture", "trade_events": events,
                "account_position_lots": [lot.to_dict() for lot in published.lots]}
    before = deepcopy(snapshot)
    calls = []
    original = owner.project_trade_event_log
    def project(rows):
        calls.append(rows)
        return original(rows)
    def forbidden(*args, **kwargs):
        raise AssertionError("frozen history must not access a database")
    monkeypatch.setattr(owner, "project_trade_event_log", project)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    result = api.build_roll_histories(snapshot, account="fixture", broker="futu", target_lot_ids={"lot-open"})
    assert list(result) == ["lot-open"]
    assert result["lot-open"]["status"] == "available"
    assert Decimal(result["lot-open"]["net_cash"]) == 261
    assert calls == [events]
    assert snapshot == before
