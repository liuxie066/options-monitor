from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import socket
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

from conftest import phase2_opening_row
from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.ledger import ContractKey, TradeEvent
from src.application import (
    pipeline_context,
    pipeline_symbol,
    pipeline_watchlist as pipeline,
    prepared_option_positions_context as prepared,
    withdrawal_reserve,
)
from src.application.agent_tool_contracts import AgentToolError
import src.application.agent_tools.positions as agent_positions
from src.application.candidate_snapshot_manifest import load_candidate_snapshot_bundle
from src.application.ledger import api as ledger_api
from src.application.ledger.manual_trades import persist_manual_open_event
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import persist_trade_event_objects_atomically
from src.application.strategy_scan_status import publish_strategy_scan_status
from src.application.tick_run_workspace import publish_account_run_config
from src.application.wheel import build_wheel_read_model
from src.application.wheel.candidate_snapshot import (
    WHEEL_CANDIDATE_SNAPSHOT_FILE,
    WheelCandidateSnapshotError,
    current_wheel_candidate_policy_hash,
    load_wheel_candidate_cash_fact,
    load_wheel_candidate_snapshot,
    seal_wheel_candidate_snapshot,
    validate_wheel_candidate_snapshot,
)
from src.application.wheel.config import build_wheel_policy_hash, resolve_wheel_config
import src.interfaces.cli.wheel as wheel_cli
from tests.cash_evidence_helpers import cash_config, cash_portfolio
from tests.test_wheel_workflows import _trusted_multiplier_payload


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("E2E Wheel Put ordinary-claim tests must not access network")

    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden)


def _setup_active_wheel_put_repo(
    tmp_path: Path,
    *,
    account: str = "acct_a",
    config: dict[str, Any],
    second_put_symbol: str | None = None,
) -> tuple[SQLiteOptionPositionsRepository, dict[str, Any]]:
    repo = SQLiteOptionPositionsRepository(
        tmp_path / "output_shared" / "state" / "option_positions.sqlite3"
    )
    policy_hash = build_wheel_policy_hash(config, market="us", account=account)

    def _seed_stock_lot(symbol: str, base_ms: int, tag: str) -> str:
        opened = persist_manual_open_event(
            repo,
            broker="富途",
            account=account,
            symbol=symbol,
            option_type="put",
            side="short",
            contracts=1,
            currency="USD",
            strike=100,
            multiplier=100,
            expiration_ymd="2099-08-21",
            premium_per_share=2,
            opened_at_ms=base_ms,
            request_id=f"open-put-{tag}",
        )
        put_lot_id = str(opened.lot_id)
        persist_trade_event_objects_atomically(
            repo,
            [
                TradeEvent(
                    event_id=f"put-assign-{tag}",
                    event_type="assignment",
                    event_time_ms=base_ms + 1_000,
                    contract_key=ContractKey.from_values(
                        broker="富途",
                        account=account,
                        underlying_symbol=symbol,
                        option_type="put",
                        strike=100,
                        expiration_ymd="2099-08-21",
                    ),
                    contracts=1,
                    price=0,
                    currency="USD",
                    source="test",
                    multiplier=100,
                    target_lot_id=put_lot_id,
                    raw_payload={
                        "side": "buy",
                        "target_lot_id": put_lot_id,
                        "stock_settlement": {
                            "side": "buy",
                            "shares": 100,
                            "price": 100,
                            "fees": 0,
                            "currency": "USD",
                            "fee_provenance": {"basis": "actual", "source": "test"},
                        },
                    },
                )
            ],
        )
        return assigned_stock_lot_id_for_event(f"put-assign-{tag}")

    def _seed_cc_assignment(symbol: str, stock_lot_id: str, base_ms: int, tag: str) -> None:
        cc_key = ContractKey.from_values(
            broker="富途",
            account=account,
            underlying_symbol=symbol,
            option_type="call",
            strike=110,
            expiration_ymd="2099-09-18",
        )
        persist_trade_event_objects_atomically(
            repo,
            [
                TradeEvent(
                    event_id=f"cc-open-{tag}",
                    event_type="open",
                    event_time_ms=base_ms + 2_000,
                    contract_key=cc_key,
                    contracts=1,
                    price=2,
                    currency="USD",
                    source="test",
                    multiplier=100,
                    lot_id=f"cc-lot-{tag}",
                    raw_payload=_trusted_multiplier_payload(
                        f"cc-open-{tag}",
                        side="sell",
                        strategy="cc",
                        leg_role="covered_call",
                        source_stock_lot_id=stock_lot_id,
                    ),
                ),
            ],
        )
        persist_trade_event_objects_atomically(
            repo,
            [
                TradeEvent(
                    event_id=f"cc-assign-{tag}",
                    event_type="assignment",
                    event_time_ms=base_ms + 3_000,
                    contract_key=cc_key,
                    contracts=1,
                    price=0,
                    currency="USD",
                    source="test",
                    multiplier=100,
                    target_lot_id=f"cc-lot-{tag}",
                    raw_payload={
                        "side": "buy",
                        "target_lot_id": f"cc-lot-{tag}",
                        "stock_settlement": {
                            "side": "sell",
                            "shares": 100,
                            "price": 110,
                            "fees": 1,
                            "currency": "USD",
                            "fee_provenance": {"basis": "actual", "source": "test"},
                        },
                    },
                )
            ],
        )

    # Seed ordinary Put assignments BEFORE wheel activation at 2_500ms so ordinary CC assignments bootstrap active Put branches.
    nvda_stock_id = _seed_stock_lot("NVDA", 1_000, "nvda")
    second_stock_id = (
        _seed_stock_lot(second_put_symbol, 1_100, second_put_symbol.lower())
        if second_put_symbol
        else None
    )
    with (
        patch("src.application.ledger.repository_assigned_stock.now_ms", return_value=2_500),
        repo._writer_connection(begin_immediate=True) as conn,
    ):
        repo.open_wheel_activation_window(
            market="us",
            account=account,
            expected_current_generation=0,
            policy_hash=policy_hash,
            request_id="activate-wheel-e2e",
            request_hash="a" * 64,
            conn=conn,
        )
    _seed_cc_assignment("NVDA", nvda_stock_id, 2_000, "nvda")
    if second_put_symbol and second_stock_id:
        _seed_cc_assignment(second_put_symbol, second_stock_id, 6_000, second_put_symbol.lower())

    model = build_wheel_read_model(
        repo,
        account,
        20_000,
        monitoring_readiness={"monitoring_gate": "enabled"},
        market="us",
    )
    nvda_branch = next(
        row
        for row in model["wheel_branches"]
        if row["symbol"] == "NVDA" and row["direction"] == "put"
    )
    assert nvda_branch["lifecycle_status"] == "active"
    assert nvda_branch["phase"] == "ready"
    return repo, nvda_branch


def _build_runtime_config(
    tmp_path: Path,
    *,
    account: str = "acct_a",
    include_ordinary_msft: bool = False,
) -> tuple[Path, dict[str, Any]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    data_config = tmp_path / "portfolio.runtime.json"
    data_config.write_text("{}\n", encoding="utf-8")
    config_path = tmp_path / "config.us.json"
    base_cash_cfg = cash_config(account=account, account_id="123")
    symbols: list[dict[str, Any]] = [
        {
            "symbol": "NVDA",
            "broker": "futu",
            "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111},
            "sell_put": {"enabled": False},
            "sell_call": {"enabled": False},
        }
    ]
    if include_ordinary_msft:
        symbols.append(
            {
                "symbol": "MSFT",
                "broker": "futu",
                "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111},
                "sell_put": {
                    "enabled": True,
                    "strategy": "insurance_underwriting",
                    "min_dte": 20,
                    "max_dte": 60,
                    "min_open_interest": 10,
                    "min_volume": 1,
                    "max_spread_ratio": 0.25,
                    "min_annualized_net_return": 0.05,
                    "min_net_income": 10.0,
                    "min_iv_rv_ratio": 1.0,
                    "min_iv_minus_rv": 0.01,
                },
                "sell_call": {"enabled": False},
            }
        )
    cfg = {
        **base_cash_cfg,
        "portfolio": {
            **base_cash_cfg["portfolio"],
            "account": account,
            "broker": "富途",
            "data_config": str(data_config),
        },
        "wheel": {
            "accounts": [account],
            "activation_by_account": {
                account: {
                    "generation": 1,
                    "activated_at_ms": 2_500,
                    "deactivated_at_ms": None,
                }
            },
        },
        "symbols": symbols,
    }
    config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return config_path, cfg


def _run_real_wheel_put_scan_and_seal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_id: str,
    account: str = "acct_a",
    cash_usd: float = 25_000.0,
    ordinary_put_candidates: list[dict[str, Any]] = (),
    second_put_symbol: str | None = None,
) -> dict[str, Any]:
    include_msft = bool(ordinary_put_candidates)
    config_path, cfg = _build_runtime_config(
        tmp_path, account=account, include_ordinary_msft=include_msft
    )
    repo, nvda_branch = _setup_active_wheel_put_repo(
        tmp_path,
        account=account,
        config=cfg,
        second_put_symbol=second_put_symbol,
    )
    now = datetime.now(timezone.utc) - timedelta(seconds=2)
    authority = publish_account_run_config(
        base=tmp_path, run_id=run_id, account=account, config=cfg
    )
    fx_payload = {
        "timestamp": now.isoformat(),
        "source": "test",
        "rates": {"USDCNY": 7.2, "HKDCNY": 0.92},
    }
    monkeypatch.setattr(
        prepared,
        "get_exchange_rates_or_fetch_latest",
        lambda **_kwargs: deepcopy(fx_payload),
    )
    monkeypatch.setattr(
        withdrawal_reserve,
        "verify_current_withdrawals",
        lambda **_kwargs: None,
    )
    batch = prepared.prepare_option_positions_contexts(
        base=tmp_path,
        run_id=run_id,
        config_path=config_path,
        account_configs={account: cfg},
        account_config_authorities={account: authority},
        run_state_dir=tmp_path / "output_runs" / run_id / "state",
    )
    prepared_opt_manifest = Path(batch.manifests[account]["manifest_path"])
    prepared_context = prepared.load_prepared_option_positions_context(
        manifest_path=prepared_opt_manifest,
        expected_base=tmp_path,
        expected_run_id=run_id,
        expected_account=account,
        expected_account_config_sha256=authority.account_config_sha256,
        expected_manifest_sha256=batch.manifests[account]["manifest_sha256"],
        expected_runtime_config=cfg,
    )

    report_dir = tmp_path / "output_runs" / run_id / "accounts" / account
    state_dir = report_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    required_manifest = state_dir / "required_data_manifest.json"
    required_manifest.write_text("{}\n", encoding="utf-8")

    portfolio_snapshot = cash_portfolio(
        {
            "cash_by_currency": {"USD": cash_usd},
            "source_observed_at": now.isoformat(),
            "cash_source_observed_at": now.isoformat(),
        },
        account=account,
        account_id="123",
        evaluated_at=now,
        market="us",
    )
    (state_dir / "portfolio_context.json").write_text(
        json.dumps(portfolio_snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )

    put_option_row = phase2_opening_row(
        {
            "symbol": "NVDA",
            "option_type": "put",
            "expiration": (now + timedelta(days=35)).date().isoformat(),
            "dte": 35,
            "contract_symbol": "US.NVDA261218P100000",
            "multiplier": 100,
            "currency": "USD",
            "strike": 100.0,
            "spot": 105.0,
            "bid": 2.4,
            "ask": 2.6,
            "last_price": 2.5,
            "mid": 2.5,
            "open_interest": 500,
            "volume": 50,
            "implied_volatility": 0.35,
            "term_matched_rv": 0.22,
            "delta": -0.25,
            "quote_observed_at_utc": now.isoformat(),
            "spot_observed_at_utc": now.isoformat(),
            "snapshot_received_at_utc": now.isoformat(),
        }
    )

    frames_by_symbol: dict[str, pd.DataFrame] = {
        "NVDA": pd.DataFrame([put_option_row]),
    }
    if second_put_symbol:
        frames_by_symbol[second_put_symbol.upper()] = pd.DataFrame(
            columns=list(put_option_row.keys())
        )
    if ordinary_put_candidates:
        msft_rows = [
            phase2_opening_row(
                {
                    "symbol": str(item.get("symbol") or "MSFT"),
                    "option_type": "put",
                    "expiration": (now + timedelta(days=35)).date().isoformat(),
                    "dte": 35,
                    "contract_symbol": str(
                        item.get("contract_symbol") or "US.MSFT261218P120000"
                    ),
                    "multiplier": int(item.get("multiplier") or 100),
                    "currency": str(item.get("currency") or "USD"),
                    "strike": float(item.get("strike") or 120.0),
                    "spot": float(item.get("strike") or 120.0) * 1.08,
                    "bid": 2.9,
                    "ask": 3.1,
                    "last_price": 3.0,
                    "mid": 3.0,
                    "open_interest": 500,
                    "volume": 50,
                    "implied_volatility": 0.35,
                    "term_matched_rv": 0.22,
                    "delta": -0.25,
                    "quote_observed_at_utc": now.isoformat(),
                    "spot_observed_at_utc": now.isoformat(),
                    "snapshot_received_at_utc": now.isoformat(),
                }
            )
            for item in ordinary_put_candidates
        ]
        frames_by_symbol["MSFT"] = pd.DataFrame(msft_rows)

    def _build_context(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any], float, float]:
        assert kwargs["prepared_option_positions_context_manifest"] == prepared_opt_manifest
        p_ctx = deepcopy(portfolio_snapshot)
        o_ctx = deepcopy(prepared_context)
        p_ctx["option_positions_context"] = deepcopy(o_ctx)
        return (
            p_ctx,
            o_ctx,
            1.0 / 7.2,
            0.92,
        )

    def _ensure_required_data(**kwargs: Any) -> dict[str, Any]:
        sym = str(kwargs["symbol"]).upper()
        return {
            "snapshot_id": f"quote-{sym}",
            "expected_fetch_contract": {"fetch_binding": {"source": "opend"}},
            "receipt_relpath": f"quotes/{sym}/receipt.json",
            "source_outcome": "success_rows",
            "reason_code": None,
            "required_data_root": str(report_dir),
            "discovery_scope": {"complete": True, "expirations": [(now + timedelta(days=35)).date().isoformat()]},
        }

    from src.adapters.futu.earnings_calendar import fetch_market_earnings_calendar
    from src.application.required_data_snapshot import (
        FrozenRequiredDataBatch,
        FrozenRequiredDataUnavailable,
    )

    exp_ymd = (now + timedelta(days=35)).date().isoformat()

    class _EmptyEarningsGateway:
        def get_earnings_calendar(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

    earnings_snapshot = fetch_market_earnings_calendar(
        gateway=_EmptyEarningsGateway(),
        market="US",
        scan_date=now.date(),
        scan_at_utc=now,
        expirations_by_underlier={f"US.{sym}": [exp_ymd] for sym in frames_by_symbol},
        now_fn=lambda: now,
    )
    earnings_dir = report_dir / "earnings_calendar"
    earnings_dir.mkdir(parents=True, exist_ok=True)
    (earnings_dir / "US.json").write_text(
        json.dumps(earnings_snapshot, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    class _FrozenBatch(FrozenRequiredDataBatch):
        def __init__(self) -> None:
            object.__setattr__(self, "manifest", {"required_data_root_relpath": "."})

        def resolve(self, resolved_symbol: str) -> tuple[dict[str, Any], bytes]:
            sym = str(resolved_symbol).upper()
            if sym not in frames_by_symbol:
                raise FrozenRequiredDataUnavailable("symbol_entry_missing")
            df = frames_by_symbol[sym]
            return _ensure_required_data(symbol=sym), df.to_csv(index=False).encode("utf-8")

    monkeypatch.setattr(pipeline_context, "build_pipeline_context", _build_context)
    monkeypatch.setattr(pipeline_symbol, "ensure_required_data", _ensure_required_data)
    if not ordinary_put_candidates:
        monkeypatch.setattr(pipeline_symbol, "process_symbol", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        pipeline,
        "resolve_frozen_required_data_csv_bytes_batch",
        lambda **_kwargs: (
            _FrozenBatch()
            if ordinary_put_candidates
            else {"frames": frames_by_symbol}
        ),
    )

    pipeline.run_watchlist_pipeline_default(
        py="python3",
        base=tmp_path,
        cfg=cfg,
        report_dir=report_dir,
        state_dir=state_dir,
        shared_state_dir=tmp_path / "output_shared" / "state",
        required_data_dir=report_dir,
        is_scheduled=True,
        top_n=3,
        symbol_timeout_sec=10,
        portfolio_timeout_sec=10,
        want_scan=True,
        no_context=False,
        symbols_arg=None,
        log=lambda _msg: None,
        want_fn=lambda name: name == "scan",
        source_account_run_id=run_id,
        required_data_snapshot_manifest=required_manifest,
        prepared_portfolio_context_manifest=None,
        prepared_option_positions_context_manifest=prepared_opt_manifest,
        account_config_sha256=authority.account_config_sha256,
    )

    snapshot = load_wheel_candidate_snapshot(base=tmp_path, run_id=run_id, account=account)
    cash_fact = load_wheel_candidate_cash_fact(base=tmp_path, snapshot=snapshot)
    policy_hash = current_wheel_candidate_policy_hash(
        base=tmp_path,
        run_id=run_id,
        account=account,
        config_path=config_path,
        config=cfg,
        snapshot=snapshot,
    )
    resolved = resolve_wheel_config(cfg, account, market="us")
    branch_batch = next(
        row
        for row in snapshot["batches"]
        if row["wheel_branch_id"] == nvda_branch["wheel_branch_id"] and row["direction"] == "put"
    )
    final_candidate = branch_batch["final_candidate"]
    assert final_candidate is not None
    as_of_ms = int(now.timestamp() * 1000) + 1_000
    request = {
        "candidate_snapshot": snapshot,
        "current_strategy_policy_sha256": policy_hash,
        "account": account,
        "wheel_branch_id": nvda_branch["wheel_branch_id"],
        "direction": "put",
        "final_candidate_id": final_candidate["final_candidate_id"],
        "expected_snapshot_hash": snapshot["snapshot_hash"],
        "expected_batch_generation_hash": nvda_branch["batch_generation_hash"],
        "expires_at_ms": as_of_ms + 3_600_000,
        "request_id": f"req-{run_id}",
        "actor": "e2e-tester",
        "capacity_fact": cash_fact,
        "runtime_config": cfg,
        "new_intent_enabled": resolved["enabled_for_new_lifecycle"],
        "account_configured": resolved["account_configured"],
        "market": "us",
        "activation_descriptor": resolved.get("activation_descriptor"),
        "policy_sha256": str(resolved.get("policy_sha256") or ""),
        "as_of_ms": as_of_ms,
    }
    return {
        "repo": repo,
        "cfg": cfg,
        "config_path": config_path,
        "branch": nvda_branch,
        "snapshot": snapshot,
        "cash_fact": cash_fact,
        "request": request,
        "final_candidate": final_candidate,
        "resolved": resolved,
        "now": now,
        "run_id": run_id,
        "account": account,
    }


def _ordinary_msft_put_candidate(*, strike: float = 120.0, contracts: int = 1) -> dict[str, Any]:
    return {
        "symbol": "MSFT",
        "expiration": "2026-12-18",
        "contract_symbol": "US.MSFT261218P120000",
        "candidate_id": "open-msft-put-1",
        "strike": strike,
        "multiplier": 100,
        "currency": "USD",
        "cash_native_currency": "USD",
        "allocated_contracts": contracts,
        "max_new_contracts": contracts,
        "strategy_core": {"template": "sell_put_e2e"},
        "decision_now_utc": "2026-09-08T14:00:00Z",
        "same_symbol_ranking_context": {"currency": "USD"},
    }


def _resign_wheel_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    updated = deepcopy(payload)
    updated.pop("content_sha256", None)
    binding = {
        "run_id": updated["run_id"],
        "account": updated["account"],
        "account_config_sha256": updated["account_config_sha256"],
        "strategy_policy_sha256": updated["strategy_policy_sha256"],
        "required_data_manifest_sha256": updated["required_data_manifest_sha256"],
        "scope_results": updated["scope_results"],
        "batches": updated["batches"],
        "capacity_allocations": updated["capacity_allocations"],
    }
    if "ordinary_put_claims" in updated:
        binding["ordinary_put_claims"] = updated["ordinary_put_claims"]
    updated["snapshot_hash"] = canonical_sha256(binding)
    updated["content_sha256"] = canonical_sha256(updated)
    return updated


def test_e2e_scan_seal_read_register_with_nonempty_ordinary_csp_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real scan -> seal -> read -> register must succeed when ordinary CSP claims are non-empty."""
    ordinary = _ordinary_msft_put_candidate(strike=120.0, contracts=1)
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-nonempty-ordinary",
        cash_usd=25_000.0,
        ordinary_put_candidates=[ordinary],
    )
    repo = env["repo"]
    snapshot = env["snapshot"]
    request = env["request"]
    final_candidate = env["final_candidate"]

    # Registration must not re-run candidate selection.
    import src.application.wheel.scanning as wheel_scanning

    monkeypatch.setattr(
        wheel_scanning,
        "run_wheel_put_scan",
        lambda *_a, **_k: pytest.fail("intent registration must not re-run candidate selection"),
    )

    events_before = repo.list_wheel_events(account="acct_a")
    assert not any(
        ev.get("event_type") == "wheel_put_intent_created" for ev in events_before
    )

    preview = ledger_api.create_wheel_intent(repo, **request, apply_changes=False)
    assert preview["status"] == "planned"
    assert preview["dry_run"] is True
    assert preview["write_applied"] is False
    assert repo.list_wheel_events(account="acct_a") == events_before

    # Ordinary CSP final request evidence is explicitly sealed and not persisted as a ledger reservation.
    assert snapshot["ordinary_put_claims"] == [
        {
            "claim_id": "ordinary-put:0",
            "strategy_family": "sell_put",
            "account": "acct_a",
            "symbol": "MSFT",
            "currency": "USD",
            "strike": 120.0,
            "multiplier": 100,
            "requested_contracts": 1,
        }
    ]

    created = ledger_api.create_wheel_intent(repo, **request, apply_changes=True)
    assert created["status"] == "created"
    assert created["write_applied"] is True
    events_after = repo.list_wheel_events(account="acct_a")
    assert len(events_after) == len(events_before) + 1
    intent_event = next(
        ev for ev in events_after if ev["event_id"] == created["event_id"]
    )
    payload = intent_event["payload"]
    assert payload["symbol"] == "NVDA"
    assert payload["contracts"] == 1
    assert payload["multiplier"] == 100
    assert payload["cash_reservation_currency"] == "USD"
    assert payload["cash_reservation_amount"] == 10_000.0
    assert payload["capacity_identity_hash"] == final_candidate["capacity_identity_hash"]
    # Ordinary CSP recommendation was never persistently reserved.
    assert not any(
        (ev.get("payload") or {}).get("symbol") == "MSFT" for ev in events_after
    )


def test_e2e_scan_seal_read_register_with_explicit_empty_ordinary_csp_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit empty ordinary_put_claims=[] is sealed and allows same-round registration."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-empty-ordinary",
        cash_usd=25_000.0,
        ordinary_put_candidates=[],
    )
    snapshot = env["snapshot"]
    assert snapshot["ordinary_put_claims"] == []
    bundle = load_candidate_snapshot_bundle(
        base=tmp_path, run_id="e2e-empty-ordinary", account="acct_a"
    )
    assert bundle["owners"]["wheel"]["ordinary_put_claims"] == []

    preview = ledger_api.create_wheel_intent(env["repo"], **env["request"], apply_changes=False)
    assert preview["status"] == "planned"
    created = ledger_api.create_wheel_intent(env["repo"], **env["request"], apply_changes=True)
    assert created["status"] == "created"
    assert created["write_applied"] is True


def test_legacy_snapshot_missing_ordinary_put_claims_is_explicitly_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Old snapshots lacking ordinary_put_claims must be rejected rather than falling back to []."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-legacy-missing",
        cash_usd=25_000.0,
        ordinary_put_candidates=[],
    )
    legacy_snapshot = deepcopy(env["snapshot"])
    legacy_snapshot.pop("ordinary_put_claims", None)
    legacy_snapshot = _resign_wheel_snapshot(legacy_snapshot)

    # Legacy snapshot remains readable for read-only inspection, but intent registration rejects it.
    validate_wheel_candidate_snapshot(
        legacy_snapshot, expected_run_id="e2e-legacy-missing", expected_account="acct_a"
    )
    before = env["repo"].list_wheel_events(account="acct_a")
    req = {
        **env["request"],
        "candidate_snapshot": legacy_snapshot,
        "expected_snapshot_hash": legacy_snapshot["snapshot_hash"],
    }
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="ordinary_put_claims"):
            ledger_api.create_wheel_intent(env["repo"], **req, apply_changes=apply_changes)
    assert env["repo"].list_wheel_events(account="acct_a") == before


def test_seal_rejects_put_final_candidate_without_ordinary_put_claims(
    tmp_path: Path,
) -> None:
    from tests.test_wheel_candidate_snapshot import _dependencies

    put_candidate = {
        "candidate_id": "wheel-put-cand-1",
        "final_candidate_id": "wheel-put-cand-1",
        "account": "lx",
        "symbol": "NVDA",
        "wheel_branch_id": "branch-put-1",
        "direction": "put",
        "contract_symbol": "NVDA-PUT-99",
        "multiplier": 100,
        "granted_contracts": 1,
        "capacity_identity_hash": "3" * 64,
        "allocation_input_hash": "4" * 64,
        "cash_reservation_amount": 9_900,
        "cash_reservation_currency": "USD",
    }
    put_batch = {
        "account": "lx",
        "symbol": "NVDA",
        "wheel_branch_id": "branch-put-1",
        "direction": "put",
        "batch_generation_hash": "1" * 64,
        "projection_hash": "2" * 64,
        "raw_candidates": [
            {k: v for k, v in put_candidate.items() if k != "final_candidate_id"}
        ],
        "granted_contracts": 1,
        "final_candidate": put_candidate,
    }
    with pytest.raises(WheelCandidateSnapshotError, match="ordinary_put_claims"):
        seal_wheel_candidate_snapshot(
            base=tmp_path,
            run_id="missing-ordinary-claims",
            account="lx",
            market="us",
            account_config_sha256="a" * 64,
            strategy_policy_sha256="b" * 64,
            dependencies=_dependencies(),
            scope_results=[
                {
                    "symbol": "NVDA",
                    "direction": "put",
                    "status": "completed",
                    "candidate_count": 1,
                }
            ],
            batches=[put_batch],
            capacity_allocations=[
                {
                    "claim_id": "wheel:put:branch-put-1",
                    "strategy_family": "wheel",
                    "wheel_branch_id": "branch-put-1",
                    "direction": "put",
                    "allocation_status": "allocated",
                    "granted_contracts": 1,
                    "capacity_identity_hash": "3" * 64,
                    "allocation_input_hash": "4" * 64,
                    "cash_reservation_amount": 9_900,
                    "cash_reservation_currency": "USD",
                }
            ],
            run_mode={"scan_mode": "standard", "executable": True},
        )


def test_ordinary_put_claims_tampering_binding_snapshot_hash_content_sha256_and_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tampering with ordinary_put_claims is rejected across content_sha256, snapshot_hash, schema, and revalidation."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-tamper-claims",
        cash_usd=25_000.0,
        ordinary_put_candidates=[_ordinary_msft_put_candidate(strike=120.0, contracts=1)],
    )
    valid_snapshot = env["snapshot"]
    base_claim = valid_snapshot["ordinary_put_claims"][0]

    # 1. Raw mutation without updating hashes -> content_sha256 mismatch.
    raw_tampered = deepcopy(valid_snapshot)
    raw_tampered["ordinary_put_claims"] = []
    with pytest.raises(WheelCandidateSnapshotError, match="content hash mismatch"):
        validate_wheel_candidate_snapshot(
            raw_tampered, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
        )

    # 2. Update content_sha256 only (keep old snapshot_hash) -> snapshot_hash / binding mismatch.
    content_only = deepcopy(valid_snapshot)
    content_only["ordinary_put_claims"] = []
    content_only.pop("content_sha256")
    content_only["content_sha256"] = canonical_sha256(content_only)
    with pytest.raises(WheelCandidateSnapshotError, match="input hash mismatch"):
        validate_wheel_candidate_snapshot(
            content_only, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
        )

    # 3. Delete ordinary_put_claims key from a sealed snapshot -> fails content_sha256 and snapshot_hash.
    deleted_raw = deepcopy(valid_snapshot)
    deleted_raw.pop("ordinary_put_claims")
    with pytest.raises(WheelCandidateSnapshotError, match="content hash mismatch"):
        validate_wheel_candidate_snapshot(
            deleted_raw, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
        )
    deleted_content_only = deepcopy(deleted_raw)
    deleted_content_only.pop("content_sha256")
    deleted_content_only["content_sha256"] = canonical_sha256(deleted_content_only)
    with pytest.raises(WheelCandidateSnapshotError, match="input hash mismatch"):
        validate_wheel_candidate_snapshot(
            deleted_content_only, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
        )

    # 4. Schema violations (even when snapshot_hash & content_sha256 are recomputed).
    invalid_claims_cases: list[Any] = [
        None,
        {"claim_id": "not-a-list"},
        [{k: v for k, v in base_claim.items() if k != "strike"}],
        [{**base_claim, "cash_reservation_amount": 1.0}],
        [{**base_claim, "account": "other_acct"}],
        [{**base_claim, "strategy_family": "wheel"}],
        [{**base_claim, "currency": "EUR"}],
        [{**base_claim, "strike": 0.0}],
        [{**base_claim, "strike": True}],
        [{**base_claim, "multiplier": 100.0}],
        [{**base_claim, "multiplier": True}],
        [{**base_claim, "requested_contracts": 0}],
        [{**base_claim, "requested_contracts": True}],
        [base_claim, dict(base_claim)],  # duplicate claim_id
    ]
    for bad_claims in invalid_claims_cases:
        bad_snap = deepcopy(valid_snapshot)
        bad_snap["ordinary_put_claims"] = bad_claims
        bad_snap = _resign_wheel_snapshot(bad_snap)
        with pytest.raises(WheelCandidateSnapshotError):
            validate_wheel_candidate_snapshot(
                bad_snap, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
            )
        with pytest.raises(ValueError):
            ledger_api.create_wheel_intent(
                env["repo"],
                **{
                    **env["request"],
                    "candidate_snapshot": bad_snap,
                    "expected_snapshot_hash": bad_snap["snapshot_hash"],
                },
                apply_changes=False,
            )

    # 5. Valid-schema tampering of ordinary_put_claims with re-signed snapshot_hash + content_sha256:
    # passes snapshot validation, then MUST be rejected by capacity_identity_hash during revalidation!
    for tampered_claims in (
        [],
        [{**base_claim, "strike": 110.0}],
        [{**base_claim, "requested_contracts": 2}],
    ):
        forged = deepcopy(valid_snapshot)
        forged["ordinary_put_claims"] = tampered_claims
        forged = _resign_wheel_snapshot(forged)
        validate_wheel_candidate_snapshot(
            forged, expected_run_id="e2e-tamper-claims", expected_account="acct_a"
        )
        with pytest.raises(ValueError, match="facts changed|no longer has cash capacity"):
            ledger_api.create_wheel_intent(
                env["repo"],
                **{
                    **env["request"],
                    "candidate_snapshot": forged,
                    "expected_snapshot_hash": forged["snapshot_hash"],
                },
                apply_changes=False,
            )


def test_e2e_revalidation_rejects_cash_collateral_intent_fx_and_reservation_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cash, ledger collateral, active Wheel Put intent, FX, and reservation tampering are all rejected."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-drift-checks",
        cash_usd=25_000.0,
        ordinary_put_candidates=[_ordinary_msft_put_candidate(strike=120.0, contracts=1)],
        second_put_symbol="AMD",
    )
    repo = env["repo"]
    base_req = env["request"]

    # Baseline unchanged succeeds in preview.
    assert ledger_api.create_wheel_intent(repo, **base_req, apply_changes=False)["status"] == "planned"

    # (a) Cash changed (both insufficient cash and altered cash hash).
    for new_cash, pattern in ((15_000.0, "no longer has cash capacity"), (26_000.0, "facts changed")):
        req_cash = deepcopy(base_req)
        req_cash["capacity_fact"]["cash_evidence"]["cash_by_currency"] = {"USD": new_cash}
        with pytest.raises(ValueError, match=pattern):
            ledger_api.create_wheel_intent(repo, **req_cash, apply_changes=False)

    # (b) FX rate changed.
    req_fx = deepcopy(base_req)
    req_fx["capacity_fact"]["fx_snapshot"]["rates"]["USDCNY"] = 7.35
    with pytest.raises(ValueError, match="facts changed"):
        ledger_api.create_wheel_intent(repo, **req_fx, apply_changes=False)

    # (c) Reservation amount / currency / contracts tampering on candidate.
    for mutate, pattern in (
        (lambda c: c.update(cash_reservation_currency="HKD"), "cash capacity|facts changed|reservation|content hash"),
        (lambda c: c.update(granted_contracts=2), "no longer has cash capacity|insufficient|allocation|granted|content hash"),
        (lambda c: c.update(strike=99.0), "facts changed|reservation|allocation|amount|content hash"),
    ):
        req_res = deepcopy(base_req)
        cand = next(
            b["final_candidate"]
            for b in req_res["candidate_snapshot"]["batches"]
            if b["wheel_branch_id"] == env["branch"]["wheel_branch_id"]
        )
        mutate(cand)
        with pytest.raises(ValueError, match=pattern):
            ledger_api.create_wheel_intent(repo, **req_res, apply_changes=False)

    # (d) Active Wheel Put intent added on second branch (AMD) changes active_wheel_put_intents -> rejected.
    model = build_wheel_read_model(
        repo, "acct_a", base_req["as_of_ms"],
        monitoring_readiness={"monitoring_gate": "enabled"}, market="us",
    )
    amd_branch = next(
        row for row in model["wheel_branches"] if row["symbol"] == "AMD" and row["direction"] == "put"
    )
    from domain.domain.wheel import build_wheel_event

    competing_intent = build_wheel_event(
        event_id="competing-amd-put-intent",
        account="acct_a",
        wheel_branch_id=amd_branch["wheel_branch_id"],
        lot_id=None,
        event_type="wheel_put_intent_created",
        occurred_at_ms=base_req["as_of_ms"] - 500,
        recorded_at_ms=base_req["as_of_ms"] - 500,
        intent_id="amd-intent-1",
        payload={
            "schema_version": "wheel_put_intent_created.v1",
            "market": "us",
            "request_id": "amd-req-1",
            "actor": "other",
            "final_candidate_id": "amd-cand-1",
            "snapshot_hash": "e" * 64,
            "batch_generation_hash": amd_branch["batch_generation_hash"],
            "capacity_identity_hash": "f" * 64,
            "symbol": "AMD",
            "strike": 50.0,
            "expiration_ymd": "2099-12-18",
            "contracts": 1,
            "multiplier": 100,
            "cash_reservation_currency": "USD",
            "cash_reservation_amount": 5_000.0,
            "expires_at_ms": base_req["as_of_ms"] + 3_600_000,
        },
    )
    with repo._writer_connection(begin_immediate=True) as conn:
        assert repo.append_wheel_event_once(competing_intent, conn=conn)
    with pytest.raises(ValueError, match="facts changed|no longer has cash capacity"):
        ledger_api.create_wheel_intent(repo, **base_req, apply_changes=False)

    # (e) New open short put lot (collateral change) in a fresh repo -> rejected.
    env_col = _run_real_wheel_put_scan_and_seal(
        tmp_path / "collateral",
        monkeypatch,
        run_id="e2e-collateral-change",
        cash_usd=25_000.0,
        ordinary_put_candidates=[_ordinary_msft_put_candidate(strike=120.0, contracts=1)],
    )
    persist_manual_open_event(
        env_col["repo"],
        broker="富途",
        account="acct_a",
        symbol="AAPL",
        option_type="put",
        side="short",
        contracts=1,
        currency="USD",
        strike=50,
        multiplier=100,
        expiration_ymd="2099-12-18",
        premium_per_share=1.0,
        opened_at_ms=env_col["request"]["as_of_ms"] - 100,
        request_id="new-short-put-collateral",
    )
    with pytest.raises(ValueError, match="facts changed|no longer has cash capacity"):
        ledger_api.create_wheel_intent(env_col["repo"], **env_col["request"], apply_changes=False)


def test_cli_and_agent_entries_e2e_nonempty_ordinary_csp_and_reject_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both CLI and Agent entries succeed on real non-empty ordinary CSP snapshots and reject legacy ones."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="e2e-cli-agent",
        cash_usd=25_000.0,
        ordinary_put_candidates=[_ordinary_msft_put_candidate(strike=120.0, contracts=1)],
    )
    repo = env["repo"]
    cfg = env["cfg"]
    config_path = env["config_path"]
    branch = env["branch"]
    snapshot = env["snapshot"]
    final_candidate = env["final_candidate"]
    resolved = env["resolved"]
    as_of_ms = env["request"]["as_of_ms"]

    # CLI entry
    monkeypatch.setattr(wheel_cli, "_open_runtime", lambda *_a, **_k: (config_path, cfg, repo))
    monkeypatch.setattr(wheel_cli, "_now_ms", lambda: as_of_ms)
    monkeypatch.setattr(wheel_cli, "resolve_wheel_config", lambda *_a, **_k: resolved)
    cli_args = wheel_cli.parse_args(
        [
            "intent",
            "create",
            "--config-key",
            "us",
            "--account",
            "acct_a",
            "--wheel-branch-id",
            branch["wheel_branch_id"],
            "--direction",
            "put",
            "--expected-batch-generation-hash",
            branch["batch_generation_hash"],
            "--run-id",
            "e2e-cli-agent",
            "--final-candidate-id",
            final_candidate["final_candidate_id"],
            "--expected-snapshot-hash",
            snapshot["snapshot_hash"],
            "--expires-at-ms",
            str(as_of_ms + 3_600_000),
            "--request-id",
            "cli-req-1",
            "--actor",
            "cli-tester",
        ]
    )
    cli_result = wheel_cli.execute(cli_args)
    assert cli_result["status"] == "planned"
    assert cli_result["direction"] == "put"

    # Agent tool entry
    monkeypatch.setattr(
        agent_positions, "_wheel_runtime", lambda _p: (config_path, cfg, repo, {})
    )
    monkeypatch.setattr(agent_positions, "_wheel_now_ms", lambda _p: as_of_ms)
    monkeypatch.setattr(agent_positions, "resolve_wheel_config", lambda *_a, **_k: resolved)
    agent_payload = {
        "config_key": "us",
        "account": "acct_a",
        "action": "create",
        "direction": "put",
        "wheel_branch_id": branch["wheel_branch_id"],
        "expected_batch_generation_hash": branch["batch_generation_hash"],
        "run_id": "e2e-cli-agent",
        "final_candidate_id": final_candidate["final_candidate_id"],
        "expected_snapshot_hash": snapshot["snapshot_hash"],
        "expires_at_ms": as_of_ms + 3_600_000,
        "request_id": "agent-req-1",
        "actor": "agent-tester",
        "apply": False,
    }
    agent_result, _warnings, _meta = agent_positions.WHEEL_INTENT_TOOL.call(agent_payload)
    assert agent_result["status"] == "planned"
    assert agent_result["direction"] == "put"

    # Overwrite snapshot on disk with legacy snapshot missing ordinary_put_claims -> both CLI and Agent reject!
    legacy_snap = deepcopy(snapshot)
    legacy_snap.pop("ordinary_put_claims")
    legacy_snap = _resign_wheel_snapshot(legacy_snap)
    snap_path = (
        tmp_path
        / "output_runs"
        / "e2e-cli-agent"
        / "accounts"
        / "acct_a"
        / "state"
        / WHEEL_CANDIDATE_SNAPSHOT_FILE
    )
    snap_path.write_text(
        json.dumps(legacy_snap, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    cli_legacy_args = wheel_cli.parse_args(
        [
            "intent",
            "create",
            "--config-key",
            "us",
            "--account",
            "acct_a",
            "--wheel-branch-id",
            branch["wheel_branch_id"],
            "--direction",
            "put",
            "--expected-batch-generation-hash",
            branch["batch_generation_hash"],
            "--run-id",
            "e2e-cli-agent",
            "--final-candidate-id",
            final_candidate["final_candidate_id"],
            "--expected-snapshot-hash",
            legacy_snap["snapshot_hash"],
            "--expires-at-ms",
            str(as_of_ms + 3_600_000),
            "--request-id",
            "cli-legacy-req",
            "--actor",
            "cli-tester",
        ]
    )
    with pytest.raises(ValueError, match="ordinary_put_claims"):
        wheel_cli.execute(cli_legacy_args)
    with pytest.raises(AgentToolError, match="ordinary_put_claims"):
        agent_positions.WHEEL_INTENT_TOOL.call(
            {
                **agent_payload,
                "expected_snapshot_hash": legacy_snap["snapshot_hash"],
                "request_id": "agent-legacy-req",
            }
        )


def test_call_only_snapshot_and_intent_remain_compatible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Call-only snapshots omit ordinary_put_claims and preserve full Call seal/load/intent compatibility."""
    from domain.domain.portfolio_scope import portfolio_scope_id
    from src.application.opening_candidate_snapshot import strategy_policy_hash
    from tests.test_wheel_candidate_snapshot import _batch, _dependencies, _scope
    from tests.test_wheel_workflows import _assign_short_put

    repo, _, stock_id = _assign_short_put(tmp_path, wheel_start_enabled=True)
    branch = build_wheel_read_model(repo, "lx", 5_000, market="us")["wheel_branches"][0]
    assert branch["direction"] == "call"

    call_batch = _batch(final=True)
    call_batch["stock_lot_id"] = stock_id
    call_batch["wheel_branch_id"] = branch["wheel_branch_id"]
    call_batch["batch_generation_hash"] = branch["batch_generation_hash"]
    call_batch["final_candidate"]["stock_lot_id"] = stock_id
    call_batch["final_candidate"]["wheel_branch_id"] = branch["wheel_branch_id"]
    call_batch["final_candidate"]["strike"] = 110
    call_batch["final_candidate"]["expiration"] = "2099-09-18"
    call_batch["final_candidate"]["capacity_identity_hash"] = "c" * 64
    call_batch["raw_candidates"][0]["stock_lot_id"] = stock_id
    call_batch["raw_candidates"][0]["wheel_branch_id"] = branch["wheel_branch_id"]

    policy_cfg = {"wheel": {"call": {"min_dte": 30}, "put": {"min_dte": 30}}}
    policy_hash = strategy_policy_hash(policy_cfg)
    snapshot = seal_wheel_candidate_snapshot(
        base=tmp_path,
        run_id="call-only-compat",
        account="lx",
        market="us",
        account_config_sha256="a" * 64,
        strategy_policy_sha256=policy_hash,
        dependencies=_dependencies(),
        scope_results=[_scope(direction="call", candidate_count=1)],
        batches=[call_batch],
        run_mode={"scan_mode": "standard", "executable": True},
    )
    assert "ordinary_put_claims" not in snapshot
    loaded = load_wheel_candidate_snapshot(base=tmp_path, run_id="call-only-compat", account="lx")
    assert loaded == snapshot

    observed_at = datetime.now(timezone.utc).isoformat()
    decision = ledger_api.decision_state_snapshot(
        repo,
        account="lx",
        portfolio_scope_id=portfolio_scope_id("lx"),
        source_observed_at=observed_at,
        current_decision_now_ms=5_000,
    )
    coverage_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "capacity_identity_hash": "c" * 64,
        "status": "available",
        "source_observed_at": observed_at,
        "shares_eligible": 100,
        "shares_locked": 0,
        "shares_reserved": 0,
        "shares_available_for_cover": 100,
        "position_evidence": cash_portfolio({"source_observed_at": observed_at}),
        "decision_state_fingerprint": decision["decision_state_fingerprint"],
    }
    descriptor = repo.get_current_wheel_activation_window(market="us", account="lx")
    preview = ledger_api.create_wheel_intent(
        repo,
        candidate_snapshot=loaded,
        current_strategy_policy_sha256=policy_hash,
        account="lx",
        wheel_branch_id=branch["wheel_branch_id"],
        direction="call",
        final_candidate_id="wheel-candidate-1",
        expected_snapshot_hash=loaded["snapshot_hash"],
        expected_batch_generation_hash=branch["batch_generation_hash"],
        expires_at_ms=10_000,
        request_id="call-compat-req",
        actor="tester",
        capacity_fact=coverage_fact,
        new_intent_enabled=True,
        account_configured=True,
        market="us",
        activation_descriptor=descriptor,
        policy_sha256="a" * 64,
        apply_changes=False,
        as_of_ms=5_000,
    )
    assert preview["status"] == "planned"
    assert preview["direction"] == "call"


def test_multi_claim_multi_contract_canonical_order_and_unsorted_rejection(
    tmp_path: Path,
) -> None:
    """Multi-claim ordinary_put_claims with contracts>1 preserves exact counts and rejects unsorted tampering."""
    from domain.domain.risk_capacity import validate_ordinary_put_claims
    from src.application.wheel.capacity import finalize_wheel_put_capacity
    from src.application.ledger.wheel_capacity import revalidate_selected_wheel_put_candidate
    from src.application.exchange_rate_loader import build_converter
    from tests.test_wheel_candidate_snapshot import _dependencies

    opening_puts = [
        {"symbol": "MSFT", "currency": "USD", "strike": 100.0, "multiplier": 100, "allocated_contracts": 2},
        {"symbol": "AAPL", "currency": "USD", "strike": 80.0, "multiplier": 100, "allocated_contracts": 3},
    ]
    # Ordinary claims reserve 2*10_000 + 3*8_000 = 44_000 USD.
    # Cash = 60_000 USD -> remaining = 16_000 USD -> grants 1 contract of NVDA 100P (10_000 USD).
    cash_fact = cash_portfolio(
        {
            "account": "lx",
            "status": "available",
            "cash_authority": {"status": "available", "logical_account": "lx"},
            "cash_authority_hash": "authority-multi",
            "cash_by_currency": {"USD": 60_000.0},
            "cash_secured_by_currency": {},
            "wheel_intent_reservations": [],
            "fx_snapshot": {"rates": {"USDCNY": 7.2}},
        },
        account="lx",
    )
    branch = {
        "account": "lx",
        "symbol": "NVDA",
        "wheel_branch_id": "put-branch-multi",
        "direction": "put",
        "lifecycle_status": "active",
        "phase": "ready",
        "currency": "USD",
        "remaining_contracts": 2,
        "principal_anchor": 22_000.0,
        "batch_generation_hash": "1" * 64,
        "projection_hash": "2" * 64,
        "active_intent_reservations": [],
    }
    scan = {
        "scope_results": [
            {"wheel_branch_id": "put-branch-multi", "symbol": "NVDA", "status": "completed", "reason_code": None}
        ],
        "raw_candidates": {
            "put-branch-multi": [
                {
                    "candidate_id": "cand-nvda-1",
                    "symbol": "NVDA",
                    "currency": "USD",
                    "strike": 100.0,
                    "multiplier": 100,
                    "contracts": 1,
                    "accepted": True,
                    "cash_reservation_currency": "USD",
                    "cash_reservation_amount": 10_000.0,
                }
            ]
        },
        "capacity_claims": [
            {
                "claim_id": "wheel:put:put-branch-multi",
                "strategy_family": "wheel",
                "direction": "put",
                "wheel_branch_id": "put-branch-multi",
                "account": "lx",
                "symbol": "NVDA",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 2,
            }
        ],
    }
    converter = build_converter(usd_per_cny_exchange_rate=1.0 / 7.2, cny_per_hkd_exchange_rate=0.92)
    finalized = finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model={"account": "lx", "wheel_branches": [branch]},
        wheel_scan=scan,
        opening_put_candidates=opening_puts,
        cash_capacity_fact=cash_fact,
        exchange_rate_converter=converter,
    )
    assert len(finalized["ordinary_put_claims"]) == 2
    by_sym = {c["symbol"]: c for c in finalized["ordinary_put_claims"]}
    assert by_sym["MSFT"]["requested_contracts"] == 2
    assert by_sym["AAPL"]["requested_contracts"] == 3
    final_cand = finalized["batches"][0]["final_candidate"]
    assert final_cand is not None
    assert final_cand["granted_contracts"] == 1

    sealed = seal_wheel_candidate_snapshot(
        base=tmp_path,
        run_id="multi-claim-run",
        account="lx",
        market="us",
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=_dependencies(),
        scope_results=finalized["scope_results"],
        batches=finalized["batches"],
        capacity_allocations=finalized["allocations"],
        ordinary_put_claims=finalized["ordinary_put_claims"],
        run_mode={"scan_mode": "standard", "executable": True},
    )
    loaded = load_wheel_candidate_snapshot(base=tmp_path, run_id="multi-claim-run", account="lx")
    assert loaded["ordinary_put_claims"] == validate_ordinary_put_claims(
        finalized["ordinary_put_claims"], account="lx"
    )

    # Revalidation with the sealed ordinary_put_claims succeeds and preserves exact hash & grant!
    reval = revalidate_selected_wheel_put_candidate(
        cash_capacity_fact=cash_fact,
        final_candidate=final_cand,
        ordinary_put_claims=loaded["ordinary_put_claims"],
        exchange_rate_converter=converter,
    )
    assert reval["granted_contracts"] == 1
    assert reval["capacity_identity_hash"] == final_cand["capacity_identity_hash"]

    # Reversing canonical order in sealed snapshot (even re-signed) is rejected by schema canonical check.
    unsorted = deepcopy(loaded)
    unsorted["ordinary_put_claims"] = list(reversed(loaded["ordinary_put_claims"]))
    unsorted = _resign_wheel_snapshot(unsorted)
    with pytest.raises(WheelCandidateSnapshotError, match="canonical"):
        validate_wheel_candidate_snapshot(
            unsorted, expected_run_id="multi-claim-run", expected_account="lx"
        )


def test_r1_co_tampered_granted_contracts_and_amount_rejected_even_with_ample_cash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1: Co-tampering granted_contracts=2 and cash_reservation_amount=20000 must fail even with ample cash."""
    env = _run_real_wheel_put_scan_and_seal(
        tmp_path,
        monkeypatch,
        run_id="r1-ample-cash",
        cash_usd=35_000.0,
        ordinary_put_candidates=[_ordinary_msft_put_candidate(strike=120.0, contracts=1)],
    )
    repo = env["repo"]
    base_req = env["request"]
    branch_id = env["branch"]["wheel_branch_id"]
    events_before = repo.list_wheel_events(account="acct_a")

    # Normal path with ample cash (35k - 12k MSFT = 23k free >= 20k) succeeds in preview.
    preview_ok = ledger_api.create_wheel_intent(repo, **base_req, apply_changes=False)
    assert preview_ok["status"] == "planned"
    assert repo.list_wheel_events(account="acct_a") == events_before

    # Case 1 (Variant A): Co-tamper final_candidate (granted_contracts=2, cash_reservation_amount=20000)
    # keeping original capacity_identity_hash, batch.granted_contracts=1, original allocation=1/10000,
    # and branch remaining_contracts=1, with ample cash (23k free >= 20k).
    req_cand_tamper = deepcopy(base_req)
    batch_1 = next(
        b for b in req_cand_tamper["candidate_snapshot"]["batches"]
        if b["wheel_branch_id"] == branch_id and b["direction"] == "put"
    )
    batch_1["final_candidate"]["granted_contracts"] = 2
    batch_1["final_candidate"]["cash_reservation_amount"] = 20_000.0
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="content hash|allocation|granted|contracts|remaining"):
            ledger_api.create_wheel_intent(repo, **req_cand_tamper, apply_changes=apply_changes)
    assert repo.list_wheel_events(account="acct_a") == events_before

    # Case 2 (Variant B): Co-tamper final_candidate=2/20000 AND batch.granted_contracts=2 AND
    # re-sign BOTH snapshot_hash and content_sha256, while keeping original allocation=1/10000
    # and capacity_allocations=1/10000 -> rejected by snapshot validator AND create_wheel_intent!
    req_batch_resigned = deepcopy(base_req)
    snap_b = req_batch_resigned["candidate_snapshot"]
    batch_b = next(
        b for b in snap_b["batches"]
        if b["wheel_branch_id"] == branch_id and b["direction"] == "put"
    )
    batch_b["granted_contracts"] = 2
    batch_b["final_candidate"]["granted_contracts"] = 2
    batch_b["final_candidate"]["cash_reservation_amount"] = 20_000.0
    snap_b = _resign_wheel_snapshot(snap_b)
    with pytest.raises(WheelCandidateSnapshotError, match="allocation"):
        validate_wheel_candidate_snapshot(
            snap_b, expected_run_id="r1-ample-cash", expected_account="acct_a"
        )
    req_batch_resigned["candidate_snapshot"] = snap_b
    req_batch_resigned["expected_snapshot_hash"] = snap_b["snapshot_hash"]
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="original allocation|granted_contracts"):
            ledger_api.create_wheel_intent(repo, **req_batch_resigned, apply_changes=apply_changes)
    assert repo.list_wheel_events(account="acct_a") == events_before

    # Case 3 (Variant C): Co-tamper candidate + batch + allocation + capacity_allocations + re-sign hashes,
    # still exceeding live SQLite branch remaining_contracts=1 with ample cash.
    req_full_tamper = deepcopy(base_req)
    snap_2 = req_full_tamper["candidate_snapshot"]
    batch_2 = next(
        b for b in snap_2["batches"]
        if b["wheel_branch_id"] == branch_id and b["direction"] == "put"
    )
    batch_2["granted_contracts"] = 2
    batch_2["final_candidate"]["granted_contracts"] = 2
    batch_2["final_candidate"]["cash_reservation_amount"] = 20_000.0
    batch_2["allocation"]["granted_contracts"] = 2
    batch_2["allocation"]["cash_reservation_amount"] = 20_000.0
    for alloc in snap_2["capacity_allocations"]:
        if alloc.get("wheel_branch_id") == branch_id and alloc.get("direction") == "put":
            alloc["granted_contracts"] = 2
            alloc["cash_reservation_amount"] = 20_000.0
    snap_2 = _resign_wheel_snapshot(snap_2)
    req_full_tamper["candidate_snapshot"] = snap_2
    req_full_tamper["expected_snapshot_hash"] = snap_2["snapshot_hash"]
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="remaining|available shares|insufficient"):
            ledger_api.create_wheel_intent(repo, **req_full_tamper, apply_changes=apply_changes)
    assert repo.list_wheel_events(account="acct_a") == events_before

    # Case 4 (Variant D): Even if live branch had remaining_contracts=2 and cash is ample (35k),
    # Variant B (candidate + batch.granted_contracts=2 re-signed against original allocation=1/10000)
    # must still be rejected by original allocation verification!
    from src.application.ledger import wheel_commands as wc

    orig_branch_fn = wc._wheel_branch
    monkeypatch.setattr(
        wc,
        "_wheel_branch",
        lambda *a, **k: {
            **orig_branch_fn(*a, **k),
            "remaining_contracts": 2,
            "coverage": {
                **orig_branch_fn(*a, **k)["coverage"],
                "target_shares": 200,
                "available_shares": 200,
            },
        },
    )
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="original allocation|granted_contracts"):
            ledger_api.create_wheel_intent(repo, **req_batch_resigned, apply_changes=apply_changes)
    assert repo.list_wheel_events(account="acct_a") == events_before
    monkeypatch.setattr(wc, "_wheel_branch", orig_branch_fn)

    # Case 5: Normal apply writes exactly 1 contract / 10_000 USD.
    created = ledger_api.create_wheel_intent(repo, **base_req, apply_changes=True)
    assert created["status"] == "created"
    assert created["write_applied"] is True
    created_event = next(
        ev for ev in repo.list_wheel_events(account="acct_a") if ev["event_id"] == created["event_id"]
    )
    assert created_event["payload"]["contracts"] == 1
    assert created_event["payload"]["cash_reservation_amount"] == 10_000.0
    assert created_event["payload"]["cash_reservation_currency"] == "USD"
