from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from zoneinfo import ZoneInfo

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance.opening_cohort import reduce_opening_cohort_performance
from domain.domain.performance.period import (
    OpeningCohortRequest,
    PeriodRequest,
    normalize_opening_cohort_opening_range,
    normalize_performance_period,
    resolve_opening_cohort_observation_window,
)
from domain.domain.trade_contract_identity import derive_trade_side
from src.application import query_cursor
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import positions
from src.application.agent_tools.performance_presentation import present_option_performance
from src.application.bot.control import renderer as bot_renderer
from src.application.cash_conversion import attach_trade_event_cash_conversions
from src.application.ledger.api import open_performance_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import query, query_http, service
from src.application.performance.query_contracts import PerformanceQueryError
from src.infrastructure import option_performance_client as client
from src.interfaces.cli import option_performance

_TZ = ZoneInfo("Asia/Shanghai")
_REPORT_NOW_MS = int(datetime(2027, 4, 5, 12, 0, 0, tzinfo=_TZ).timestamp() * 1000)
_TOKEN = "v5-opening-cohort-test-token"


def _ms(value: str) -> int:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_TZ)
    return int(dt.timestamp() * 1000)


def _fx_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat()


def _make_event(
    event_id: str,
    event_type: str,
    at: str,
    *,
    account: str = "lx",
    broker: str = "富途",
    symbol: str = "00700",
    option_type: str = "put",
    position_side: str = "short",
    strike: float | Decimal = 100,
    expiration_ymd: str = "2027-02-19",
    contracts: int = 1,
    price: float | Decimal = 10,
    multiplier: int = 100,
    currency: str = "HKD",
    fee: float | Decimal | None = 0,
    fee_basis: str = "actual",
    lot_id: str | None = None,
    target_lot_id: str | None = None,
    target_event_id: str | None = None,
    close_type: str | None = None,
    strategy: str | None = None,
    strategy_group_id: str | None = None,
    fx_rate: float | Decimal | None = 0.90,
    fx_timestamp_ms: int | None = None,
    fx_observed_at_ms: int | None = None,
    extra_payload: dict | None = None,
) -> TradeEvent:
    ts = _ms(at)
    key = ContractKey.from_values(
        broker=broker,
        account=account,
        underlying_symbol=symbol,
        option_type=option_type,
        strike=strike,
        expiration_ymd=expiration_ymd,
    )
    payload: dict = {}
    if event_type in {"open", "close", "expire_close", "assignment", "exercise"}:
        payload["side"] = derive_trade_side(event_type, position_side) or ""
    if close_type is not None:
        payload["close_type"] = close_type
    elif event_type == "close":
        payload["close_type"] = "buy_to_close" if position_side == "short" else "sell_to_close"
    if fee is not None:
        payload["fee_provenance"] = {
            "basis": fee_basis,
            "amount": str(fee),
            "source": "test",
        }
    else:
        payload["fee_provenance"] = {"basis": "missing", "source": "test"}
    if strategy is not None:
        payload["strategy"] = strategy
    if strategy_group_id is not None:
        payload["strategy_group_id"] = strategy_group_id
    if extra_payload:
        payload.update(extra_payload)

    event = TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=ts,
        contract_key=key,
        contracts=contracts,
        price=Decimal(str(price)) if event_type not in {"adjust", "void"} else Decimal("0"),
        currency=currency,
        source="test",
        multiplier=multiplier,
        fees=Decimal(str(fee)) if fee is not None else Decimal("0"),
        lot_id=lot_id if event_type == "open" else None,
        target_lot_id=target_lot_id,
        target_event_id=target_event_id,
        raw_payload=payload,
    )
    if fx_rate is None or event_type in {"adjust", "void"}:
        return event
    pair = f"{currency}CNY"
    rate_ts = fx_timestamp_ms if fx_timestamp_ms is not None else ts
    obs_ts = fx_observed_at_ms if fx_observed_at_ms is not None else (rate_ts + 1)
    fx_payload = {} if currency == "CNY" else {"rates": {pair: float(fx_rate)}, "timestamp": _fx_iso(rate_ts)}
    return attach_trade_event_cash_conversions(
        event,
        fx_payload=fx_payload,
        observed_at_ms=obs_ts,
    )


def _write_repo(tmp_path: Path, events: list[TradeEvent], name: str = "option_positions.sqlite3") -> tuple[Path, SQLiteOptionPositionsRepository]:
    path = tmp_path / "output_shared/state" / name
    repo = SQLiteOptionPositionsRepository(path)
    for event in events:
        repo.upsert_trade_event(event)
    return path, repo


def _run_tool(
    path: Path,
    repo: SQLiteOptionPositionsRepository,
    payload: dict,
    *,
    accounts: list[str] = ["lx"],
    report_now_ms: int = _REPORT_NOW_MS,
) -> tuple[dict, list, dict]:
    cfg = {"accounts": accounts, "portfolio": {}}
    return query.option_performance_report_tool(
        payload,
        load_runtime_config=lambda **kw: (path.parent / "config.hk.json", cfg),
        resolve_public_data_config_path=lambda *args: path.parent / "portfolio.runtime.json",
        normalize_broker=positions.normalize_broker,
        resolve_option_positions_repo=lambda **kw: (path, repo),
        build_option_period_performance=service.build_option_period_performance,
        repo_base=lambda: path.parent,
        mask_path=lambda p: "<bound-runtime>",
        now_ms=report_now_ms,
    )


def _section9_events(*, open_fx: float = 0.90, close_fx: float = 0.90) -> list[TradeEvent]:
    """Contract Section 9 & §4.6 Case 1:
    - 2026-12-01 00:00+08:00: Sell 2 HKD Short Puts, strike=100, mult=100, price=10 (+1000 HKD/contract, fee=0)
    - 2027-01-01 00:00+08:00: Buy to close 1 contract, price=3 (-300 HKD, fee=0)
    - 2027-02-20 00:00+08:00: Expire 1 contract, price=0 (0 HKD, fee=0)
    """
    return [
        _make_event(
            "open-dec",
            "open",
            "2026-12-01T00:00:00+08:00",
            lot_id="lot-dec",
            contracts=2,
            price=10,
            strike=100,
            multiplier=100,
            currency="HKD",
            expiration_ymd="2027-02-19",
            fee=0,
            strategy="csp",
            fx_rate=open_fx,
        ),
        _make_event(
            "close-jan",
            "close",
            "2027-01-01T00:00:00+08:00",
            target_lot_id="lot-dec",
            contracts=1,
            price=3,
            strike=100,
            multiplier=100,
            currency="HKD",
            expiration_ymd="2027-02-19",
            fee=0,
            close_type="buy_to_close",
            fx_rate=close_fx,
        ),
        _make_event(
            "expire-feb",
            "expire_close",
            "2027-02-20T00:00:00+08:00",
            target_lot_id="lot-dec",
            contracts=1,
            price=0,
            strike=100,
            multiplier=100,
            currency="HKD",
            expiration_ymd="2027-02-19",
            fee=0,
            close_type="expire_close",
            fx_rate=close_fx,
        ),
    ]


@contextmanager
def _running_http(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
        assert not thread.is_alive()


# ---------------------------------------------------------------------------
# Group 1: Explicit v4 vs v5 separation, shortcuts, rejections & version isolation
# ---------------------------------------------------------------------------


def test_v4_vs_v5_explicit_separation_and_win_rate_isolation(tmp_path):
    events = [
        _make_event(
            "open-assigned",
            "open",
            "2026-12-01T10:00:00+08:00",
            lot_id="lot-assigned",
            contracts=1,
            price=10,
            strike=100,
            expiration_ymd="2026-12-18",
            fee=0,
            strategy="csp",
        ),
        _make_event(
            "assign-dec",
            "assignment",
            "2026-12-18T16:00:00+08:00",
            target_lot_id="lot-assigned",
            contracts=1,
            price=0,
            strike=100,
            expiration_ymd="2026-12-18",
            fee=0,
            close_type="assignment",
        ),
    ]
    path, repo = _write_repo(tmp_path, events)

    # Identical legacy request stays v4 and preserves v4 cause-based win rate (assignment = loss -> 0.0).
    v4_data, _, _ = _run_tool(
        path,
        repo,
        {"basis": "opening_cohort", "period": "month", "month": "2026-12"},
    )
    assert v4_data["schema_version"] == "option_performance.report.v4"
    assert "option_net_cashflow" in v4_data
    assert v4_data["sell_option_win_rate"]["rate"] == 0.0

    # Same shortcut with explicit contract_version="v5" activates v5 dual-window & net-income win rate.
    v5_shortcut, _, _ = _run_tool(
        path,
        repo,
        {
            "basis": "opening_cohort",
            "contract_version": "v5",
            "period": "month",
            "month": "2026-12",
            "observation_date": "2026-12-31",
        },
    )
    assert v5_shortcut["schema_version"] == "option_performance.report.v5"
    assert "option_net_cashflow" not in v5_shortcut
    assert "option_net_cashflow" not in v5_shortcut["cohort_cashflow"]
    assert v5_shortcut["metadata"]["opening_start"] == "2026-12-01"
    assert v5_shortcut["metadata"]["opening_end"] == "2026-12-31"
    assert v5_shortcut["metadata"]["observation_date"] == "2026-12-31"
    assert v5_shortcut["trade_quality"]["sell"]["win_rate"] == 1.0
    assert v5_shortcut["trade_quality"]["sell"]["put_assignment_rate"] == 1.0
    assert v5_shortcut["lifecycle"]["assigned_contracts"] == 1

    # Exact Section 2 JSON payload (no contract_version required when opening_start + opening_end provided).
    v5_explicit, _, _ = _run_tool(
        path,
        repo,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2027-03-31",
        },
    )
    assert v5_explicit["schema_version"] == "option_performance.report.v5"
    assert v5_explicit["metadata"]["opening_start"] == "2026-12-01"
    assert v5_explicit["metadata"]["opening_end"] == "2026-12-31"
    assert v5_explicit["metadata"]["observation_date"] == "2027-03-31"
    assert "option_net_cashflow" not in v5_explicit


@pytest.mark.parametrize(
    "bad_payload",
    [
        # Mixing shortcut + v5-only param without contract_version="v5"
        {"basis": "opening_cohort", "period": "month", "month": "2026-12", "observation_date": "2027-01-31"},
        {"basis": "opening_cohort", "period": "month", "month": "2026-12", "leg_type": "sell_put"},
        {"basis": "opening_cohort", "period": "month", "month": "2026-12", "strategy": "csp"},
        # Explicit opening_start without opening_end
        {"basis": "opening_cohort", "opening_start": "2026-12-01"},
        # Mixing explicit opening range with shortcut
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "period": "month", "month": "2026-12"},
        # as_of_date on v5
        {"basis": "opening_cohort", "contract_version": "v5", "period": "month", "month": "2026-12", "as_of_date": "2026-12-31"},
        # contract_version="v5" on non-opening_cohort bases
        {"basis": "terminated", "contract_version": "v5", "period": "month", "month": "2026-12"},
        {"basis": "cashflow", "contract_version": "v5", "period": "month", "month": "2026-12"},
        {"basis": "evaluation", "contract_version": "v5", "period": "month", "month": "2026-12"},
        # opening_start > opening_end
        {"basis": "opening_cohort", "opening_start": "2026-12-31", "opening_end": "2026-12-01", "observation_date": "2027-01-31"},
        # opening_end > observation_date
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-15"},
        # Invalid contract_version
        {"basis": "opening_cohort", "contract_version": "v99", "opening_start": "2026-12-01", "opening_end": "2026-12-31"},
    ],
)
def test_v5_invalid_request_combinations_fail_closed_with_input_error(tmp_path, bad_payload):
    path, repo = _write_repo(tmp_path, _section9_events())
    with pytest.raises(PerformanceQueryError) as exc_info:
        _run_tool(path, repo, bad_payload)
    assert exc_info.value.code == "INPUT_ERROR"


def test_http_client_rejects_v4_v5_schema_mismatch(monkeypatch):
    # Fake HTTP server returning v4 payload for a v5 request -> service_protocol_invalid.
    class _FakeResp:
        code = 200

        def read(self, _limit=None):
            return json.dumps(
                {
                    "ok": True,
                    "schema_version": "option_performance.api.v1",
                    "data": {
                        "schema_version": "option_performance.report.v4",
                        "basis": "opening_cohort",
                        "metric_semantics": "opening_cohort_cashflow",
                        "period": {},
                        "scope": {},
                        "coverage": {},
                        "freshness": {},
                        "quality": {},
                        "option_net_cashflow": {},
                    },
                    "warnings": [],
                    "meta": {},
                }
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, _request, timeout=0):  # noqa: ARG002
            return _FakeResp()

    monkeypatch.setattr(client, "build_opener", lambda *args, **kwargs: _FakeOpener())
    with pytest.raises(PerformanceQueryError) as exc_info:
        client.query_option_performance(
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-31",
                "observation_date": "2027-01-31",
            },
            url="http://127.0.0.1:19999",
            token=_TOKEN,
        )
    assert exc_info.value.code == "SERVICE_ERROR"
    assert "service_protocol_invalid" in exc_info.value.details.get("reason_codes", [])


# ---------------------------------------------------------------------------
# Group 2: Pre-projection cutoff (01), bidirectional opened_at (01a), FX cutoff (04a)
# ---------------------------------------------------------------------------


def test_pre_projection_cutoff_blocks_future_combo_leg_and_future_abnormal_close(tmp_path):
    # Reproduces test_performance_weighted_reducer.py:1324-1336: Aug Put + Sep Call share combo_yield group.
    aug_put = _make_event(
        "open-aug-put",
        "open",
        "2026-08-15T10:00:00+08:00",
        symbol="NVDA",
        option_type="put",
        position_side="short",
        strike=100,
        expiration_ymd="2026-10-16",
        currency="USD",
        price=2,
        fee=0,
        lot_id="lot-aug-put",
        strategy="combo_yield",
        strategy_group_id="combo_yield:cross-month",
        extra_payload={"leg_role": "funding_put"},
        fx_rate=7.0,
    )
    sep_call = _make_event(
        "open-sep-call",
        "open",
        "2026-09-05T10:00:00+08:00",
        symbol="NVDA",
        option_type="call",
        position_side="long",
        strike=120,
        expiration_ymd="2026-10-16",
        currency="USD",
        price=1,
        fee=0,
        lot_id="lot-sep-call",
        strategy="combo_yield",
        strategy_group_id="combo_yield:cross-month",
        extra_payload={"leg_role": "participation_call"},
        fx_rate=7.0,
    )
    # Post-cutoff abnormal over-close (tries to close 5 contracts on a 1-contract lot in Oct).
    oct_overclose = _make_event(
        "close-oct-bad",
        "close",
        "2026-10-02T10:00:00+08:00",
        symbol="NVDA",
        option_type="put",
        position_side="short",
        strike=100,
        expiration_ymd="2026-10-16",
        currency="USD",
        contracts=5,
        price=1,
        fee=0,
        target_lot_id="lot-aug-put",
        fx_rate=7.0,
    )

    path_before, repo_before = _write_repo(tmp_path, [aug_put], name="before.sqlite3")
    path_after, repo_after = _write_repo(
        tmp_path, [aug_put, sep_call, oct_overclose], name="after.sqlite3"
    )

    q_aug = {
        "basis": "opening_cohort",
        "opening_start": "2026-08-01",
        "opening_end": "2026-08-31",
        "observation_date": "2026-08-31",
        "group_by": ["strategy"],
        "include_rows": True,
    }
    before, _, _ = _run_tool(path_before, repo_before, q_aug)
    after, _, _ = _run_tool(path_after, repo_after, q_aug)

    # Every business field & diagnostic must be bit-for-bit identical (only ledger_input_hash differs).
    for key in ("lifecycle", "cohort_cashflow", "cohort_income", "trade_quality", "capital_efficiency", "groups", "rows"):
        assert after[key] == before[key], f"future event leaked into {key}"
    assert {k: v for k, v in after["quality"].items() if k != "ledger_input_hash"} == {
        k: v for k, v in before["quality"].items() if k != "ledger_input_hash"
    }
    assert after["groups"][0]["key"] == {"strategy": "unclassified"} or after["groups"][0]["key"]["strategy"] != "csp_lc"
    assert after["metadata"]["ledger_input_hash"] != before["metadata"]["ledger_input_hash"]

    # Observing the same Aug cohort on 2026-09-30 DOES recognize cross-opening-window combo csp_lc
    # while still ignoring the Oct over-close!
    q_sep = {**q_aug, "observation_date": "2026-09-30"}
    at_sep, _, _ = _run_tool(path_after, repo_after, q_sep)
    assert at_sep["lifecycle"]["opened_contracts"] == 1
    assert at_sep["groups"][0]["key"] == {"strategy": "csp_lc"}
    assert at_sep["quality"]["status"] == "observed"


def test_bidirectional_opened_at_audit_adjustment_and_late_void(tmp_path):
    # 1. Backward move INTO cutoff: originally 2027-01-01, audited on 2027-01-02 to 2026-12-31.
    open_moved_in = _make_event(
        "open-in",
        "open",
        "2027-01-01T10:00:00+08:00",
        lot_id="lot-in",
        contracts=1,
        price=10,
        fee=0,
        strategy="csp",
    )
    adj_move_in = _make_event(
        "adj-in",
        "adjust",
        "2027-01-02T10:00:00+08:00",
        target_lot_id="lot-in",
        extra_payload={"patch": {"opened_at": _ms("2026-12-31T10:00:00+08:00")}},
    )
    # 2. Forward move OUT OF cutoff: originally 2026-12-31, audited on 2027-01-02 to 2027-01-02.
    open_moved_out = _make_event(
        "open-out",
        "open",
        "2026-12-31T11:00:00+08:00",
        lot_id="lot-out",
        symbol="09988",
        contracts=1,
        price=5,
        fee=0,
        strategy="csp",
    )
    adj_move_out = _make_event(
        "adj-out",
        "adjust",
        "2027-01-02T11:00:00+08:00",
        target_lot_id="lot-out",
        symbol="09988",
        extra_payload={"patch": {"opened_at": _ms("2027-01-02T11:00:00+08:00")}},
    )
    # Future close on lot-in on 2027-01-10 MUST stay excluded at observation_date=2026-12-31.
    close_future = _make_event(
        "close-in-jan",
        "close",
        "2027-01-10T10:00:00+08:00",
        target_lot_id="lot-in",
        contracts=1,
        price=4,
        fee=0,
    )
    path, repo = _write_repo(
        tmp_path, [open_moved_in, adj_move_in, open_moved_out, adj_move_out, close_future]
    )

    data, _, _ = _run_tool(
        path,
        repo,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
            "include_rows": True,
        },
    )
    assert data["lifecycle"]["opened_lots"] == 1
    assert data["lifecycle"]["opened_contracts"] == 1
    assert data["lifecycle"]["terminated_contracts"] == 0
    assert [row["open_lot_id"] for row in data["rows"]] == ["lot-in"]
    assert data["cohort_cashflow"]["opening_gross_cashflow"]["by_currency"]["HKD"]["amount"] == 1000.0
    hash_before_void = data["metadata"]["ledger_input_hash"]

    # Late void of open-in updates historical result AND changes ledger_input_hash.
    repo.upsert_trade_event(
        _make_event(
            "void-in",
            "void",
            "2027-02-01T10:00:00+08:00",
            target_event_id="open-in",
            target_lot_id="lot-in",
        )
    )
    after_void, _, _ = _run_tool(
        path,
        repo,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
        },
    )
    assert after_void["lifecycle"]["lifecycle_status"] == "empty"
    assert after_void["metadata"]["ledger_input_hash"] != hash_before_void

    # Default observation_date & data_as_of follow audited effective_opened_at_ms (2026-12-20, not raw 2026-12-25).
    open_audited = _make_event(
        "open-aud",
        "open",
        "2026-12-25T10:00:00+08:00",
        lot_id="lot-aud",
        contracts=1,
        price=10,
        fee=0,
    )
    adj_audited = _make_event(
        "adj-aud",
        "adjust",
        "2026-12-26T10:00:00+08:00",
        target_lot_id="lot-aud",
        extra_payload={"patch": {"opened_at": _ms("2026-12-20T10:00:00+08:00")}},
    )
    path2, repo2 = _write_repo(tmp_path, [open_audited, adj_audited], name="default_obs.sqlite3")
    default_res, _, _ = _run_tool(
        path2,
        repo2,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-20",
        },
    )
    assert default_res["metadata"]["observation_date"] == "2026-12-20"
    assert default_res["metadata"]["data_as_of"].startswith("2026-12-20T10:00:00")


def test_fx_quote_cutoff_midnight_late_recorded_and_zero_identity_scope(tmp_path):
    # A. Exact midnight boundary: 2026-09-30 12:00 trade (+200 USD) with 2026-10-01 00:00+08:00 quote (rate 7.0).
    open_midnight = _make_event(
        "open-mid",
        "open",
        "2026-09-30T12:00:00+08:00",
        lot_id="lot-mid",
        symbol="NVDA",
        currency="USD",
        price=2,
        strike=100,
        expiration_ymd="2026-10-16",
        fee=0,
        fx_rate=7.0,
        fx_timestamp_ms=_ms("2026-10-01T00:00:00+08:00"),
        fx_observed_at_ms=_ms("2026-10-01T00:00:01+08:00"),
    )
    path_mid, repo_mid = _write_repo(tmp_path, [open_midnight], name="fx_mid.sqlite3")

    at_sep30, _, _ = _run_tool(
        path_mid,
        repo_mid,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
        },
    )
    assert at_sep30["cohort_cashflow"]["opening_gross_cashflow"]["by_currency"]["USD"] == {
        "amount": 200.0,
        "status": "observed",
        "missing": [],
    }
    assert at_sep30["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["amount"] is None
    assert at_sep30["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["status"] == "incomplete"
    assert "cash_conversion_after_observation_date" in at_sep30["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["missing"]
    assert at_sep30["capital_efficiency"]["cny_total"]["capital_days"] is None
    assert "cash_conversion_after_observation_date" in at_sep30["capital_efficiency"]["cny_total"]["missing"]

    # At 2026-10-01, the 2026-10-01T00:00:00+08:00 quote IS admitted (< 2026-10-02T00:00:00+08:00).
    at_oct01, _, _ = _run_tool(
        path_mid,
        repo_mid,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-10-01",
        },
    )
    assert at_oct01["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"] == {
        "currency": "CNY",
        "amount": 1400.0,
        "status": "observed",
        "missing": [],
    }

    # B. Late-recorded historical quote: rate_timestamp=09-30 15:00, observed_at=10-05 -> ADMITTED at 09-30!
    open_late_rec = _make_event(
        "open-late-rec",
        "open",
        "2026-09-30T12:00:00+08:00",
        lot_id="lot-late-rec",
        symbol="NVDA",
        currency="USD",
        price=2,
        strike=100,
        expiration_ymd="2026-10-16",
        fee=0,
        fx_rate=7.0,
        fx_timestamp_ms=_ms("2026-09-30T15:00:00+08:00"),
        fx_observed_at_ms=_ms("2026-10-05T10:00:00+08:00"),
    )
    # Verify actual zero fee with rate_timestamp=None (zero_identity from empty fx_payload) stays observed!
    fee_conv_raw = dict(open_late_rec.raw_payload["cash_conversions"])
    fee_conv_raw["option_fee_cash"] = {**fee_conv_raw["option_fee_cash"], "rate_timestamp": None}
    open_late_rec = replace(
        open_late_rec,
        raw_payload={**open_late_rec.raw_payload, "cash_conversions": fee_conv_raw},
    )
    path_late, repo_late = _write_repo(tmp_path, [open_late_rec], name="fx_late.sqlite3")
    late_res, _, _ = _run_tool(
        path_late,
        repo_late,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
        },
    )
    assert late_res["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["amount"] == 1400.0
    assert late_res["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["status"] == "observed"
    fee_conv = open_late_rec.raw_payload["cash_conversions"]["option_fee_cash"]
    assert fee_conv["method"] == "zero_identity"
    assert fee_conv["rate_timestamp"] is None
    assert late_res["cohort_cashflow"]["opening_fees"]["cny_total"]["amount"] == 0.0
    assert late_res["cohort_cashflow"]["opening_fees"]["cny_total"]["status"] == "observed"

    # C. USD zero-cash expiry with zero_identity (rate_timestamp=None, fx_payload={}) remains observed.
    exp_zero_raw = _make_event(
        "exp-zero",
        "expire_close",
        "2026-10-17T00:00:00+08:00",
        target_lot_id="lot-late-rec",
        symbol="NVDA",
        currency="USD",
        price=0,
        strike=100,
        expiration_ymd="2026-10-16",
        fee=0,
        close_type="expire_close",
        fx_rate=None,
    )
    exp_zero = attach_trade_event_cash_conversions(
        exp_zero_raw,
        fx_payload={},
        observed_at_ms=exp_zero_raw.event_time_ms + 1,
    )
    assert exp_zero.raw_payload["cash_conversions"]["option_trade_cash_gross"]["method"] == "zero_identity"
    assert exp_zero.raw_payload["cash_conversions"]["option_trade_cash_gross"]["rate_timestamp"] is None
    repo_late.upsert_trade_event(exp_zero)
    exp_res, _, _ = _run_tool(
        path_late,
        repo_late,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-10-31",
        },
    )
    assert exp_res["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["amount"] == 0.0
    assert exp_res["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["status"] == "observed"
    assert exp_res["cohort_income"]["final_net_income"]["cny_total"]["amount"] == 1400.0

    # D. Misbound zero_identity credential MUST be rejected (cash_conversion_corrupt:*).
    corrupt_convs = dict(exp_zero.raw_payload["cash_conversions"])
    corrupt_convs["option_trade_cash_gross"] = {
        **corrupt_convs["option_trade_cash_gross"],
        "cash_fact_id": "wrong-fact-id",
    }
    bad_exp = replace(exp_zero, raw_payload={**exp_zero.raw_payload, "cash_conversions": corrupt_convs})
    path_bad, repo_bad = _write_repo(tmp_path, [open_late_rec, bad_exp], name="fx_bad_zero.sqlite3")
    bad_res, _, _ = _run_tool(
        path_bad,
        repo_bad,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-10-31",
        },
    )
    assert bad_res["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["amount"] is None
    assert bad_res["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["status"] == "incomplete"
    assert any(
        code.startswith("cash_conversion_corrupt:")
        for code in bad_res["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["missing"]
    )

    # E. Truly missing fee stays incomplete (actual_fee_missing), never coerced to zero_identity.
    open_no_fee = _make_event(
        "open-no-fee",
        "open",
        "2026-09-30T12:00:00+08:00",
        lot_id="lot-no-fee",
        symbol="NVDA",
        currency="USD",
        price=2,
        strike=100,
        expiration_ymd="2026-10-16",
        fee=None,
        fx_rate=7.0,
    )
    path_nf, repo_nf = _write_repo(tmp_path, [open_no_fee], name="fx_no_fee.sqlite3")
    nf_res, _, _ = _run_tool(
        path_nf,
        repo_nf,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
        },
    )
    assert nf_res["cohort_cashflow"]["opening_fees"]["by_currency"]["USD"]["amount"] is None
    assert nf_res["cohort_cashflow"]["opening_fees"]["by_currency"]["USD"]["status"] == "incomplete"
    assert "fee_missing" in nf_res["cohort_cashflow"]["opening_fees"]["by_currency"]["USD"]["missing"]
    assert nf_res["cohort_cashflow"]["opening_fees"]["cny_total"]["amount"] is None
    assert nf_res["cohort_cashflow"]["opening_fees"]["cny_total"]["status"] == "incomplete"

    # F. Rate-less zero_identity (price=0 open) NEVER converts non-zero foreign occupied_capital!
    open_zero_prem = _make_event(
        "open-zero-prem",
        "open",
        "2026-09-30T00:00:00+08:00",
        lot_id="lot-zero-prem",
        symbol="NVDA",
        currency="USD",
        price=0,
        strike=100,
        expiration_ymd="2026-10-16",
        fee=0,
        fx_rate=7.0,
    )
    assert open_zero_prem.raw_payload["cash_conversions"]["option_trade_cash_gross"]["method"] == "zero_identity"
    path_zp, repo_zp = _write_repo(tmp_path, [open_zero_prem], name="fx_zero_prem.sqlite3")
    zp_res, _, _ = _run_tool(
        path_zp,
        repo_zp,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
        },
    )
    assert zp_res["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["amount"] == 0.0
    assert zp_res["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["status"] == "observed"
    assert zp_res["capital_efficiency"]["by_currency"]["USD"]["average_occupied_capital"] == 10000.0
    assert zp_res["capital_efficiency"]["cny_total"]["capital_days"] is None
    assert zp_res["capital_efficiency"]["cny_total"]["status"] == "incomplete"


# ---------------------------------------------------------------------------
# Group 3: Full filtered report vs explicit pagination & cache isolation (02)
# ---------------------------------------------------------------------------


def test_v5_full_filtered_report_explicit_pagination_cache_isolation_and_http_cli_agent(tmp_path, monkeypatch):
    events = [
        _make_event(
            "open-nvda",
            "open",
            "2026-09-01T10:00:00+08:00",
            lot_id="lot-nvda",
            symbol="NVDA",
            option_type="put",
            position_side="short",
            currency="USD",
            price=2,
            strike=100,
            expiration_ymd="2026-10-16",
            fee=0,
            strategy="csp",
            fx_rate=7.0,
        ),
        _make_event(
            "open-tsla",
            "open",
            "2026-09-02T10:00:00+08:00",
            lot_id="lot-tsla",
            symbol="TSLA",
            option_type="call",
            position_side="short",
            currency="USD",
            price=3,
            strike=200,
            expiration_ymd="2026-10-16",
            fee=0,
            strategy="cc",
            fx_rate=7.0,
        ),
    ]
    path, repo = _write_repo(tmp_path, events)
    cfg = {"accounts": ["lx"], "portfolio": {}}
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(query_cursor, "_key", lambda: "isolated-v5-cursor-key")
    monkeypatch.setattr(query_http, "load_runtime_config", lambda **kw: (tmp_path / "config.us.json", cfg))
    monkeypatch.setattr(query_http, "resolve_public_data_config_path", lambda *args: tmp_path / "portfolio.runtime.json")

    server = query_http.create_performance_query_server(
        config_key="us", config_path=tmp_path / "config.us.json", token=_TOKEN, port=0
    )
    with _running_http(server) as url:
        # 1. Full filtered report: symbol + array group_by + include_rows=True simultaneously!
        q_nvda = {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
            "symbol": "NVDA",
            "group_by": ["symbol", "strategy"],
            "include_rows": True,
        }
        nvda_remote, _, _ = client.query_option_performance(q_nvda, url=url, token=_TOKEN)
        assert nvda_remote["schema_version"] == "option_performance.report.v5"
        assert "view" not in nvda_remote
        assert nvda_remote["lifecycle"]["opened_contracts"] == 1
        assert len(nvda_remote["groups"]) == 1
        assert nvda_remote["groups"][0]["key"] == {"symbol": "NVDA", "strategy": "csp"}
        assert len(nvda_remote["rows"]) == 1
        assert nvda_remote["rows"][0]["symbol"] == "NVDA"

        # Switching symbol / leg_type / strategy on the SAME window must NEVER cross-contaminate cache.
        q_tsla = {**q_nvda, "symbol": "TSLA"}
        tsla_remote, _, _ = client.query_option_performance(q_tsla, url=url, token=_TOKEN)
        assert tsla_remote["lifecycle"]["opened_contracts"] == 1
        assert tsla_remote["groups"][0]["key"] == {"symbol": "TSLA", "strategy": "cc"}

        q_leg = {
            "basis": "opening_cohort",
            "opening_start": "2026-09-01",
            "opening_end": "2026-09-30",
            "observation_date": "2026-09-30",
            "leg_type": "sell_call",
        }
        leg_remote, _, _ = client.query_option_performance(q_leg, url=url, token=_TOKEN)
        assert leg_remote["lifecycle"]["opened_contracts"] == 1
        assert leg_remote["cohort_cashflow"]["opening_gross_cashflow"]["by_currency"]["USD"]["amount"] == 300.0

        # 2. Explicit pagination: view=summary, view=groups, view=rows + cursor validation.
        summary_page, _, _ = client.query_option_performance(
            {
                "basis": "opening_cohort",
                "opening_start": "2026-09-01",
                "opening_end": "2026-09-30",
                "observation_date": "2026-09-30",
                "view": "summary",
            },
            url=url,
            token=_TOKEN,
        )
        assert summary_page["view"] == "summary"
        assert "groups" not in summary_page and "rows" not in summary_page
        assert summary_page["lifecycle"]["opened_contracts"] == 2

        groups_p1, _, _ = client.query_option_performance(
            {
                "basis": "opening_cohort",
                "opening_start": "2026-09-01",
                "opening_end": "2026-09-30",
                "observation_date": "2026-09-30",
                "view": "groups",
                "group_by": ["symbol"],
                "limit": 1,
            },
            url=url,
            token=_TOKEN,
        )
        assert groups_p1["view"] == "groups"
        assert len(groups_p1["groups"]) == 1
        assert groups_p1["pagination"]["has_more"] is True
        cursor_g = groups_p1["pagination"]["next_cursor"]
        assert cursor_g

        groups_p2, _, _ = client.query_option_performance(
            {
                "basis": "opening_cohort",
                "opening_start": "2026-09-01",
                "opening_end": "2026-09-30",
                "observation_date": "2026-09-30",
                "view": "groups",
                "group_by": ["symbol"],
                "limit": 1,
                "cursor": cursor_g,
            },
            url=url,
            token=_TOKEN,
        )
        assert len(groups_p2["groups"]) == 1
        assert groups_p2["groups"][0]["key"] != groups_p1["groups"][0]["key"]
        assert groups_p2["pagination"]["has_more"] is False

        # Changing filter/dimension invalidates old cursor -> cursor_invalidated.
        with pytest.raises(PerformanceQueryError) as bad_cur:
            client.query_option_performance(
                {
                    "basis": "opening_cohort",
                    "opening_start": "2026-09-01",
                    "opening_end": "2026-09-30",
                    "observation_date": "2026-09-30",
                    "view": "groups",
                    "group_by": ["strategy"],
                    "limit": 1,
                    "cursor": cursor_g,
                },
                url=url,
                token=_TOKEN,
            )
        assert bad_cur.value.code == "INPUT_ERROR"
        assert bad_cur.value.message == "cursor_invalidated"

        # view=rows rejects group_by.
        with pytest.raises(PerformanceQueryError) as bad_rows:
            client.query_option_performance(
                {
                    "basis": "opening_cohort",
                    "opening_start": "2026-09-01",
                    "opening_end": "2026-09-30",
                    "observation_date": "2026-09-30",
                    "view": "rows",
                    "group_by": ["symbol"],
                    "limit": 1,
                },
                url=url,
                token=_TOKEN,
            )
        assert bad_rows.value.code == "INPUT_ERROR"

        # CLI parser & payload builder end-to-end against HTTP service.
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", _TOKEN)
        cli_args = Namespace(
            option_performance_command="report",
            config_key="us",
            config_path=None,
            data_config=None,
            account=None,
            broker=None,
            period=None,
            basis="opening_cohort",
            contract_version=None,
            opening_start="2026-09-01",
            opening_end="2026-09-30",
            observation_date="2026-09-30",
            leg_type=None,
            strategy=None,
            month=None,
            year=None,
            as_of_date=None,
            include_rows=True,
            view=None,
            group_by=["symbol", "strategy"],
            symbol="NVDA",
            limit=None,
            cursor=None,
            eval_view=None,
            eval_strategy=None,
            eval_symbol=None,
            window_kind=None,
            start_at_ms=None,
            end_at_ms=None,
            evidence_file=None,
            format="json",
            json_mode=True,
        )
        cli_payload = option_performance._report_payload(cli_args)
        assert cli_payload["opening_start"] == "2026-09-01"
        assert cli_payload["group_by"] == ["symbol", "strategy"]
        assert "period" not in cli_payload
        assert "view" not in cli_payload

        # Agent Tool & presentation end-to-end.
        tool_data, tool_warnings, tool_meta = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(q_nvda)
        assert tool_data == nvda_remote
        presented = present_option_performance(
            q_nvda, query=lambda req: (tool_data, tool_warnings, tool_meta)
        )
        assert presented[0]["schema_version"] == "option_performance.report.v5"

        # Mutating ledger invalidates cursor with READ_ERROR / source_changed.
        repo.upsert_trade_event(
            _make_event(
                "open-aapl",
                "open",
                "2026-09-03T10:00:00+08:00",
                lot_id="lot-aapl",
                symbol="AAPL",
                currency="USD",
                price=1,
                strike=150,
                expiration_ymd="2026-10-16",
                fee=0,
                strategy="csp",
                fx_rate=7.0,
            )
        )
        with pytest.raises(PerformanceQueryError) as src_changed:
            client.query_option_performance(
                {
                    "basis": "opening_cohort",
                    "opening_start": "2026-09-01",
                    "opening_end": "2026-09-30",
                    "observation_date": "2026-09-30",
                    "view": "groups",
                    "group_by": ["symbol"],
                    "limit": 1,
                    "cursor": cursor_g,
                },
                url=url,
                token=_TOKEN,
            )
        assert src_changed.value.code == "READ_ERROR"
        assert src_changed.value.message == "source_changed"

    # Oversized root summary without groups fails closed with scope_too_broad.
    oversized_summary = {
        **summary_page,
        "metadata": {
            **summary_page["metadata"],
            "accounts": [f"account_{idx:04d}" for idx in range(600)],
        },
    }
    with pytest.raises(AgentToolError) as too_broad:
        present_option_performance(
            {
                "basis": "opening_cohort",
                "opening_start": "2026-09-01",
                "opening_end": "2026-09-30",
                "view": "summary",
            },
            query=lambda _req: (oversized_summary, [], {}),
        )
    assert too_broad.value.code == "READ_ERROR"
    assert too_broad.value.message == "scope_too_broad"


# ---------------------------------------------------------------------------
# Group 4: Section 9 acceptance (①②③④) + §4.6 Case 1, 2A, 2B, 2C, 2D
# ---------------------------------------------------------------------------


def test_section9_four_bases_and_case1_capital_denominators(tmp_path):
    events = _section9_events(open_fx=0.90, close_fx=0.90)
    path, repo = _write_repo(tmp_path, events)

    def _obs(obs_date: str) -> dict:
        data, _, _ = _run_tool(
            path,
            repo,
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-31",
                "observation_date": obs_date,
            },
        )
        return data

    # Obs 1: 2026-12-31 (open, 0%)
    d1 = _obs("2026-12-31")
    assert d1["lifecycle"]["lifecycle_status"] == "open"
    assert d1["lifecycle"]["completion_rate"] == 0.0
    assert d1["cohort_cashflow"]["cumulative_net_cashflow"]["by_currency"]["HKD"]["amount"] == 2000.0
    assert d1["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == 0.0
    assert d1["cohort_income"]["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"] == 2000.0
    assert d1["cohort_income"]["final_net_income"] is None
    c1 = d1["capital_efficiency"]["by_currency"]["HKD"]
    assert c1["realized_capital_days"] == 0.0
    assert c1["remaining_capital_days"] == 620000.0
    assert c1["capital_days"] == 620000.0
    assert c1["cohort_statistic_days"] == 31.0
    assert c1["average_occupied_capital"] == 20000.0
    assert c1["avg_holding_days"] is None
    assert c1["realized_statistic_days"] is None
    assert c1["realized_return"] is None
    assert c1["realized_annualized_return"] is None
    assert c1["final_return"] is None

    # Obs 2: 2027-01-31 (partial, 50%)
    d2 = _obs("2027-01-31")
    assert d2["lifecycle"]["lifecycle_status"] == "partial"
    assert d2["lifecycle"]["completion_rate"] == 0.5
    assert d2["cohort_cashflow"]["cumulative_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1700.0
    assert d2["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == 700.0
    assert d2["cohort_income"]["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1000.0
    assert d2["cohort_income"]["final_net_income"] is None
    c2 = d2["capital_efficiency"]["by_currency"]["HKD"]
    assert c2["realized_capital_days"] == 310000.0
    assert c2["remaining_capital_days"] == 620000.0
    assert c2["capital_days"] == 930000.0
    assert c2["cohort_statistic_days"] == 62.0
    assert c2["average_occupied_capital"] == 15000.0
    assert c2["avg_holding_days"] == 31.0
    assert c2["realized_statistic_days"] == 31.0
    assert c2["realized_average_occupied_capital"] == 10000.0
    assert c2["realized_return"] == pytest.approx(0.07, abs=1e-12)
    assert c2["realized_annualized_return"] == pytest.approx(0.824193548387, abs=1e-12)
    assert c2["final_statistic_days"] is None
    assert c2["final_return"] is None

    # Obs 3: 2027-02-28 (completed, 100%)
    d3 = _obs("2027-02-28")
    assert d3["lifecycle"]["lifecycle_status"] == "completed"
    assert d3["lifecycle"]["completion_rate"] == 1.0
    assert d3["cohort_cashflow"]["cumulative_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1700.0
    assert d3["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == 1700.0
    assert d3["cohort_income"]["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"] == 0.0
    assert d3["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] == 1700.0
    c3 = d3["capital_efficiency"]["by_currency"]["HKD"]
    assert c3["realized_capital_days"] == 1120000.0
    assert c3["remaining_capital_days"] == 0.0
    assert c3["capital_days"] == 1120000.0
    assert c3["cohort_statistic_days"] == 81.0
    assert c3["average_occupied_capital"] == pytest.approx(13827.160494, abs=1e-6)
    assert c3["avg_holding_days"] == 56.0
    assert c3["realized_statistic_days"] == 81.0
    assert c3["realized_average_occupied_capital"] == pytest.approx(13827.160494, abs=1e-6)
    assert c3["realized_return"] == pytest.approx(0.122946428571, abs=1e-12)
    assert c3["realized_annualized_return"] == pytest.approx(0.554017857143, abs=1e-12)
    assert c3["final_statistic_days"] == 81.0
    assert c3["final_average_occupied_capital"] == pytest.approx(13827.160494, abs=1e-6)
    assert c3["final_return"] == pytest.approx(0.122946428571, abs=1e-12)
    assert c3["final_annualized_return"] == pytest.approx(0.554017857143, abs=1e-12)

    # Obs 4: 2027-03-31 (post-completion invariance!)
    d4 = _obs("2027-03-31")
    assert d4["capital_efficiency"]["by_currency"]["HKD"] == c3
    assert d4["cohort_income"] == d3["cohort_income"]
    assert d4["cohort_cashflow"] == d3["cohort_cashflow"]

    # Verify ① terminated on the exact same ledger: Dec=0, Jan=700, Feb=1000.
    for month, expected_amt in (("2026-12", 0.0), ("2027-01", 700.0), ("2027-02", 1000.0)):
        t_data, _, _ = _run_tool(path, repo, {"basis": "terminated", "period": "month", "month": month})
        by_ccy = t_data["terminated_option_net_income"]["by_currency"]
        actual = by_ccy["HKD"]["amount"] if "HKD" in by_ccy else 0.0
        assert actual == expected_amt

    # Verify ② cashflow on the exact same ledger: Dec=2000, Jan=-300, Feb=0.
    for month, expected_amt in (("2026-12", 2000.0), ("2027-01", -300.0), ("2027-02", 0.0)):
        cf_data, _, _ = _run_tool(path, repo, {"basis": "cashflow", "period": "month", "month": month})
        by_ccy = cf_data["period_option_net_cashflow"]["by_currency"]
        actual = by_ccy["HKD"]["total"]["amount"] if "HKD" in by_ccy else 0.0
        assert actual == expected_amt

    # Verify ④ evaluation over the full Dec 1 – Feb 28 window:
    # period option contribution = 1700 HKD (observed) counted ONCE, AND cycle_option_pnl = 1700 HKD.
    eval_full, _, _ = _run_tool(
        path,
        repo,
        {
            "basis": "evaluation",
            "window_kind": "statement",
            "start_at_ms": _ms("2026-12-01T00:00:00+08:00"),
            "end_at_ms": _ms("2027-03-01T00:00:00+08:00"),
        },
    )
    opt_contrib = eval_full["accounting"]["contributions"]["option"]["by_currency"]["HKD"]
    assert opt_contrib["status"] == "observed"
    assert Decimal(str(opt_contrib["value"])) == Decimal("1700")
    option_lots = eval_full["accounting"]["contributions"]["option_lots"]
    assert len(option_lots) == 1
    assert Decimal(str(option_lots[0]["cycle_option_pnl"]["value"])) == Decimal("1700")


def test_case2_divergent_fx_cumulative_rounding_missing_close_fx_and_multicurrency_merge(tmp_path):
    # Case 2A: open +1000 HKD @ 0.90 (+900 CNY), close -300 HKD @ 0.80 (-240 CNY) -> 660 CNY (NOT 630)!
    open_2a = _make_event(
        "open-2a",
        "open",
        "2026-12-01T00:00:00+08:00",
        lot_id="lot-2a",
        contracts=1,
        price=10,
        strike=100,
        multiplier=100,
        currency="HKD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=0.90,
    )
    close_2a = _make_event(
        "close-2a",
        "close",
        "2027-01-01T00:00:00+08:00",
        target_lot_id="lot-2a",
        contracts=1,
        price=3,
        strike=100,
        multiplier=100,
        currency="HKD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=0.80,
    )
    path_2a, repo_2a = _write_repo(tmp_path, [open_2a, close_2a], name="case2a.sqlite3")
    res_2a, _, _ = _run_tool(
        path_2a,
        repo_2a,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2027-01-31",
        },
    )
    assert res_2a["cohort_cashflow"]["opening_net_cashflow"]["cny_total"]["amount"] == 900.0
    assert res_2a["cohort_cashflow"]["subsequent_net_cashflow"]["cny_total"]["amount"] == -240.0
    assert res_2a["cohort_cashflow"]["cumulative_net_cashflow"]["cny_total"]["amount"] == 660.0
    assert res_2a["cohort_income"]["realized_net_income"]["cny_total"]["amount"] == 660.0
    assert res_2a["cohort_income"]["final_net_income"]["cny_total"]["amount"] == 660.0
    cap_cny_2a = res_2a["capital_efficiency"]["cny_total"]
    assert cap_cny_2a["capital_days"] == 279000.0
    assert cap_cny_2a["final_average_occupied_capital"] == 9000.0
    assert cap_cny_2a["final_return"] == pytest.approx(0.073333333333, abs=1e-12)
    assert cap_cny_2a["final_annualized_return"] == pytest.approx(0.863440860215, abs=1e-12)

    # Case 2B: Exact ROUND_HALF_UP cumulative-rounding intermediates for 100/3: [33.333333, 33.333334, 33.333333].
    open_2b = _make_event(
        "open-2b",
        "open",
        "2026-12-01T00:00:00+08:00",
        lot_id="lot-2b",
        contracts=3,
        price=Decimal("0.333333"),  # overridden below via exact persisted 100 CNY conversion
        strike=100,
        multiplier=100,
        currency="CNY",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=None,
    )
    # Build exact 100.000000 CNY gross opening event: 3 contracts * 100 mult * (1/3)? Better: USD 100 @ FX=1.0!
    open_2b = _make_event(
        "open-2b",
        "open",
        "2026-12-01T00:00:00+08:00",
        lot_id="lot-2b",
        symbol="NVDA",
        contracts=3,
        price=Decimal("1"),  # 3 * 100 * 1 = 300 USD -> at FX=1/3? No, use mult=10, price=10/3? Let's use USD 100 total:
        # Easier: contracts=3, multiplier=1, price=100/3? No, quantize_money(price*mult*3) needs exact 100 ->
        # use multiplier=100, contracts=3, price=Decimal("0.5") => 150 USD, fx_rate=Decimal("100")/Decimal("150")?
        # Even cleaner: contracts=3, multiplier=100, price=Decimal("1") => 300 HKD, fx_rate=Decimal("100")/Decimal("300")?
        # Wait: validate_observed_cash_conversion checks quantize_money(native * fx_rate) == amount_cny!
        # So native=100 USD (contracts=3? No: native=300? Wait: 100.000000 * 1 = 100, or native=200 * 0.5 = 100:
        # contracts=3, multiplier=10, price=Decimal("10") -> 300? Wait: 3 * 100 * (1) = 300. What fx gives exact 100.000000?
        # 300 * 0.333333333333... -> Decimal("300") * Decimal("0.3333333333") = 99.99999999 -> quantize_money = 100.000000!
        strike=100,
        multiplier=100,
        currency="USD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=Decimal("0.3333333333"),
    )
    assert Decimal(open_2b.raw_payload["cash_conversions"]["option_trade_cash_gross"]["amount_cny"]) == Decimal("100")
    close_2b_1 = _make_event(
        "close-2b-1",
        "close",
        "2026-12-10T00:00:00+08:00",
        target_lot_id="lot-2b",
        symbol="NVDA",
        contracts=1,
        price=0,
        strike=100,
        multiplier=100,
        currency="USD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=Decimal("0.3333333333"),
    )
    close_2b_2 = _make_event(
        "close-2b-2",
        "close",
        "2026-12-20T00:00:00+08:00",
        target_lot_id="lot-2b",
        symbol="NVDA",
        contracts=1,
        price=0,
        strike=100,
        multiplier=100,
        currency="USD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=Decimal("0.3333333333"),
    )
    path_2b, repo_2b = _write_repo(tmp_path, [open_2b, close_2b_1, close_2b_2], name="case2b.sqlite3")

    # Observe after slice 1 (2026-12-15): slice 1 realized = 33.333333, remaining = 66.666667.
    res_2b_t1, _, _ = _run_tool(
        path_2b,
        repo_2b,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-15",
            "observation_date": "2026-12-15",
        },
    )
    assert res_2b_t1["cohort_income"]["realized_net_income"]["cny_total"]["amount"] == pytest.approx(33.333333, abs=1e-9)
    assert res_2b_t1["cohort_income"]["remaining_net_cashflow"]["cny_total"]["amount"] == pytest.approx(66.666667, abs=1e-9)

    # Observe after slice 2 (2026-12-31): slice 1=33.333333, slice 2=33.333334 -> realized=66.666667, remaining=33.333333!
    res_2b_t2, _, _ = _run_tool(
        path_2b,
        repo_2b,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
            "include_rows": True,
        },
    )
    assert res_2b_t2["cohort_income"]["realized_net_income"]["cny_total"]["amount"] == pytest.approx(66.666667, abs=1e-9)
    assert res_2b_t2["cohort_income"]["remaining_net_cashflow"]["cny_total"]["amount"] == pytest.approx(33.333333, abs=1e-9)
    assert res_2b_t2["cohort_cashflow"]["cumulative_net_cashflow"]["cny_total"]["amount"] == 100.0
    # Verify exact per-slice deltas directly via domain _build_cny_context / rows conservation:
    delta1 = Decimal(str(res_2b_t1["cohort_income"]["realized_net_income"]["cny_total"]["amount"]))
    delta2 = Decimal(str(res_2b_t2["cohort_income"]["realized_net_income"]["cny_total"]["amount"])) - delta1
    delta3 = Decimal(str(res_2b_t2["cohort_income"]["remaining_net_cashflow"]["cny_total"]["amount"]))
    assert [delta1, delta2, delta3] == [Decimal("33.333333"), Decimal("33.333334"), Decimal("33.333333")]

    # Case 2C: Missing closing FX preserves native HKD & opening CNY cash + capital!
    close_2c_no_fx = _make_event(
        "close-2a",
        "close",
        "2027-01-01T00:00:00+08:00",
        target_lot_id="lot-2a",
        contracts=1,
        price=3,
        strike=100,
        multiplier=100,
        currency="HKD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=None,
    )
    path_2c, repo_2c = _write_repo(tmp_path, [open_2a, close_2c_no_fx], name="case2c.sqlite3")
    res_2c, _, _ = _run_tool(
        path_2c,
        repo_2c,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2027-01-31",
        },
    )
    assert res_2c["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] == 700.0
    assert res_2c["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["status"] == "observed"
    assert res_2c["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["amount"] == 900.0
    assert res_2c["cohort_cashflow"]["opening_net_cashflow"]["cny_total"]["amount"] == 900.0
    assert res_2c["capital_efficiency"]["cny_total"]["capital_days"] == 279000.0
    assert res_2c["capital_efficiency"]["cny_total"]["average_occupied_capital"] == 9000.0
    assert res_2c["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["amount"] is None
    assert "cash_conversion_missing" in res_2c["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["missing"]
    assert res_2c["cohort_income"]["final_net_income"]["cny_total"]["amount"] is None
    assert res_2c["capital_efficiency"]["cny_total"]["final_return"] is None

    # Case 2D: Multi-currency HKD + USD CNY-weighted return merge.
    open_usd = _make_event(
        "open-usd",
        "open",
        "2026-12-01T00:00:00+08:00",
        lot_id="lot-usd",
        symbol="NVDA",
        contracts=1,
        price=10,
        strike=100,
        multiplier=100,
        currency="USD",
        expiration_ymd="2027-02-19",
        fee=0,
        fx_rate=7.20,
    )
    expire_usd = _make_event(
        "expire-usd",
        "expire_close",
        "2027-02-20T00:00:00+08:00",
        target_lot_id="lot-usd",
        symbol="NVDA",
        contracts=1,
        price=0,
        strike=100,
        multiplier=100,
        currency="USD",
        expiration_ymd="2027-02-19",
        fee=0,
        close_type="expire_close",
        fx_rate=7.20,
    )
    path_2d, repo_2d = _write_repo(tmp_path, [open_2a, close_2a, open_usd, expire_usd], name="case2d.sqlite3")
    res_2d, _, _ = _run_tool(
        path_2d,
        repo_2d,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2027-02-28",
        },
    )
    assert res_2d["cohort_income"]["final_net_income"]["cny_total"]["amount"] == 7860.0
    cap_2d = res_2d["capital_efficiency"]["cny_total"]
    assert cap_2d["capital_days"] == 6111000.0
    assert cap_2d["final_statistic_days"] == 81.0
    assert cap_2d["final_average_occupied_capital"] == pytest.approx(75444.444444, abs=1e-6)
    assert cap_2d["final_return"] == pytest.approx(0.104182621502, abs=1e-12)
    assert cap_2d["final_annualized_return"] == pytest.approx(0.469464899362, abs=1e-12)


# ---------------------------------------------------------------------------
# Group 5: Accounting conservation, roll, assignment, physical settlement & unresolved expiry
# ---------------------------------------------------------------------------


def test_accounting_conservation_roll_assignment_physical_settlement_and_unresolved_expiry(tmp_path):
    # 1. Partial close splitting & opening-fee remainder conservation (fee=10 across 3 contracts).
    open_fee = _make_event(
        "open-fee",
        "open",
        "2026-12-01T10:00:00+08:00",
        lot_id="lot-fee",
        contracts=3,
        price=10,
        fee=10,
        expiration_ymd="2027-02-19",
        fx_rate=0.90,
    )
    close_fee_1 = _make_event(
        "close-fee-1",
        "close",
        "2026-12-10T10:00:00+08:00",
        target_lot_id="lot-fee",
        contracts=1,
        price=2,
        fee=3,
        expiration_ymd="2027-02-19",
        fx_rate=0.90,
    )
    close_fee_2 = _make_event(
        "close-fee-2",
        "close",
        "2026-12-20T10:00:00+08:00",
        target_lot_id="lot-fee",
        contracts=1,
        price=2,
        fee=3,
        expiration_ymd="2027-02-19",
        fx_rate=0.90,
    )
    path_f, repo_f = _write_repo(tmp_path, [open_fee, close_fee_1, close_fee_2], name="fee_cons.sqlite3")
    res_f, _, _ = _run_tool(
        path_f,
        repo_f,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
        },
    )
    cf = res_f["cohort_cashflow"]
    inc = res_f["cohort_income"]
    assert cf["opening_gross_cashflow"]["by_currency"]["HKD"]["amount"] == 3000.0
    assert cf["opening_fees"]["by_currency"]["HKD"]["amount"] == -10.0
    assert cf["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] == 2990.0
    assert cf["subsequent_gross_cashflow"]["by_currency"]["HKD"]["amount"] == -400.0
    assert cf["subsequent_fees"]["by_currency"]["HKD"]["amount"] == -6.0
    assert cf["subsequent_net_cashflow"]["by_currency"]["HKD"]["amount"] == -406.0
    assert cf["cumulative_net_cashflow"]["by_currency"]["HKD"]["amount"] == 2584.0
    # Conservation identity: cumulative == realized + remaining
    assert pytest.approx(
        inc["realized_net_income"]["by_currency"]["HKD"]["amount"]
        + inc["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"],
        abs=1e-6,
    ) == 2584.0

    # 2. Roll: old leg opened Dec, closed Jan; new leg opened Jan -> Dec cohort gets ONLY old leg close cost,
    #    Jan cohort gets ONLY new leg open.
    roll_old_open = _make_event("roll-o1", "open", "2026-12-05T10:00:00+08:00", lot_id="lot-r1", price=10, fee=0)
    roll_old_close = _make_event("roll-c1", "close", "2027-01-10T10:00:00+08:00", target_lot_id="lot-r1", price=4, fee=0)
    roll_new_open = _make_event(
        "roll-o2", "open", "2027-01-10T10:01:00+08:00", lot_id="lot-r2", price=12, expiration_ymd="2027-03-19", fee=0
    )
    path_r, repo_r = _write_repo(tmp_path, [roll_old_open, roll_old_close, roll_new_open], name="roll.sqlite3")
    dec_roll, _, _ = _run_tool(
        path_r,
        repo_r,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2027-01-31"},
    )
    jan_roll, _, _ = _run_tool(
        path_r,
        repo_r,
        {"basis": "opening_cohort", "opening_start": "2027-01-01", "opening_end": "2027-01-31", "observation_date": "2027-01-31"},
    )
    assert dec_roll["lifecycle"]["opened_lots"] == 1
    assert dec_roll["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] == 600.0
    assert jan_roll["lifecycle"]["opened_lots"] == 1
    assert jan_roll["cohort_cashflow"]["opening_gross_cashflow"]["by_currency"]["HKD"]["amount"] == 1200.0

    # 3. Non-zero physical settlement fails closed (physical_settlement_option_cash_invalid).
    open_phys = _make_event(
        "open-phys", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-phys", price=10, expiration_ymd="2026-12-18", fee=0
    )
    bad_assign = _make_event(
        "assign-nonzero",
        "assignment",
        "2026-12-18T16:00:00+08:00",
        target_lot_id="lot-phys",
        price=1.5,
        expiration_ymd="2026-12-18",
        fee=0,
        close_type="assignment",
    )
    path_p, repo_p = _write_repo(tmp_path, [open_phys, bad_assign], name="phys.sqlite3")
    res_p, _, _ = _run_tool(
        path_p,
        repo_p,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"},
    )
    assert res_p["quality"]["status"] == "incomplete"
    assert "physical_settlement_option_cash_invalid" in res_p["quality"]["missing"]
    assert res_p["cohort_cashflow"]["subsequent_gross_cashflow"]["by_currency"]["HKD"]["amount"] is None

    # 4. Unresolved after expiry fails closed without synthesizing expiry or projecting capital past expiry.
    open_unres = _make_event(
        "open-unres", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-unres", price=10, expiration_ymd="2026-12-18", fee=0
    )
    path_u, repo_u = _write_repo(tmp_path, [open_unres], name="unres.sqlite3")
    res_u, _, _ = _run_tool(
        path_u,
        repo_u,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"},
    )
    assert res_u["lifecycle"]["lifecycle_status"] == "open"
    assert res_u["cohort_income"]["final_net_income"] is None
    assert res_u["quality"]["status"] == "incomplete"
    assert "terminal_evidence_missing" in res_u["quality"]["missing"]
    assert res_u["capital_efficiency"]["by_currency"]["HKD"]["remaining_capital_days"] is None
    assert res_u["capital_efficiency"]["by_currency"]["HKD"]["capital_days"] is None


# ---------------------------------------------------------------------------
# Group 6: Coverage & time boundary cases + 4-tier coverage_cutoff_status priority
# ---------------------------------------------------------------------------


def test_five_coverage_and_time_boundaries_with_four_tier_status_priority(tmp_path):
    # 1. Empty ledger
    path_empty, repo_empty = _write_repo(tmp_path, [], name="empty.sqlite3")
    with pytest.raises(PerformanceQueryError) as exc_empty:
        _run_tool(
            path_empty,
            repo_empty,
            {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31"},
        )
    assert exc_empty.value.code == "INPUT_ERROR"

    res_empty, _, _ = _run_tool(
        path_empty,
        repo_empty,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
        },
    )
    assert res_empty["lifecycle"]["lifecycle_status"] == "empty"
    assert res_empty["metadata"]["data_as_of"] is None
    assert res_empty["metadata"]["coverage_cutoff_status"] == "no_events_in_scope"

    # 2. Quiet month (latest event 2026-11-15, querying Dec 2026)
    nov_event = _make_event("open-nov", "open", "2026-11-15T10:00:00+08:00", lot_id="lot-nov", fee=0)
    path_q, repo_q = _write_repo(tmp_path, [nov_event], name="quiet.sqlite3")
    # Omitted observation_date -> actionable INPUT_ERROR (never silently advances to opening_end!)
    with pytest.raises(PerformanceQueryError) as exc_quiet:
        _run_tool(
            path_q,
            repo_q,
            {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31"},
        )
    assert exc_quiet.value.code == "INPUT_ERROR"

    # Explicit observation_date=2026-12-31 -> empty cohort + observation_after_latest_event
    res_quiet, _, _ = _run_tool(
        path_q,
        repo_q,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
        },
    )
    assert res_quiet["lifecycle"]["lifecycle_status"] == "empty"
    assert res_quiet["metadata"]["coverage_cutoff_status"] == "observation_after_latest_event"

    # 3. Future dates (relative to _REPORT_NOW_MS = 2027-04-05) -> INPUT_ERROR
    for bad_future in (
        {"basis": "opening_cohort", "opening_start": "2027-04-01", "opening_end": "2027-04-10", "observation_date": "2027-04-10"},
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2027-04-06"},
    ):
        with pytest.raises(PerformanceQueryError) as exc_fut:
            _run_tool(path_q, repo_q, bad_future)
        assert exc_fut.value.code == "INPUT_ERROR"

    # 4. Cross-account isolation & multi-account status priority:
    #    account A latest 2026-12-20, account B latest 2026-12-10
    ev_a = _make_event("open-a", "open", "2026-12-20T10:00:00+08:00", account="acc_a", lot_id="lot-a", fee=0)
    ev_b = _make_event("open-b", "open", "2026-12-10T10:00:00+08:00", account="acc_b", lot_id="lot-b", fee=0)
    path_m, repo_m = _write_repo(tmp_path, [ev_a, ev_b], name="multi.sqlite3")

    # Single account B omitted observation_date -> 2026-12-10 (isolated from A's 2026-12-20!)
    res_b, _, _ = _run_tool(
        path_m,
        repo_m,
        {"basis": "opening_cohort", "account": "acc_b", "opening_start": "2026-12-01", "opening_end": "2026-12-10"},
        accounts=["acc_a", "acc_b"],
    )
    assert res_b["metadata"]["accounts"] == ["acc_b"]
    assert res_b["metadata"]["observation_date"] == "2026-12-10"
    assert res_b["metadata"]["coverage_cutoff_status"] == "unproven_from_events_only"

    # Multi-account divergent dates at observation_date=2026-12-20 -> account_event_dates_divergent
    res_div, _, _ = _run_tool(
        path_m,
        repo_m,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-20", "observation_date": "2026-12-20"},
        accounts=["acc_a", "acc_b"],
    )
    assert res_div["metadata"]["accounts"] == ["acc_a", "acc_b"]
    assert res_div["metadata"]["account_latest_event_dates"] == {"acc_a": "2026-12-20", "acc_b": "2026-12-10"}
    assert res_div["metadata"]["coverage_cutoff_status"] == "account_event_dates_divergent"

    # Multi-account with observation_date=2026-12-31 (> both accounts) -> observation_after_latest_event beats divergent!
    res_after, _, _ = _run_tool(
        path_m,
        repo_m,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-20", "observation_date": "2026-12-31"},
        accounts=["acc_a", "acc_b"],
    )
    assert res_after["metadata"]["coverage_cutoff_status"] == "observation_after_latest_event"

    # Multi-account aligned dates (add event for acc_b on 2026-12-20) -> unproven_from_events_only
    repo_m.upsert_trade_event(
        _make_event("open-b2", "open", "2026-12-20T11:00:00+08:00", account="acc_b", lot_id="lot-b2", fee=0)
    )
    res_aligned, _, _ = _run_tool(
        path_m,
        repo_m,
        {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-20", "observation_date": "2026-12-20"},
        accounts=["acc_a", "acc_b"],
    )
    assert res_aligned["metadata"]["coverage_cutoff_status"] == "unproven_from_events_only"


# ---------------------------------------------------------------------------
# Group 7: Trade Quality matrix (03), Section 7 research fields & Bot renderer
# ---------------------------------------------------------------------------


def test_trade_quality_edge_cases_mixed_completeness_buy_sell_research_and_bot_renderer(tmp_path):
    # 1. All-loss multi-contract trade (contracts=3, net loss = -300 -> per-contract max_loss = 100):
    #    payoff_ratio=None (no_winning_contracts), profit_factor=0.0!
    ev_all_loss = [
        _make_event("o-loss", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-loss", contracts=3, price=1, fee=0),
        _make_event("c-loss", "close", "2026-12-10T10:00:00+08:00", target_lot_id="lot-loss", contracts=3, price=2, fee=0),
    ]
    p_l, r_l = _write_repo(tmp_path, ev_all_loss, name="all_loss.sqlite3")
    res_l, _, _ = _run_tool(
        p_l, r_l, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    tq_l = res_l["trade_quality"]["sell"]
    assert tq_l["winning_contracts"] == 0
    assert tq_l["losing_contracts"] == 3
    assert tq_l["win_rate"] == 0.0
    hkd_l = tq_l["by_currency"]["HKD"]
    assert hkd_l["payoff_ratio"] is None
    assert hkd_l["payoff_ratio_reason"] == "no_winning_contracts"
    assert hkd_l["profit_factor"] == 0.0
    assert hkd_l["profit_factor_reason"] is None
    assert hkd_l["max_loss_per_contract"] == 100.0
    assert hkd_l["avg_loss_per_contract"] == 100.0
    assert hkd_l["expectancy_per_contract"] == -100.0
    assert tq_l["cny_total"]["payoff_ratio"] is None
    assert tq_l["cny_total"]["payoff_ratio_reason"] == "no_winning_contracts"
    assert tq_l["cny_total"]["profit_factor"] == 0.0

    # 2. All-breakeven trade: payoff_ratio=None (no_winning_or_losing_contracts), profit_factor=None (no_losing_contracts).
    ev_be = [
        _make_event("o-be", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-be", contracts=2, price=2, fee=0),
        _make_event("c-be", "close", "2026-12-10T10:00:00+08:00", target_lot_id="lot-be", contracts=2, price=2, fee=0),
    ]
    p_be, r_be = _write_repo(tmp_path, ev_be, name="all_be.sqlite3")
    res_be, _, _ = _run_tool(
        p_be, r_be, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    tq_be = res_be["trade_quality"]["sell"]
    assert tq_be["breakeven_contracts"] == 2
    assert tq_be["win_rate"] == 0.0
    hkd_be = tq_be["by_currency"]["HKD"]
    assert hkd_be["payoff_ratio"] is None
    assert hkd_be["payoff_ratio_reason"] == "no_winning_or_losing_contracts"
    assert hkd_be["profit_factor"] is None
    assert hkd_be["profit_factor_reason"] == "no_losing_contracts"

    # 3. Buy vs Sell separation: buy exercise -> excluded_exercised_contracts, buy assignment rates -> None/not_applicable.
    ev_buy_sell = [
        # Sell Put winning (expiry)
        _make_event("o-sp", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-sp", option_type="put", position_side="short", price=5, expiration_ymd="2026-12-18", fee=0),
        _make_event("e-sp", "expire_close", "2026-12-19T00:00:00+08:00", target_lot_id="lot-sp", option_type="put", position_side="short", price=0, expiration_ymd="2026-12-18", fee=0, close_type="expire_close"),
        # Buy Call exercised (excluded from buy PnL win/loss because exercise transitions to stock)
        _make_event("o-bc", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-bc", symbol="09988", option_type="call", position_side="long", price=3, expiration_ymd="2026-12-18", fee=0),
        _make_event("x-bc", "exercise", "2026-12-18T16:00:00+08:00", target_lot_id="lot-bc", symbol="09988", option_type="call", position_side="long", price=0, expiration_ymd="2026-12-18", fee=0, close_type="exercise"),
    ]
    p_bs, r_bs = _write_repo(tmp_path, ev_buy_sell, name="buy_sell.sqlite3")
    res_bs, _, _ = _run_tool(
        p_bs, r_bs, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31", "include_rows": True}
    )
    assert res_bs["trade_quality"]["sell"]["winning_contracts"] == 1
    assert res_bs["trade_quality"]["sell"]["win_rate"] == 1.0
    assert res_bs["trade_quality"]["sell"]["by_currency"]["HKD"]["payoff_ratio_reason"] == "no_losing_contracts"
    assert res_bs["trade_quality"]["buy"]["excluded_exercised_contracts"] == 1
    assert res_bs["trade_quality"]["buy"]["winning_contracts"] == 0
    assert res_bs["trade_quality"]["buy"]["put_assignment_rate"] is None
    assert res_bs["trade_quality"]["buy"]["call_assignment_rate"] is None
    assert res_bs["trade_quality"]["buy"]["status"] == "not_applicable"

    # Section 7 reserved research fields: opening_dte is derived from persisted open+expiration (17 days);
    # the other 9 fields are null without persisted opening evidence and never degrade quality.
    row0 = res_bs["rows"][0]
    assert row0["opening_dte"] == 17
    for field in (
        "recommendation_id",
        "policy_version",
        "policy_hash",
        "opening_delta",
        "opening_iv",
        "opening_rv",
        "opening_iv_minus_rv",
        "opening_spread_ratio",
        "attribution_status",
    ):
        assert field in row0
        assert row0[field] is None
    assert res_bs["quality"]["status"] == "observed"

    # 4. Same-currency same-side mixed completeness (1 complete winner + 1 missing close fee + 1 cause_pending):
    #    - lifecycle rates remain observed (for non-cause_pending; cause_pending marks lifecycle_status=incomplete)
    #    - subsequent_gross_cashflow.cny_total remains observed even when close fee is missing!
    #    - PnL quality reports complete sample + excluded_incomplete_contracts + status="incomplete", NEVER claims "no_losing_contracts"!
    ev_mix = [
        # Complete winner
        _make_event("o-m1", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-m1", price=10, fee=0),
        _make_event("c-m1", "close", "2026-12-10T10:00:00+08:00", target_lot_id="lot-m1", price=2, fee=0),
        # Missing closing fee (gross cash & FX complete!)
        _make_event("o-m2", "open", "2026-12-01T11:00:00+08:00", lot_id="lot-m2", symbol="09988", price=10, fee=0),
        _make_event("c-m2", "close", "2026-12-10T11:00:00+08:00", target_lot_id="lot-m2", symbol="09988", price=3, fee=None),
    ]
    p_mix, r_mix = _write_repo(tmp_path, ev_mix, name="mixed_fee.sqlite3")
    res_mix, _, _ = _run_tool(
        p_mix, r_mix, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    # Gross cash CNY is STILL observed (missing close fee must NOT pollute gross cash)!
    assert res_mix["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["status"] == "observed"
    assert res_mix["cohort_cashflow"]["subsequent_gross_cashflow"]["cny_total"]["amount"] == -450.0
    assert res_mix["cohort_cashflow"]["subsequent_fees"]["by_currency"]["HKD"]["status"] == "incomplete"
    tq_mix = res_mix["trade_quality"]["sell"]
    assert tq_mix["lifecycle_status_quality"] == "observed"
    assert tq_mix["early_close_rate"] == 1.0
    assert tq_mix["winning_contracts"] == 1
    assert tq_mix["excluded_incomplete_contracts"] == 1
    assert tq_mix["status"] == "incomplete"
    assert tq_mix["by_currency"]["HKD"]["payoff_ratio_reason"] != "no_losing_contracts"
    assert tq_mix["by_currency"]["HKD"]["profit_factor_reason"] != "no_losing_contracts"

    # Add a cause_pending close -> lifecycle_status_quality becomes incomplete while complete PnL sample stays visible.
    r_mix.upsert_trade_event(_make_event("o-m3", "open", "2026-12-01T12:00:00+08:00", lot_id="lot-m3", symbol="01810", price=5, fee=0))
    r_mix.upsert_trade_event(
        _make_event(
            "c-m3",
            "close",
            "2026-12-10T12:00:00+08:00",
            target_lot_id="lot-m3",
            symbol="01810",
            price=0,
            fee=0,
            close_type="cause_pending",
        )
    )
    res_mix2, _, _ = _run_tool(
        p_mix, r_mix, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    assert res_mix2["trade_quality"]["sell"]["lifecycle_status_quality"] == "incomplete"
    assert "close_reason_pending" in res_mix2["trade_quality"]["sell"]["lifecycle_missing"]

    # 5. Bot v5 renderer includes Section 8 mandatory disclosures without unapproved advisory copy.
    rendered = bot_renderer._render_option_performance(res_bs)
    assert "开仓批次绩效" in rendered
    assert "2026-12-01 至 2026-12-31" in rendered
    assert "2026-12-31" in rendered
    assert "lx" in rendered
    assert "不含接股本金、股票卖出款、股息及接股后股票损益" in rendered


# ---------------------------------------------------------------------------
# Code Review R1 (ny2g9u90sfdcwk9w8on10iad) Regressions: Findings 1, 2, 3, 4, 5, 6, 8
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("future_account", ["lx", "sy"])
def test_future_duplicate_lot_id_open_does_not_pollute_historical_query(tmp_path, future_account):
    """Finding 1: future open colliding on lot_id must not overwrite historical open timestamp."""
    dec_open = _make_event(
        "open-dec-same",
        "open",
        "2026-12-01T10:00:00+08:00",
        account="lx",
        lot_id="same",
        contracts=1,
        price=10,
        fee=0,
        strategy="csp",
    )
    jan_collide = _make_event(
        "open-jan-collide",
        "open",
        "2027-01-10T10:00:00+08:00",
        account=future_account,
        lot_id="same",
        contracts=1,
        price=12,
        fee=0,
        strategy="csp",
    )
    p1, r1 = _write_repo(tmp_path, [dec_open], name=f"f1_before_{future_account}.sqlite3")
    p2, r2 = _write_repo(tmp_path, [dec_open, jan_collide], name=f"f1_after_{future_account}.sqlite3")

    q_dec = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2026-12-31",
    }
    before, _, _ = _run_tool(p1, r1, q_dec, accounts=["lx", "sy"])
    after, _, _ = _run_tool(p2, r2, q_dec, accounts=["lx", "sy"])

    assert before["lifecycle"]["opened_contracts"] == 1
    assert before["cohort_income"]["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1000.0
    assert before["metadata"]["data_as_of"] is not None
    for key in ("lifecycle", "cohort_cashflow", "cohort_income", "trade_quality", "capital_efficiency"):
        assert after[key] == before[key]
    assert after["metadata"]["data_as_of"] == before["metadata"]["data_as_of"]
    assert after["quality"]["diagnostics"] == before["quality"]["diagnostics"] == []

    # When both colliding opens fall inside observation_date, duplicate_lot_id conflict MUST surface!
    q_jan = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
    }
    with pytest.raises(PerformanceQueryError) as exc_dup:
        _run_tool(p2, r2, q_jan, accounts=["lx", "sy"])
    assert exc_dup.value.code == "READ_ERROR"


def test_out_of_filter_and_cross_currency_diagnostics_isolated_and_root_matches_groups(tmp_path):
    """Finding 2: targetable diagnostics on filtered-out lots or other currencies never pollute clean scope."""
    nvda_open = _make_event(
        "o-nvda",
        "open",
        "2026-12-01T10:00:00+08:00",
        lot_id="lot-nvda",
        symbol="NVDA",
        option_type="put",
        position_side="short",
        currency="USD",
        price=10,
        fee=0,
        strategy="csp",
        fx_rate=7.0,
    )
    tsla_open = _make_event(
        "o-tsla",
        "open",
        "2026-12-01T11:00:00+08:00",
        lot_id="lot-tsla",
        symbol="TSLA",
        option_type="call",
        position_side="short",
        currency="USD",
        price=10,
        fee=0,
        strategy="cc",
        fx_rate=7.0,
    )
    # Close TSLA with HKD event -> target_economic_units_mismatch (currency_conflict) on lot-tsla.
    tsla_bad_close = _make_event(
        "c-tsla-hkd",
        "close",
        "2026-12-15T10:00:00+08:00",
        target_lot_id="lot-tsla",
        symbol="TSLA",
        option_type="call",
        position_side="short",
        currency="HKD",
        price=3,
        fee=0,
        fx_rate=0.90,
    )
    path, repo = _write_repo(tmp_path, [nvda_open, tsla_open, tsla_bad_close], name="f2_iso.sqlite3")

    # 1. Filter by symbol=NVDA: root & NVDA group BOTH observed 1000 / 7000, zero TSLA diagnostics!
    for filt in (
        {"symbol": "NVDA", "group_by": ["symbol"]},
        {"leg_type": "sell_put", "group_by": ["leg_type"]},
        {"strategy": "csp", "group_by": ["strategy"]},
    ):
        res, _, _ = _run_tool(
            path,
            repo,
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-31",
                "observation_date": "2026-12-31",
                **filt,
            },
        )
        assert res["quality"]["status"] == "observed"
        assert res["quality"]["diagnostics"] == []
        assert res["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["USD"]["amount"] == 1000.0
        assert res["cohort_cashflow"]["opening_net_cashflow"]["cny_total"]["amount"] == 7000.0
        assert len(res["groups"]) == 1
        assert res["groups"][0]["cohort_cashflow"] == res["cohort_cashflow"]

    # 2. Multi-currency unfiltered isolation: USD NVDA clean + HKD 00700 currency_conflict!
    hk_open = _make_event(
        "o-hk",
        "open",
        "2026-12-01T12:00:00+08:00",
        lot_id="lot-hk",
        symbol="00700",
        option_type="put",
        position_side="short",
        currency="HKD",
        price=10,
        fee=0,
        strategy="csp",
        fx_rate=0.90,
    )
    hk_bad_close = _make_event(
        "c-hk-usd",
        "close",
        "2026-12-15T12:00:00+08:00",
        target_lot_id="lot-hk",
        symbol="00700",
        option_type="put",
        position_side="short",
        currency="USD",
        price=3,
        fee=0,
        fx_rate=7.0,
    )
    p_mc, r_mc = _write_repo(tmp_path, [nvda_open, hk_open, hk_bad_close], name="f2_mc.sqlite3")
    res_mc, _, _ = _run_tool(
        p_mc,
        r_mc,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
            "group_by": ["currency"],
        },
    )
    assert res_mc["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["USD"] == {
        "amount": 1000.0,
        "status": "observed",
        "missing": [],
    }
    assert res_mc["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] is None
    assert "currency_conflict" in res_mc["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["missing"]
    assert res_mc["cohort_cashflow"]["opening_net_cashflow"]["cny_total"]["amount"] is None
    by_grp = {g["key"]["currency"]: g for g in res_mc["groups"]}
    assert by_grp["USD"]["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["USD"]["amount"] == 1000.0
    assert by_grp["USD"]["quality"]["status"] == "observed"
    assert by_grp["HKD"]["quality"]["status"] == "incomplete"


def test_conflicting_terminal_causes_fail_closed_both_sides_and_allow_valid_aliases(tmp_path):
    """Finding 3: side/event_type/close_type conflicts emit terminal_evidence_conflict and block false wins."""
    # Case A: Short Put closed with sell_to_close (direction conflict!).
    o_short = _make_event("o-s1", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-s1", price=10, fee=0)
    c_wrong_dir = _make_event(
        "c-s1", "close", "2026-12-15T10:00:00+08:00", target_lot_id="lot-s1", price=3, fee=0, close_type="sell_to_close"
    )
    p1, r1 = _write_repo(tmp_path, [o_short, c_wrong_dir], name="f3_s1.sqlite3")
    d1, _, _ = _run_tool(
        p1, r1, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    # Provable cash stays observed; final income & quality fail closed!
    assert d1["cohort_cashflow"]["cumulative_net_cashflow"]["by_currency"]["HKD"]["amount"] == 700.0
    assert d1["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == 700.0
    assert d1["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] is None
    assert "terminal_evidence_conflict" in d1["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["missing"]
    assert d1["lifecycle"]["closed_contracts"] == 0
    assert d1["trade_quality"]["sell"]["winning_contracts"] == 0
    assert d1["trade_quality"]["sell"]["win_rate"] is None
    assert d1["trade_quality"]["sell"]["early_close_rate"] is None
    assert d1["trade_quality"]["sell"]["excluded_incomplete_contracts"] == 1
    assert "terminal_evidence_conflict" in d1["trade_quality"]["sell"]["missing"]

    # Case B: Short Put assignment event carrying conflicting close_type=expire_close.
    o_s2 = _make_event("o-s2", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-s2", price=10, expiration_ymd="2026-12-18", fee=0)
    a_conflict = _make_event(
        "a-s2", "assignment", "2026-12-18T16:00:00+08:00", target_lot_id="lot-s2", price=0, expiration_ymd="2026-12-18", fee=0, close_type="expire_close"
    )
    p2, r2 = _write_repo(tmp_path, [o_s2, a_conflict], name="f3_s2.sqlite3")
    d2, _, _ = _run_tool(
        p2, r2, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    assert d2["lifecycle"]["expired_contracts"] == 0
    assert d2["lifecycle"]["assigned_contracts"] == 0
    assert d2["trade_quality"]["sell"]["put_assignment_rate"] is None
    assert d2["trade_quality"]["sell"]["expiry_rate"] is None
    assert "terminal_evidence_conflict" in d2["quality"]["missing"]

    # Case C: Short Put with close_type=exercise (invalid for short!).
    o_s3 = _make_event("o-s3", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-s3", price=10, fee=0)
    c_short_ex = _make_event(
        "c-s3", "close", "2026-12-15T10:00:00+08:00", target_lot_id="lot-s3", price=0, fee=0, close_type="exercise"
    )
    p3, r3 = _write_repo(tmp_path, [o_s3, c_short_ex], name="f3_s3.sqlite3")
    d3, _, _ = _run_tool(
        p3, r3, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    assert d3["lifecycle"]["exercised_contracts"] == 0
    assert d3["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] is None
    assert "terminal_evidence_conflict" in d3["trade_quality"]["sell"]["missing"]

    # Case D: Long Call with buy_to_close or assignment (invalid for long!).
    o_l1 = _make_event("o-l1", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-l1", option_type="call", position_side="long", price=5, fee=0)
    c_l1 = _make_event("c-l1", "close", "2026-12-15T10:00:00+08:00", target_lot_id="lot-l1", option_type="call", position_side="long", price=8, fee=0, close_type="buy_to_close")
    p4, r4 = _write_repo(tmp_path, [o_l1, c_l1], name="f3_l1.sqlite3")
    d4, _, _ = _run_tool(
        p4, r4, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    assert d4["lifecycle"]["closed_contracts"] == 0
    assert d4["trade_quality"]["buy"]["win_rate"] is None
    assert "terminal_evidence_conflict" in d4["trade_quality"]["buy"]["missing"]

    # Case E: Valid expiry aliases on both short and long remain observed!
    o_val_s = _make_event("o-vs", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-vs", price=5, expiration_ymd="2026-12-18", fee=0)
    e_val_s = _make_event("e-vs", "close", "2026-12-19T00:00:00+08:00", target_lot_id="lot-vs", price=0, expiration_ymd="2026-12-18", fee=0, close_type="expire_worthless")
    o_val_l = _make_event("o-vl", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-vl", symbol="09988", option_type="call", position_side="long", price=3, expiration_ymd="2026-12-18", fee=0)
    e_val_l = _make_event("e-vl", "expire_close", "2026-12-19T00:00:00+08:00", target_lot_id="lot-vl", symbol="09988", option_type="call", position_side="long", price=0, expiration_ymd="2026-12-18", fee=0, close_type="expired")
    p5, r5 = _write_repo(tmp_path, [o_val_s, e_val_s, o_val_l, e_val_l], name="f3_valid.sqlite3")
    d5, _, _ = _run_tool(
        p5, r5, {"basis": "opening_cohort", "opening_start": "2026-12-01", "opening_end": "2026-12-31", "observation_date": "2026-12-31"}
    )
    assert d5["lifecycle"]["expired_contracts"] == 2
    assert d5["trade_quality"]["sell"]["expiry_rate"] == 1.0
    assert d5["trade_quality"]["sell"]["win_rate"] == 1.0
    assert d5["trade_quality"]["buy"]["expiry_rate"] == 1.0
    assert d5["trade_quality"]["buy"]["win_rate"] == 0.0
    assert d5["quality"]["status"] == "observed"


def test_normal_v5_summary_fits_6000_byte_budget_through_bot_normalizer_presentation_renderer_and_cli(tmp_path, monkeypatch):
    """Finding 4: normal Section 9 v5 summaries fit <=6000 bytes via Bot normalizer -> presentation -> renderer & CLI."""
    from src.interfaces.cli.main import parse_args

    path, repo = _write_repo(tmp_path, _section9_events(), name="f4_summary.sqlite3")
    monkeypatch.setattr(
        option_performance,
        "option_performance_report_tool",
        lambda req, **_kw: _run_tool(path, repo, req, report_now_ms=_REPORT_NOW_MS),
    )
    expected_progress = [
        ("2026-12-31", 0.0, 2000.0, None),
        ("2027-01-31", 700.0, 1000.0, None),
        ("2027-02-28", 1700.0, 0.0, 1700.0),
    ]
    for obs_date, exp_realized, exp_remaining, exp_final in expected_progress:
        raw_input = {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": obs_date,
        }
        bot_req = positions._normalize_option_performance_bot_input(raw_input)
        assert bot_req["view"] == "summary"
        presented, _w, _m = present_option_performance(
            bot_req,
            query=lambda req, now_ms=None: _run_tool(path, repo, req, report_now_ms=_REPORT_NOW_MS),
        )
        encoded_size = len(json.dumps(presented, ensure_ascii=False).encode("utf-8"))
        assert encoded_size <= 6000
        assert presented["schema_version"] == "option_performance.report.v5"
        assert presented["view"] == "summary"
        assert presented["metadata"]["opening_start"] == "2026-12-01"
        assert presented["metadata"]["observation_date"] == obs_date
        assert presented["metadata"]["accounts"] == ["lx"]
        assert presented["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == exp_realized
        assert presented["cohort_income"]["remaining_net_cashflow"]["by_currency"]["HKD"]["amount"] == exp_remaining
        if exp_final is None:
            assert presented["cohort_income"]["final_net_income"] is None
        else:
            assert presented["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] == exp_final
        # Bot renderer renders the presented summary cleanly with all Section 8 disclosures.
        rendered = bot_renderer._render_option_performance(presented)
        assert "开仓批次绩效" in rendered
        assert obs_date in rendered
        assert "lx" in rendered
        assert "不含接股本金、股票卖出款、股息及接股后股票损益" in rendered

        # Real CLI --view summary path also succeeds <= 6000 bytes across all 3 dates.
        cli_args = parse_args([
            "option-performance", "report", "--basis", "opening_cohort",
            "--opening-start", "2026-12-01", "--opening-end", "2026-12-31",
            "--observation-date", obs_date, "--view", "summary", "--json",
        ])
        cli_summary = option_performance.handle_option_performance_command(cli_args)
        assert len(json.dumps(cli_summary, ensure_ascii=False).encode("utf-8")) <= 6000
        assert cli_summary["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == exp_realized

        # Unpaged full report stays completely intact (not trimmed by summary tiering).
        full_data, _, _ = _run_tool(path, repo, raw_input)
        assert "view" not in full_data
        assert "summary_tier" not in full_data
        assert len(full_data["cohort_cashflow"]) == 7


@pytest.mark.parametrize("currency,fx_rate", [("CNY", None), ("HKD", 0.90)])
@pytest.mark.parametrize("position_side,option_type,sign", [("short", "put", 1), ("long", "call", -1)])
def test_native_currency_opening_gross_conserves_across_partial_closes(tmp_path, currency, fx_rate, position_side, option_type, sign):
    """Finding 5: native opening gross conserves across 0/1/2 partial closes and equals CNY identity."""
    open_ev = _make_event(
        "o-cons",
        "open",
        "2026-12-01T10:00:00+08:00",
        lot_id="lot-cons",
        contracts=2,
        price=Decimal("0.003333335"),
        multiplier=100,
        currency=currency,
        position_side=position_side,
        option_type=option_type,
        fee=0,
        fx_rate=fx_rate,
    )
    c1 = _make_event(
        "c-cons-1",
        "close",
        "2026-12-10T10:00:00+08:00",
        target_lot_id="lot-cons",
        contracts=1,
        price=0,
        multiplier=100,
        currency=currency,
        position_side=position_side,
        option_type=option_type,
        fee=0,
        fx_rate=fx_rate,
    )
    c2 = _make_event(
        "c-cons-2",
        "close",
        "2026-12-20T10:00:00+08:00",
        target_lot_id="lot-cons",
        contracts=1,
        price=0,
        multiplier=100,
        currency=currency,
        position_side=position_side,
        option_type=option_type,
        fee=0,
        fx_rate=fx_rate,
    )
    path, repo = _write_repo(tmp_path, [open_ev, c1, c2], name=f"f5_{currency}_{position_side}.sqlite3")
    expected_total = sign * Decimal("0.666667")

    for obs_date in ("2026-12-05", "2026-12-15", "2026-12-31"):
        res, _, _ = _run_tool(
            path,
            repo,
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-01",
                "observation_date": obs_date,
                "include_rows": True,
            },
        )
        native_gross = Decimal(str(res["cohort_cashflow"]["opening_gross_cashflow"]["by_currency"][currency]["amount"]))
        assert native_gross == expected_total
        rows_sum = sum(Decimal(str(r["opening_gross_cashflow"])) for r in res["rows"])
        assert rows_sum == expected_total
        realized = Decimal(str(res["cohort_income"]["realized_net_income"]["by_currency"][currency]["amount"]))
        remaining = Decimal(str(res["cohort_income"]["remaining_net_cashflow"]["by_currency"][currency]["amount"]))
        assert realized + remaining == expected_total
        if currency == "CNY":
            cny_gross = Decimal(str(res["cohort_cashflow"]["opening_gross_cashflow"]["cny_total"]["amount"]))
            assert cny_gross == native_gross == expected_total


def test_http_client_rejects_malformed_v5_required_fields_and_window_mismatch(tmp_path, monkeypatch):
    """Finding 6: _validate_v5_opening_cohort_page rejects missing required metadata/blocks and window drift."""
    path, repo = _write_repo(tmp_path, _section9_events(), name="f6_client.sqlite3")
    payload = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
    }
    valid_report, _, _ = _run_tool(path, repo, payload)
    # Valid canonical report passes validation.
    client._validate_business_page(valid_report, payload)

    # Mutations that MUST be rejected as service_protocol_invalid:
    from copy import deepcopy

    mutations = []
    for key in ("opening_start", "opening_end", "observation_date", "data_as_of", "timezone"):
        m = deepcopy(valid_report)
        del m["metadata"][key]
        mutations.append(m)
    m_empty_inc = deepcopy(valid_report)
    m_empty_inc["cohort_income"] = {}
    mutations.append(m_empty_inc)
    m_bad_win = deepcopy(valid_report)
    m_bad_win["metadata"]["observation_date"] = "2027-02-28"
    mutations.append(m_bad_win)
    m_bad_final = deepcopy(valid_report)
    m_bad_final["cohort_income"]["final_net_income"] = deepcopy(valid_report["cohort_income"]["realized_net_income"])
    mutations.append(m_bad_final)
    m_missing_cf = deepcopy(valid_report)
    del m_missing_cf["cohort_cashflow"]["opening_fees"]
    mutations.append(m_missing_cf)

    for bad_data in mutations:
        class _BadResp:
            code = 200

            def read(self, _limit=None, _payload=bad_data):
                return json.dumps(
                    {
                        "ok": True,
                        "schema_version": "option_performance.api.v1",
                        "data": _payload,
                        "warnings": [],
                        "meta": {},
                    }
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _BadOpener:
            def open(self, _req, timeout=0):  # noqa: ARG002
                return _BadResp()

        monkeypatch.setattr(client, "build_opener", lambda *a, **kw: _BadOpener())
        with pytest.raises(PerformanceQueryError) as exc_info:
            client.query_option_performance(payload, url="http://127.0.0.1:19999", token=_TOKEN)
        assert exc_info.value.code == "SERVICE_ERROR"
        assert "service_protocol_invalid" in exc_info.value.details.get("reason_codes", [])


def test_documented_tool_reference_cli_examples_parse_and_execute(tmp_path):
    """Finding 8: all v5 CLI examples in docs/TOOL_REFERENCE.md parse and execute cleanly; v4 default stays mtd."""
    from src.interfaces.cli.main import parse_args

    path, repo = _write_repo(tmp_path, _section9_events(), name="f8_cli.sqlite3")

    cli_examples = [
        (
            [
                "option-performance", "report", "--basis", "opening_cohort",
                "--opening-start", "2026-12-01", "--opening-end", "2026-12-31",
                "--observation-date", "2027-03-31", "--json",
            ],
            ("2026-12-01", "2026-12-31", "2027-03-31"),
        ),
        (
            [
                "option-performance", "report", "--basis", "opening_cohort",
                "--contract-version", "v5", "--period", "month", "--month", "2026-12",
                "--observation-date", "2027-03-31", "--group-by", "symbol", "--group-by", "strategy", "--json",
            ],
            ("2026-12-01", "2026-12-31", "2027-03-31"),
        ),
        (
            [
                "option-performance", "report", "--basis", "opening_cohort",
                "--contract-version", "v5", "--period", "year", "--year", "2026",
                "--observation-date", "2027-03-31", "--json",
            ],
            ("2026-01-01", "2026-12-31", "2027-03-31"),
        ),
    ]
    for argv, expected_dates in cli_examples:
        args = parse_args(argv)
        payload = option_performance._report_payload(args)
        data, _, _ = _run_tool(path, repo, payload)
        assert data["schema_version"] == "option_performance.report.v5"
        assert (
            data["metadata"]["opening_start"],
            data["metadata"]["opening_end"],
            data["metadata"]["observation_date"],
        ) == expected_dates

    # Verify v4 default period=mtd is completely unchanged.
    v4_args = parse_args(["option-performance", "report", "--basis", "opening_cohort", "--json"])
    v4_payload = option_performance._report_payload(v4_args)
    assert v4_payload["period"] == "mtd"
    assert "contract_version" not in v4_payload


def test_r2_f02_strategy_filter_group_and_account_isolation_on_wheel_currency_conflict(tmp_path):
    """R2 Finding 2: Wheel Put closing currency_conflict stays in strategy=wheel; CSP & other accounts stay clean."""
    open_csp = _make_event(
        "o-csp",
        "open",
        "2026-12-01T10:00:00+08:00",
        account="lx",
        lot_id="lot-csp",
        symbol="00700",
        strike=400,
        price=10,
        currency="HKD",
        fee=0,
        fx_rate=0.90,
    )
    open_wheel = _make_event(
        "o-wheel",
        "open",
        "2026-12-01T10:05:00+08:00",
        account="lx",
        lot_id="lot-wheel",
        symbol="00700",
        strike=390,
        price=10,
        currency="HKD",
        fee=0,
        fx_rate=0.90,
        extra_payload={
            "strategy": "wheel",
            "leg_role": "wheel_put",
            "source_wheel_branch_id": "branch",
        },
    )
    bad_wheel_close = _make_event(
        "c-wheel-usd",
        "close",
        "2026-12-15T10:00:00+08:00",
        account="lx",
        target_lot_id="lot-wheel",
        symbol="00700",
        strike=390,
        price=3,
        currency="USD",
        fee=0,
        fx_rate=7.0,
    )
    # Cross-account broken trade on sy to verify account=lx isolation too.
    open_sy_bad = _make_event(
        "o-sy",
        "open",
        "2026-12-02T10:00:00+08:00",
        account="sy",
        lot_id="lot-sy",
        symbol="00700",
        strike=410,
        price=10,
        currency="HKD",
        fee=0,
        fx_rate=0.90,
    )
    close_sy_bad = _make_event(
        "c-sy-usd",
        "close",
        "2026-12-16T10:00:00+08:00",
        account="sy",
        target_lot_id="lot-sy",
        symbol="00700",
        strike=410,
        price=2,
        currency="USD",
        fee=0,
        fx_rate=7.0,
    )
    path, repo = _write_repo(
        tmp_path,
        [open_csp, open_wheel, bad_wheel_close, open_sy_bad, close_sy_bad],
        name="r2_f02.sqlite3",
    )
    base_req = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2026-12-31",
    }

    wheel_only, _, _ = _run_tool(path, repo, {**base_req, "strategy": "wheel"}, accounts=["lx", "sy"])
    assert wheel_only["lifecycle"]["opened_contracts"] == 1
    assert wheel_only["lifecycle"]["lifecycle_status"] != "empty"
    assert wheel_only["quality"]["status"] == "incomplete"
    assert "currency_conflict" in wheel_only["quality"]["missing"]
    assert wheel_only["quality"]["diagnostics"]
    assert wheel_only["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] is None

    csp_only, _, _ = _run_tool(path, repo, {**base_req, "strategy": "csp"}, accounts=["lx", "sy"])
    assert csp_only["lifecycle"]["opened_contracts"] == 1
    assert csp_only["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1000.0
    assert csp_only["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["status"] == "observed"
    assert csp_only["cohort_cashflow"]["opening_net_cashflow"]["cny_total"]["amount"] == 900.0
    assert csp_only["quality"]["status"] == "observed"
    assert csp_only["quality"]["missing"] == []
    assert csp_only["quality"]["diagnostics"] == []
    assert csp_only["metadata"]["accounts"] == ["lx"]
    assert csp_only["scope"]["accounts"] == ["lx"]

    grouped, _, _ = _run_tool(path, repo, {**base_req, "group_by": ["strategy"]}, accounts=["lx", "sy"])
    groups_by_strategy = {g["key"]["strategy"]: g for g in grouped["groups"]}
    assert set(groups_by_strategy) == {"csp", "wheel"}
    assert groups_by_strategy["csp"]["lifecycle"]["opened_contracts"] == 1
    assert groups_by_strategy["csp"]["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] == 1000.0
    assert groups_by_strategy["csp"]["quality"]["status"] == "observed"
    assert groups_by_strategy["wheel"]["lifecycle"]["opened_contracts"] == 1
    assert groups_by_strategy["wheel"]["cohort_cashflow"]["opening_net_cashflow"]["by_currency"]["HKD"]["amount"] is None
    assert "currency_conflict" in groups_by_strategy["wheel"]["quality"]["missing"]


def test_r2_f03_conflicting_terminal_cause_does_not_regress_across_expiry_boundary(tmp_path):
    """R2 Finding 3: allocated close with conflicting cause stays terminated across pre-expiry, expiry day, and post-expiry."""
    # Short put with conflicting close_type=sell_to_close (14 days holding -> 100*100*14 = 140,000 capital_days)
    short_events = [
        _make_event(
            "o-s",
            "open",
            "2026-12-01T10:00:00+08:00",
            lot_id="lot-s",
            option_type="put",
            position_side="short",
            strike=100,
            multiplier=100,
            price=10,
            fee=0,
            expiration_ymd="2027-02-19",
        ),
        _make_event(
            "c-s",
            "close",
            "2026-12-15T10:00:00+08:00",
            target_lot_id="lot-s",
            option_type="put",
            position_side="short",
            strike=100,
            multiplier=100,
            price=3,
            fee=0,
            expiration_ymd="2027-02-19",
            close_type="sell_to_close",
        ),
    ]
    p_short, r_short = _write_repo(tmp_path, short_events, name="r2_f03_short.sqlite3")
    short_snapshots = []
    for obs_date in ("2027-02-18", "2027-02-19", "2027-02-20"):
        data, _, _ = _run_tool(
            p_short,
            r_short,
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-31",
                "observation_date": obs_date,
                "include_rows": True,
            },
        )
        assert data["rows"][0]["state"] == "terminated"
        assert data["lifecycle"]["lifecycle_status"] == "completed"
        assert data["lifecycle"]["completion_rate"] == 1.0
        assert data["lifecycle"]["terminated_contracts"] == 1
        assert data["lifecycle"]["remaining_contracts"] == 0
        assert data["lifecycle"]["closed_contracts"] == 0
        assert data["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == 700.0
        assert data["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["status"] == "observed"
        cap = data["capital_efficiency"]["by_currency"]["HKD"]
        assert cap["capital_days"] == 140000.0
        assert cap["realized_status"] == "observed"
        assert cap["realized_return"] is not None
        assert cap["final_status"] == "incomplete"
        assert cap["final_return"] is None
        assert "terminal_evidence_conflict" in cap["missing"]
        assert data["trade_quality"]["sell"]["win_rate"] is None
        assert "terminal_evidence_conflict" in data["trade_quality"]["sell"]["missing"]
        assert data["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] is None
        assert "terminal_evidence_conflict" in data["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["missing"]
        short_snapshots.append(
            (data["lifecycle"], data["cohort_cashflow"], data["cohort_income"], data["trade_quality"], data["capital_efficiency"], data["rows"])
        )
    assert short_snapshots[0] == short_snapshots[1] == short_snapshots[2]

    # Long call with conflicting close_type=buy_to_close (open -1000, close +300 => realized -700)
    long_events = [
        _make_event(
            "o-l",
            "open",
            "2026-12-01T10:00:00+08:00",
            lot_id="lot-l",
            option_type="call",
            position_side="long",
            strike=100,
            multiplier=100,
            price=10,
            fee=0,
            expiration_ymd="2027-02-19",
        ),
        _make_event(
            "c-l",
            "close",
            "2026-12-15T10:00:00+08:00",
            target_lot_id="lot-l",
            option_type="call",
            position_side="long",
            strike=100,
            multiplier=100,
            price=3,
            fee=0,
            expiration_ymd="2027-02-19",
            close_type="buy_to_close",
        ),
    ]
    p_long, r_long = _write_repo(tmp_path, long_events, name="r2_f03_long.sqlite3")
    long_snapshots = []
    for obs_date in ("2027-02-18", "2027-02-19", "2027-02-20"):
        data, _, _ = _run_tool(
            p_long,
            r_long,
            {
                "basis": "opening_cohort",
                "opening_start": "2026-12-01",
                "opening_end": "2026-12-31",
                "observation_date": obs_date,
                "include_rows": True,
            },
        )
        assert data["rows"][0]["state"] == "terminated"
        assert data["lifecycle"]["lifecycle_status"] == "completed"
        assert data["lifecycle"]["completion_rate"] == 1.0
        assert data["lifecycle"]["terminated_contracts"] == 1
        assert data["lifecycle"]["remaining_contracts"] == 0
        assert data["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"] == -700.0
        assert data["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["status"] == "observed"
        assert data["trade_quality"]["buy"]["win_rate"] is None
        assert "terminal_evidence_conflict" in data["trade_quality"]["buy"]["missing"]
        assert data["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["amount"] is None
        assert "terminal_evidence_conflict" in data["cohort_income"]["final_net_income"]["by_currency"]["HKD"]["missing"]
        long_snapshots.append(
            (data["lifecycle"], data["cohort_cashflow"], data["cohort_income"], data["trade_quality"], data["capital_efficiency"], data["rows"])
        )
    assert long_snapshots[0] == long_snapshots[1] == long_snapshots[2]

    # Negative control: genuinely unclosed residual share past expiry still becomes unresolved_after_expiry.
    residual_events = [
        _make_event(
            "o-res",
            "open",
            "2026-12-01T10:00:00+08:00",
            lot_id="lot-res",
            option_type="put",
            position_side="short",
            strike=100,
            multiplier=100,
            price=10,
            fee=0,
            expiration_ymd="2027-02-19",
        ),
    ]
    p_res, r_res = _write_repo(tmp_path, residual_events, name="r2_f03_res.sqlite3")
    res_post, _, _ = _run_tool(
        p_res,
        r_res,
        {
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2027-02-20",
            "include_rows": True,
        },
    )
    assert res_post["rows"][0]["state"] == "unresolved_after_expiry"
    assert res_post["lifecycle"]["terminated_contracts"] == 0
    assert res_post["lifecycle"]["remaining_contracts"] == 1
    assert res_post["lifecycle"]["completion_rate"] == 0.0
    assert res_post["lifecycle"]["lifecycle_status"] == "open"
    assert res_post["quality"]["status"] == "incomplete"
    assert "terminal_evidence_missing" in res_post["quality"]["missing"]


def test_r2_f04_multicurrency_compact_summary_preserves_observed_zero_rates_vs_none(tmp_path):
    """R2 Finding 4: Tier-3 compact summary keeps observed 0.0 rates while omitting not-applicable None rates."""

    def _build_pair(close_price: int | None, name: str):
        events = [
            _make_event(
                "o-hkd",
                "open",
                "2026-12-01T10:00:00+08:00",
                lot_id="lot-hkd",
                symbol="00700",
                currency="HKD",
                price=10,
                fee=0,
                fx_rate=0.90,
            ),
            _make_event(
                "o-usd",
                "open",
                "2026-12-01T10:05:00+08:00",
                lot_id="lot-usd",
                symbol="NVDA",
                currency="USD",
                price=10,
                fee=0,
                fx_rate=7.0,
            ),
        ]
        if close_price is not None:
            events.extend([
                _make_event(
                    "c-hkd",
                    "close",
                    "2026-12-15T10:00:00+08:00",
                    target_lot_id="lot-hkd",
                    symbol="00700",
                    currency="HKD",
                    price=close_price,
                    fee=0,
                    fx_rate=0.90,
                ),
                _make_event(
                    "c-usd",
                    "close",
                    "2026-12-15T10:05:00+08:00",
                    target_lot_id="lot-usd",
                    symbol="NVDA",
                    currency="USD",
                    price=close_price,
                    fee=0,
                    fx_rate=7.0,
                ),
            ])
        path, repo = _write_repo(tmp_path, events, name=name)
        bot_req = positions._normalize_option_performance_bot_input({
            "basis": "opening_cohort",
            "opening_start": "2026-12-01",
            "opening_end": "2026-12-31",
            "observation_date": "2026-12-31",
        })
        presented, _, _ = present_option_performance(
            bot_req,
            query=lambda req, now_ms=None: _run_tool(path, repo, req, report_now_ms=_REPORT_NOW_MS),
        )
        return presented

    # Case 1: All-loss (open 10, close 11) -> compact tier MUST retain observed 0.0 rates!
    loss_summary = _build_pair(11, "r2_f04_loss.sqlite3")
    assert len(json.dumps(loss_summary, ensure_ascii=False).encode("utf-8")) <= 6000
    assert loss_summary["summary_tier"] == "compact"
    sell_loss = loss_summary["trade_quality"]["sell"]
    assert sell_loss["status"] == "observed"
    assert sell_loss["eligible_contracts"] == 2
    assert sell_loss["losing_contracts"] == 2
    assert sell_loss["winning_contracts"] == 0
    assert sell_loss["win_rate"] == 0.0
    assert sell_loss["put_assignment_rate"] == 0.0
    assert sell_loss["expiry_rate"] == 0.0
    assert sell_loss["early_close_rate"] == 1.0
    assert "call_assignment_rate" not in sell_loss

    # Case 2: All-win (open 10, close 9) -> win_rate=1.0, observed zero rates still kept!
    win_summary = _build_pair(9, "r2_f04_win.sqlite3")
    assert len(json.dumps(win_summary, ensure_ascii=False).encode("utf-8")) <= 6000
    assert win_summary["summary_tier"] == "compact"
    sell_win = win_summary["trade_quality"]["sell"]
    assert sell_win["win_rate"] == 1.0
    assert sell_win["put_assignment_rate"] == 0.0
    assert sell_win["expiry_rate"] == 0.0
    assert sell_win["early_close_rate"] == 1.0
    assert "call_assignment_rate" not in sell_win

    # Case 3: No applicable denominator (all still open) -> status=not_applicable, rates omitted.
    open_summary = _build_pair(None, "r2_f04_open.sqlite3")
    assert len(json.dumps(open_summary, ensure_ascii=False).encode("utf-8")) <= 6000
    sell_open = open_summary["trade_quality"]["sell"]
    assert sell_open["status"] == "not_applicable"
    assert sell_open["eligible_contracts"] == 0
    assert "win_rate" not in sell_open
    assert "put_assignment_rate" not in sell_open


def test_r2_f06_http_client_validates_required_keys_nullability_rows_groups_and_account_consistency(
    tmp_path, monkeypatch
):
    """R2 Finding 6: client distinguishes key absence vs valid null, validates rows/groups/capital & account scope."""
    from copy import deepcopy

    path, repo = _write_repo(tmp_path, _section9_events(), name="r2_f06.sqlite3")

    # Positive controls: full (with groups+rows), summary, groups page, rows page, empty cohort, valid incomplete.
    full_payload = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
        "group_by": ["symbol"],
        "include_rows": True,
    }
    full_report, _, _ = _run_tool(path, repo, full_payload)
    client._validate_business_page(full_report, full_payload)

    summary_payload = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
        "view": "summary",
    }
    summary_report, _, _ = _run_tool(path, repo, summary_payload)
    client._validate_business_page(summary_report, summary_payload)

    groups_payload = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
        "group_by": ["symbol"],
        "view": "groups",
        "limit": 10,
    }
    groups_report, _, _ = _run_tool(path, repo, groups_payload)
    client._validate_business_page(groups_report, groups_payload)

    rows_payload = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2027-01-31",
        "view": "rows",
        "limit": 10,
    }
    rows_report, _, _ = _run_tool(path, repo, rows_payload)
    client._validate_business_page(rows_report, rows_payload)

    # Empty cohort positive control (completion_rate=None, by_currency={}, cny_total.status=not_applicable).
    empty_payload = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-01-01",
        "opening_end": "2026-01-31",
        "observation_date": "2026-01-31",
    }
    empty_report, _, _ = _run_tool(path, repo, empty_payload)
    assert empty_report["lifecycle"]["lifecycle_status"] == "empty"
    assert empty_report["lifecycle"]["completion_rate"] is None
    client._validate_business_page(empty_report, empty_payload)

    # Valid incomplete cohort positive control (missing fee -> amount=None, status=incomplete, missing non-empty).
    inc_path, inc_repo = _write_repo(
        tmp_path,
        [_make_event("o-inc", "open", "2026-12-01T10:00:00+08:00", lot_id="lot-inc", price=10, fee=None)],
        name="r2_f06_inc.sqlite3",
    )
    inc_payload = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2026-12-31",
    }
    inc_report, _, _ = _run_tool(inc_path, inc_repo, inc_payload)
    assert inc_report["cohort_cashflow"]["opening_fees"]["by_currency"]["HKD"]["status"] == "incomplete"
    assert inc_report["cohort_cashflow"]["opening_fees"]["by_currency"]["HKD"]["amount"] is None
    client._validate_business_page(inc_report, inc_payload)

    # Negative controls: every malformed response MUST raise SERVICE_ERROR / service_protocol_invalid.
    bad_cases: list[tuple[dict, dict]] = []

    m1 = deepcopy(full_report)
    del m1["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"]
    bad_cases.append((full_payload, m1))

    m2 = deepcopy(summary_report)
    del m2["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"]
    bad_cases.append((summary_payload, m2))

    m3 = deepcopy(full_report)
    del m3["groups"][0]["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"]
    bad_cases.append((full_payload, m3))

    m4 = deepcopy(groups_report)
    del m4["groups"][0]["cohort_income"]["realized_net_income"]["by_currency"]["HKD"]["amount"]
    bad_cases.append((groups_payload, m4))

    m5 = deepcopy(full_report)
    del m5["lifecycle"]["completion_rate"]
    bad_cases.append((full_payload, m5))

    m6 = deepcopy(full_report)
    m6["lifecycle"]["completion_rate"] = None
    bad_cases.append((full_payload, m6))

    m7 = deepcopy(full_report)
    del m7["trade_quality"]["sell"]["win_rate"]
    bad_cases.append((full_payload, m7))

    m8 = deepcopy(full_report)
    m8["capital_efficiency"] = {"by_currency": {}, "cny_total": {"currency": "CNY", "status": "observed"}}
    bad_cases.append((full_payload, m8))

    m9 = deepcopy(full_report)
    m9["cohort_income"]["realized_net_income"]["by_currency"] = {}
    bad_cases.append((full_payload, m9))

    m10 = deepcopy(full_report)
    m10["metadata"]["accounts"] = ["sy"]
    m10["scope"]["accounts"] = ["lx"]
    bad_cases.append((full_payload, m10))

    m11 = deepcopy(full_report)
    m11["metadata"]["accounts"] = ["sy"]
    m11["scope"]["accounts"] = ["sy"]
    bad_cases.append((full_payload, m11))

    m12 = deepcopy(full_report)
    m12["rows"] = [{"fact_id": "f1", "open_lot_id": "l1"}]
    bad_cases.append((full_payload, m12))

    m13 = deepcopy(rows_report)
    m13["rows"] = [{"fact_id": "f1", "open_lot_id": "l1"}]
    bad_cases.append((rows_payload, m13))

    for req_payload, bad_data in bad_cases:
        class _Resp:
            code = 200

            def read(self, _limit=None, _payload=bad_data):
                return json.dumps(
                    {
                        "ok": True,
                        "schema_version": "option_performance.api.v1",
                        "data": _payload,
                        "warnings": [],
                        "meta": {},
                    }
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Opener:
            def open(self, _req, timeout=0):  # noqa: ARG002
                return _Resp()

        monkeypatch.setattr(client, "build_opener", lambda *a, **kw: _Opener())
        with pytest.raises(PerformanceQueryError) as exc_info:
            client.query_option_performance(req_payload, url="http://127.0.0.1:19999", token=_TOKEN)
        assert exc_info.value.code == "SERVICE_ERROR"
        assert "service_protocol_invalid" in exc_info.value.details.get("reason_codes", [])


def test_r3_f06_http_client_validates_nested_row_group_accounts_dimensions_quality_and_research_keys(
    tmp_path, monkeypatch
):
    """R3 Finding 6: shared full/paged client validator enforces nested account scope, group dims/quality & §7 row keys."""
    from copy import deepcopy

    events = [
        _make_event(
            "o-lx",
            "open",
            "2026-12-01T10:00:00+08:00",
            account="lx",
            lot_id="lot-lx",
            symbol="00700",
            strike=400,
            price=10,
            currency="HKD",
            fee=0,
            fx_rate=0.90,
        ),
        _make_event(
            "o-sy",
            "open",
            "2026-12-02T10:00:00+08:00",
            account="sy",
            lot_id="lot-sy",
            symbol="09988",
            strike=100,
            price=5,
            currency="HKD",
            fee=0,
            fx_rate=0.90,
        ),
    ]
    path, repo = _write_repo(tmp_path, events, name="r3_f06.sqlite3")

    def _mock_http_call(req_payload: dict, body_data: dict):
        class _Resp:
            code = 200

            def read(self, _limit=None):
                return json.dumps(
                    {
                        "ok": True,
                        "schema_version": "option_performance.api.v1",
                        "data": body_data,
                        "warnings": [],
                        "meta": {},
                    }
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Opener:
            def open(self, _req, timeout=0):  # noqa: ARG002
                return _Resp()

        monkeypatch.setattr(client, "build_opener", lambda *a, **kw: _Opener())
        return client.query_option_performance(req_payload, url="http://127.0.0.1:19999", token=_TOKEN)

    # 1. Positive controls: real multi-account (lx + sy), single-account (lx), multi-dim, nullable §7 fields, empty cohort.
    multi_full_req = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2026-12-31",
        "group_by": ["account"],
        "include_rows": True,
    }
    multi_full, _, _ = _run_tool(path, repo, multi_full_req, accounts=["lx", "sy"])
    assert len(multi_full["rows"]) == 2
    assert {r["account"] for r in multi_full["rows"]} == {"lx", "sy"}
    assert {g["key"]["account"] for g in multi_full["groups"]} == {"lx", "sy"}
    # Legitimate nullable fields (open share has None terminal & §7 research fields) pass real HTTP client.
    assert multi_full["rows"][0]["terminal_event_id"] is None
    assert multi_full["rows"][0]["recommendation_id"] is None
    assert _mock_http_call(multi_full_req, multi_full)[0] == multi_full

    multi_groups_req = {**multi_full_req, "view": "groups", "limit": 10}
    del multi_groups_req["include_rows"]
    multi_groups, _, _ = _run_tool(path, repo, multi_groups_req, accounts=["lx", "sy"])
    assert _mock_http_call(multi_groups_req, multi_groups)[0] == multi_groups

    multi_rows_req = {
        "basis": "opening_cohort",
        "opening_start": "2026-12-01",
        "opening_end": "2026-12-31",
        "observation_date": "2026-12-31",
        "view": "rows",
        "limit": 10,
    }
    multi_rows, _, _ = _run_tool(path, repo, multi_rows_req, accounts=["lx", "sy"])
    assert _mock_http_call(multi_rows_req, multi_rows)[0] == multi_rows

    # Multi-dimension group_by=["account", "symbol"] positive controls.
    multi_dim_full_req = {**multi_full_req, "group_by": ["account", "symbol"]}
    multi_dim_full, _, _ = _run_tool(path, repo, multi_dim_full_req, accounts=["lx", "sy"])
    assert _mock_http_call(multi_dim_full_req, multi_dim_full)[0] == multi_dim_full

    multi_dim_groups_req = {**multi_groups_req, "group_by": ["account", "symbol"]}
    multi_dim_groups, _, _ = _run_tool(path, repo, multi_dim_groups_req, accounts=["lx", "sy"])
    assert _mock_http_call(multi_dim_groups_req, multi_dim_groups)[0] == multi_dim_groups

    # Single-account (account=lx) positive controls.
    lx_full_req = {**multi_full_req, "account": "lx"}
    lx_full, _, _ = _run_tool(path, repo, lx_full_req, accounts=["lx", "sy"])
    assert _mock_http_call(lx_full_req, lx_full)[0] == lx_full

    lx_groups_req = {**multi_groups_req, "account": "lx"}
    lx_groups, _, _ = _run_tool(path, repo, lx_groups_req, accounts=["lx", "sy"])
    assert _mock_http_call(lx_groups_req, lx_groups)[0] == lx_groups

    lx_rows_req = {**multi_rows_req, "account": "lx"}
    lx_rows, _, _ = _run_tool(path, repo, lx_rows_req, accounts=["lx", "sy"])
    assert _mock_http_call(lx_rows_req, lx_rows)[0] == lx_rows

    # Empty cohort positive controls (full, groups page, rows page).
    empty_full_req = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-01-01",
        "opening_end": "2026-01-31",
        "observation_date": "2026-01-31",
        "group_by": ["account"],
        "include_rows": True,
    }
    empty_full, _, _ = _run_tool(path, repo, empty_full_req, accounts=["lx", "sy"])
    assert empty_full["groups"] == [] and empty_full["rows"] == []
    assert _mock_http_call(empty_full_req, empty_full)[0] == empty_full

    empty_groups_req = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-01-01",
        "opening_end": "2026-01-31",
        "observation_date": "2026-01-31",
        "group_by": ["account"],
        "view": "groups",
        "limit": 10,
    }
    empty_groups, _, _ = _run_tool(path, repo, empty_groups_req, accounts=["lx", "sy"])
    assert _mock_http_call(empty_groups_req, empty_groups)[0] == empty_groups

    empty_rows_req = {
        "basis": "opening_cohort",
        "account": "lx",
        "opening_start": "2026-01-01",
        "opening_end": "2026-01-31",
        "observation_date": "2026-01-31",
        "view": "rows",
        "limit": 10,
    }
    empty_rows, _, _ = _run_tool(path, repo, empty_rows_req, accounts=["lx", "sy"])
    assert _mock_http_call(empty_rows_req, empty_rows)[0] == empty_rows

    # 2. Negative controls: exact R3 single-field tampers on BOTH full and paginated responses.
    sy_row = next(r for r in multi_full["rows"] if r["account"] == "sy")
    sy_group = next(g for g in multi_full["groups"] if g["key"]["account"] == "sy")

    bad_cases: list[tuple[str, dict, dict]] = []

    # Swap lx row -> sy row in full report & view=rows (headers stay lx).
    m = deepcopy(lx_full)
    m["rows"][0] = deepcopy(sy_row)
    bad_cases.append(("full_row_wrong_account_sy", lx_full_req, m))

    m = deepcopy(lx_rows)
    m["rows"][0] = deepcopy(sy_row)
    bad_cases.append(("paged_row_wrong_account_sy", lx_rows_req, m))

    # Swap lx group -> sy group in full report & view=groups (headers stay lx).
    m = deepcopy(lx_full)
    m["groups"][0] = deepcopy(sy_group)
    bad_cases.append(("full_group_wrong_account_sy", lx_full_req, m))

    m = deepcopy(lx_groups)
    m["groups"][0] = deepcopy(sy_group)
    bad_cases.append(("paged_group_wrong_account_sy", lx_groups_req, m))

    # Multi-account response containing an out-of-scope alien account "zz".
    m = deepcopy(multi_full)
    m["rows"][0]["account"] = "zz"
    bad_cases.append(("multi_row_alien_account_zz", multi_full_req, m))

    m = deepcopy(multi_groups)
    m["groups"][0]["key"]["account"] = "zz"
    bad_cases.append(("multi_group_alien_account_zz", multi_groups_req, m))

    # Empty group.key={} in full report & view=groups.
    m = deepcopy(lx_full)
    m["groups"][0]["key"] = {}
    bad_cases.append(("full_group_empty_key", lx_full_req, m))

    m = deepcopy(lx_groups)
    m["groups"][0]["key"] = {}
    bad_cases.append(("paged_group_empty_key", lx_groups_req, m))

    # Missing & extra group_by dimension in multi-dim full report & view=groups.
    m = deepcopy(multi_dim_full)
    del m["groups"][0]["key"]["symbol"]
    bad_cases.append(("full_group_missing_dim", multi_dim_full_req, m))

    m = deepcopy(multi_dim_groups)
    del m["groups"][0]["key"]["symbol"]
    bad_cases.append(("paged_group_missing_dim", multi_dim_groups_req, m))

    m = deepcopy(multi_dim_groups)
    m["groups"][0]["key"]["strategy"] = "csp"
    bad_cases.append(("paged_group_extra_dim", multi_dim_groups_req, m))

    # Empty or incomplete group.quality in full report & view=groups.
    m = deepcopy(lx_full)
    m["groups"][0]["quality"] = {}
    bad_cases.append(("full_group_empty_quality", lx_full_req, m))

    m = deepcopy(lx_groups)
    m["groups"][0]["quality"] = {}
    bad_cases.append(("paged_group_empty_quality", lx_groups_req, m))

    m = deepcopy(lx_groups)
    del m["groups"][0]["quality"]["missing"]
    bad_cases.append(("paged_group_missing_quality_missing", lx_groups_req, m))

    # Delete ALL 10 §7 reserved research keys in full report & view=rows.
    research_keys = (
        "recommendation_id",
        "policy_version",
        "policy_hash",
        "opening_dte",
        "opening_delta",
        "opening_iv",
        "opening_rv",
        "opening_iv_minus_rv",
        "opening_spread_ratio",
        "attribution_status",
    )
    m = deepcopy(lx_full)
    for rk in research_keys:
        del m["rows"][0][rk]
    bad_cases.append(("full_row_missing_all_research_keys", lx_full_req, m))

    m = deepcopy(lx_rows)
    for rk in research_keys:
        del m["rows"][0][rk]
    bad_cases.append(("paged_row_missing_all_research_keys", lx_rows_req, m))

    # Delete EACH single §7 reserved research key individually on BOTH full report and view=rows.
    for rk in research_keys:
        m = deepcopy(lx_full)
        del m["rows"][0][rk]
        bad_cases.append((f"full_row_missing_{rk}", lx_full_req, m))

        m = deepcopy(lx_rows)
        del m["rows"][0][rk]
        bad_cases.append((f"paged_row_missing_{rk}", lx_rows_req, m))

    for label, req_payload, bad_data in bad_cases:
        with pytest.raises(PerformanceQueryError) as exc_info:
            _mock_http_call(req_payload, bad_data)
        assert exc_info.value.code == "SERVICE_ERROR", label
        assert "service_protocol_invalid" in exc_info.value.details.get("reason_codes", []), label
