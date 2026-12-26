"""Offline parity tests covering all 43 Stage 2 public capabilities, exclusion of internal tools, and 3-stage execution_stages counterexamples."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.agent_tools import materialization_impl
from src.application.config_yaml_init import init_yaml_config
from src.application.ledger.api import open_position_ledger_from_runtime_config
from src.application.multi_account_tick import TickExecutionResult
from src.infrastructure.decision_history_sqlite import DecisionHistoryStore
from src.interfaces.cli import main as cli_main
from src.interfaces.cli import run_ops as run_ops_mod

REPO = Path(__file__).resolve().parents[1]
HMAC_ENV = "OM_INBOUND_OPERATION_HMAC_KEY"


def _seed_inst(tmp_path: Path, *, account: str = "lx") -> tuple[Path, Path, Path]:
    root = tmp_path / "inst"
    root.mkdir(parents=True, exist_ok=True)
    source = root / "config.yaml"
    init_yaml_config(
        account_label=account,
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=root,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "both", "csp_max_strike": 100, "cc_min_strike": 150}},
    )
    cfg_us = root / "config.us.json"
    return root, source, cfg_us


def _seed_ledger_events(root: Path, cfg_us: Path, *, count: int = 5) -> None:
    from tests.ledger_legacy_helpers import LegacyTradeEvent as TradeEvent

    cfg = json.loads(cfg_us.read_text(encoding="utf-8"))
    _data_cfg, repo = open_position_ledger_from_runtime_config(base=root, cfg=cfg, config_path=cfg_us, runtime_root=root)
    for idx in range(count):
        repo.upsert_trade_event(
            TradeEvent(
                event_id=f"evt-{idx:03d}",
                source_type="manual_trade_event",
                source_name="cli_test",
                broker="富途",
                account="lx",
                symbol="NVDA",
                option_type="put",
                side="sell",
                position_effect="open",
                contracts=1,
                price=2.5 + idx * 0.1,
                strike=100.0,
                multiplier=100,
                expiration_ymd="2027-01-15",
                currency="USD",
                trade_time_ms=1766000000000 + idx * 1000,
                order_id=None,
                multiplier_source="payload",
                raw_payload={"source": "test"},
            )
        )


def test_candidates_query_rank_explain_and_filter_explain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _source, cfg_us = _seed_inst(tmp_path)
    custom_cfg = root / "custom.us.json"
    custom_cfg.write_text(cfg_us.read_text(encoding="utf-8"), encoding="utf-8")

    # 1. `candidates query`: explicit non-default config name, live + closed-market reference, normalize_queries rejection.
    seen_calls: list[dict[str, Any]] = []

    from src.application import option_candidates as opt_cand_mod
    from src.interfaces.cli import candidate_ops as candidate_ops_mod

    def fake_option_candidates_tool(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        queries = opt_cand_mod.normalize_queries(payload)
        ctx = opt_cand_mod._context.get()
        seen_calls.append({"queries": queries, "context": ctx})
        return (
            {
                "status": "ok",
                "market_state": "CLOSED" if queries[0].get("symbol") == "CLOSED_REF" else "OPEN",
                "queries": queries,
                "results": [{"symbol": queries[0]["symbol"], "strategy": queries[0]["strategy"], "candidates": []}],
            },
            [],
            {"read_only": True},
        )

    monkeypatch.setattr(candidate_ops_mod, "option_candidates_tool", fake_option_candidates_tool)

    rc_q = cli_main.main([
        "candidates", "query",
        "--config-path", str(custom_cfg),
        "--symbol", "NVDA",
        "--strategy", "short_put",
        "--strike", "100",
        "--json",
    ])
    assert rc_q == 0
    q_env = json.loads(capsys.readouterr().out)
    assert q_env["ok"] is True
    assert q_env["data"]["results"][0]["symbol"] == "NVDA"
    assert len(seen_calls) == 1
    assert seen_calls[0]["context"] is not None
    assert any(Path(p).name == "custom.us.json" for p in (seen_calls[0]["context"].config_paths or ()))

    # Bad query rejected by normalize_queries (invalid strategy).
    rc_bad_q = cli_main.main([
        "candidates", "query",
        "--config-path", str(custom_cfg),
        "--queries-json", json.dumps([{"symbol": "NVDA", "strategy": "not_a_strategy"}]),
        "--json",
    ])
    assert rc_bad_q == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 2. `candidates rank-explain` & `filter-explain`: out-of-scope account rejected, valid alias succeeds.
    rc_oob_rank = cli_main.main([
        "candidates", "rank-explain",
        "--config-path", str(custom_cfg),
        "--account", "not_configured_acct",
        "--symbol", "NVDA",
        "--json",
    ])
    assert rc_oob_rank == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    rc_oob_filter = cli_main.main([
        "candidates", "filter-explain",
        "--config-path", str(custom_cfg),
        "--account", "not_configured_acct",
        "--symbol", "NVDA",
        "--json",
    ])
    assert rc_oob_filter == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    monkeypatch.setattr(
        candidate_ops_mod,
        "_candidate_rank_explain_tool",
        lambda payload: ({"account": payload.get("account"), "symbol": payload.get("symbol"), "explained": True}, [], {"read_only": True}),
    )
    rc_rank_ok = cli_main.main([
        "candidates", "rank-explain",
        "--config-path", str(custom_cfg),
        "--account", "lx",
        "--symbol", "NVDA",
        "--json",
    ])
    assert rc_rank_ok == 0
    assert json.loads(capsys.readouterr().out)["data"]["explained"] is True

    monkeypatch.setattr(
        candidate_ops_mod,
        "_candidate_filter_explain_tool",
        lambda payload: ({"account": payload.get("account"), "symbol": payload.get("symbol"), "filtered": True}, [], {"read_only": True}),
    )
    rc_filt_ok = cli_main.main([
        "candidates", "filter-explain",
        "--config-path", str(custom_cfg),
        "--account", "lx",
        "--symbol", "NVDA",
        "--json",
    ])
    assert rc_filt_ok == 0
    assert json.loads(capsys.readouterr().out)["data"]["filtered"] is True


def test_decision_history_read_scope_and_cursor_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _source, cfg_us = _seed_inst(tmp_path)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv(HMAC_ENV, "test-hmac-secret-key-for-stage2-001")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    # Seed two decisions in isolated SQLite via real repository persistence helper.
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success
    from test_daily_decision_brief_repository_v2 import _action, _brief

    scope = {"futu_account_id": "12345", "trade_env": "REAL"}
    for idx in range(2):
        source = _brief(run_id=f"dec-{idx}", account="lx", actions=[{**_action(symbol="NVDA"), "account": "lx"}])
        source["decision_scope"] = scope
        persist_daily_decision_brief_success(base=root, brief=source)

    # 1. Valid read + paging (limit=1 returns next_cursor).
    rc_p1 = cli_main.main([
        "decision-history", "read",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--market", "US",
        "--start-date", "2026-07-01",
        "--end-date", "2026-07-31",
        "--limit", "1",
        "--json",
    ])
    assert rc_p1 == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["ok"] is True
    assert len(p1["data"]["rows"]) == 1
    cursor = p1["data"]["next_cursor"]
    assert cursor

    # 2. Next page succeeds with same selectors.
    rc_p2 = cli_main.main([
        "decision-history", "read",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--market", "US",
        "--start-date", "2026-07-01",
        "--end-date", "2026-07-31",
        "--limit", "1",
        "--cursor", cursor,
        "--json",
    ])
    assert rc_p2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["ok"] is True
    assert len(p2["data"]["rows"]) == 1

    # 3. Cross-scope cursor (changing symbol/date filter) is rejected.
    rc_bad_cursor = cli_main.main([
        "decision-history", "read",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--market", "US",
        "--start-date", "2026-07-01",
        "--end-date", "2026-07-31",
        "--symbol", "AAPL",
        "--cursor", cursor,
        "--json",
    ])
    assert rc_bad_cursor == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 4. Out-of-scope account or trade_env is rejected with SCOPE_DENIED.
    for bad_args in (
        ["--account", "other_acct", "--market", "US"],
        ["--account", "lx", "--market", "HK"],
        ["--account", "lx", "--market", "US", "--trade-env", "SIMULATE"],
    ):
        rc_oob = cli_main.main([
            "decision-history", "read",
            "--config-path", str(cfg_us),
            "--runtime-root", str(root),
            *bad_args,
            "--start-date", "2026-12-01",
            "--end-date", "2026-12-31",
            "--json",
        ])
        assert rc_oob == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "SCOPE_DENIED"


def test_option_positions_events_dual_mode_assigned_stock_attribution_and_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _source, cfg_us = _seed_inst(tmp_path)
    _seed_ledger_events(root, cfg_us, count=5)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.delenv(HMAC_ENV, raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    # 1. Legacy default `option-positions events` returns bare JSON array WITHOUT needing HMAC signing key!
    rc_leg = cli_main.main([
        "option-positions", "events",
        "--runtime-root", str(root),
        "--json",
    ])
    assert rc_leg == 0
    leg_out = json.loads(capsys.readouterr().out)
    assert isinstance(leg_out, list)
    assert len(leg_out) == 5

    # Reject paged-only flags when --paged is omitted.
    rc_no_paged = cli_main.main([
        "option-positions", "events",
        "--runtime-root", str(root),
        "--include-total",
        "--json",
    ])
    assert rc_no_paged == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    # 2. Explicit `--paged` WITHOUT HMAC signing key returns DEPENDENCY_MISSING (not bare array).
    rc_no_key = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--limit", "2",
        "--json",
    ])
    assert rc_no_key == 2
    no_key_env = json.loads(capsys.readouterr().out)
    assert no_key_env["ok"] is False
    assert no_key_env["error"]["code"] == "DEPENDENCY_MISSING"

    # 3. With HMAC key: `--paged` first page, next page, >20 rejected, query change invalidates cursor.
    from src.application.secret_store import reset_default_secret_provider
    monkeypatch.setenv(HMAC_ENV, "test-hmac-secret-key-for-stage2-002")
    reset_default_secret_provider()

    rc_p1 = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--limit", "2",
        "--include-total",
        "--json",
    ])
    assert rc_p1 == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["ok"] is True
    assert len(p1["data"]["rows"]) == 2
    next_cursor = p1["data"]["next_cursor"]
    assert next_cursor

    rc_p2 = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--limit", "2",
        "--cursor", next_cursor,
        "--json",
    ])
    assert rc_p2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["ok"] is True
    assert len(p2["data"]["rows"]) == 2

    # Limit > 20 rejected.
    rc_over = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--limit", "25",
        "--json",
    ])
    assert rc_over == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Changing query filter invalidates cursor.
    rc_drift = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--symbol", "AAPL",
        "--limit", "2",
        "--cursor", next_cursor,
        "--json",
    ])
    assert rc_drift == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 4. `assigned-stock`, `attribution`, and `list` extended filters execute through application layer.
    rc_as = cli_main.main([
        "option-positions", "assigned-stock",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--json",
    ])
    assert rc_as == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc_attr = cli_main.main([
        "option-positions", "attribution",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--json",
    ])
    assert rc_attr == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc_list_ext = cli_main.main([
        "option-positions", "list",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--symbol", "NVDA",
        "--json",
    ])
    assert rc_list_ext == 0
    list_env = json.loads(capsys.readouterr().out)
    assert list_env["ok"] is True


def test_remaining_stage2_capabilities_and_internal_tools_excluded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, source, cfg_us = _seed_inst(tmp_path)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv(HMAC_ENV, "test-hmac-secret-key-for-stage2-003")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    # 1. `runs --scoped` & `logs --scoped` reject legacy flags.
    rc_runs_bad = cli_main.main(["runs", "--scoped", "--runs-root", str(root), "--json"])
    assert rc_runs_bad == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    rc_logs_bad = cli_main.main(["logs", "--scoped", "--kind", "audit", "--json"])
    assert rc_logs_bad == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    rc_logs_bad2 = cli_main.main(["logs", "--scoped", "--lines", "10", "--json"])
    assert rc_logs_bad2 == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    # 2. `quality status` with multi-account/multi-dataset artifact: verify --account / --market / --dataset-id filtered recomputation!
    from src.application.quality.model import dataset_status
    from src.application.quality.service import OMQualityService

    OMQualityService().artifact_repository.write_atomic(
        {
            "schema_version": "investment.quality_status.v1",
            "producer": {
                "service": "options-monitor",
                "producer_version": "test",
                "policy_version": "quality-policy-v1",
                "instance_id": "test-redacted",
            },
            "observed_at_utc": "2026-12-23T00:00:00Z",
            "runtime": {
                "status": "degraded",
                "as_of_utc": "2026-12-23T00:00:00Z",
                "checks": [
                    {
                        "check_id": "CHK_LX_US",
                        "status": "pass",
                        "severity": "info",
                        "observed_at_utc": "2026-12-23T00:00:00Z",
                        "reason_code": "OK",
                        "message": "ok",
                        "evidence_refs": [],
                        "scope": {"account": "lx", "market": "us"},
                    },
                    {
                        "check_id": "CHK_OTHER_HK",
                        "status": "fail",
                        "severity": "blocking",
                        "observed_at_utc": "2026-12-23T00:00:00Z",
                        "reason_code": "STALE_QUOTE",
                        "message": "other account degraded",
                        "evidence_refs": [],
                        "scope": {"account": "acct2", "market": "hk"},
                    },
                ],
            },
            "datasets": [
                dataset_status(
                    dataset_id="om.option_positions",
                    scope={"account": "lx", "market": "us"},
                    status="trusted",
                    as_of_utc="2026-12-23T00:00:00Z",
                    checks=[
                        {
                            "check_id": "DS_CHK_LX",
                            "status": "pass",
                            "severity": "info",
                            "observed_at_utc": "2026-12-23T00:00:00Z",
                            "reason_code": "OK",
                            "message": "ok",
                            "evidence_refs": [],
                            "scope": {"account": "lx", "market": "us"},
                        }
                    ],
                ),
                dataset_status(
                    dataset_id="om.close_advice",
                    scope={"account": "acct2", "market": "hk"},
                    status="untrusted",
                    as_of_utc="2026-12-23T00:00:00Z",
                    checks=[
                        {
                            "check_id": "DS_CHK_OTHER",
                            "status": "fail",
                            "severity": "blocking",
                            "observed_at_utc": "2026-12-23T00:00:00Z",
                            "reason_code": "MISSING_DATA",
                            "message": "untrusted",
                            "evidence_refs": [],
                            "scope": {"account": "acct2", "market": "hk"},
                        }
                    ],
                ),
            ],
            "incidents": [],
        }
    )
    rc_qual = cli_main.main([
        "quality", "status",
        "--runtime-root", str(root),
        "--account", "lx",
        "--market", "us",
        "--dataset-id", "om.option_positions",
        "--json",
    ])
    assert rc_qual == 0
    qual_env = json.loads(capsys.readouterr().out)
    assert qual_env["schema_version"] == "investment.quality_status.v1"
    # Filtered recomputation drops acct2/hk failure & om.close_advice -> runtime status recomputed as healthy!
    assert qual_env["runtime"]["status"] == "healthy"
    assert [c["check_id"] for c in qual_env["runtime"]["checks"]] == ["CHK_LX_US"]
    assert [d["dataset_id"] for d in qual_env["datasets"]] == ["om.option_positions"]

    # 3. `bot timeline`: missing session triple rejected; valid triple succeeds.
    rc_tl_bad = cli_main.main(["bot", "timeline", "--runtime-root", str(root), "--json"])
    assert rc_tl_bad == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    rc_tl_ok = cli_main.main([
        "bot", "timeline",
        "--runtime-root", str(root),
        "--channel", "local",
        "--sender-id", "u1",
        "--conversation-id", "c1",
        "--json",
    ])
    assert rc_tl_ok == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 4. `receipts read`, `notify perception`, `scheduler status`, `scheduler tasks`.
    rc_rec = cli_main.main([
        "receipts", "read",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--json",
    ])
    assert rc_rec == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc_np = cli_main.main([
        "notify", "perception",
        "--runtime-root", str(root),
        "--limit", "5",
        "--json",
    ])
    assert rc_np == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc_ss = cli_main.main(["scheduler", "status", "--config-path", str(cfg_us), "--json"])
    assert rc_ss == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    rc_st = cli_main.main(["scheduler", "tasks", "--config-path", str(cfg_us), "--json"])
    assert rc_st == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 5. `symbols resolve` & `symbols show`.
    rc_res = cli_main.main(["symbols", "resolve", "700", "--json"])
    assert rc_res == 0
    res_env = json.loads(capsys.readouterr().out)
    assert res_env["ok"] is True
    assert res_env["data"]["canonical_symbol"] == "0700.HK"

    rc_show = cli_main.main(["symbols", "show", "NVDA", "--config-yaml", str(source), "--json"])
    assert rc_show == 0
    show_env = json.loads(capsys.readouterr().out)
    assert show_env["ok"] is True
    assert show_env["data"]["found"] is True

    # 6. `close-advice read` (real persisted CSV), `position-advice read` (real persisted Daily Brief), `portfolio context` (stub ONLY leaf Futu loader), `notify preview`.
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success
    from test_daily_decision_brief_repository_v2 import _action, _brief

    brief_doc = _brief(run_id="brief-stage2-001", account="lx", actions=[{**_action(symbol="NVDA"), "account": "lx"}])
    brief_doc["decision_scope"] = {"futu_account_id": "12345", "trade_env": "REAL"}
    persist_daily_decision_brief_success(base=root, brief=brief_doc)

    from src.application.close_advice_report_manifest import publish_close_advice_report_manifest

    ca_dir = root / "output_shared" / "agent_tools" / "reports"
    ca_dir.mkdir(parents=True, exist_ok=True)
    ca_csv = ca_dir / "close_advice.csv"
    ca_txt = ca_dir / "close_advice.txt"
    ca_ctx = ca_dir / "close_advice_context.json"
    ca_row = {
        "account": "lx",
        "position_lot_id": "lot-ca-1",
        "symbol": "NVDA",
        "side": "short",
        "option_type": "put",
        "expiration": "2027-01-15",
        "strike": 100.0,
        "recommendation_state": "hold",
        "evaluation_status": "evaluated",
        "quote_status": "ok",
        "reason": "within_target",
    }
    ca_csv.write_text(
        "account,position_lot_id,symbol,side,option_type,expiration,strike,recommendation_state,evaluation_status,quote_status,reason\n"
        "lx,lot-ca-1,NVDA,short,put,2027-01-15,100.0,hold,evaluated,ok,within_target\n",
        encoding="utf-8",
    )
    ca_txt.write_text("NVDA hold\n", encoding="utf-8")
    ca_ctx.write_text(json.dumps({"markets_to_run": ["US"]}), encoding="utf-8")
    publish_close_advice_report_manifest(
        csv_path=ca_csv,
        text_path=ca_txt,
        context_path=ca_ctx,
        context={"markets_to_run": ["US"]},
        rows=[ca_row],
        markets_to_run=["US"],
        run_id="brief-stage2-001",
    )
    rc_ca = cli_main.main([
        "close-advice", "read",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--csv-path", str(ca_csv),
        "--account", "lx",
        "--json",
    ])
    assert rc_ca == 0
    ca_env = json.loads(capsys.readouterr().out)
    assert ca_env["ok"] is True
    assert ca_env["data"]["returned_count"] == 1
    assert ca_env["data"]["rows"][0]["symbol"] == "NVDA"

    rc_pa = cli_main.main(["position-advice", "read", "--runtime-root", str(root), "--market", "US", "--account", "lx", "--json"])
    assert rc_pa == 0
    pa_env = json.loads(capsys.readouterr().out)
    assert pa_env["ok"] is True
    assert pa_env["data"]["schema_version"] == "position_advice_read.output.v1"

    rc_npv = cli_main.main(["notify", "preview", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--json"])
    assert rc_npv == 0
    npv_env = json.loads(capsys.readouterr().out)
    assert npv_env.get("ok", True) is True

    # Stub ONLY the leaf Futu loader `load_account_portfolio_context` (NOT `_get_portfolio_context_tool`)!
    from src.application import pipeline_context as pc_mod
    monkeypatch.setattr(
        pc_mod,
        "load_account_portfolio_context",
        lambda *, account, **_kw: {
            "account": account,
            "broker": "富途",
            "cash_by_currency": {"USD": 25000.0},
            "stocks_by_symbol": {},
            "source": "stub",
        },
    )
    rc_pc = cli_main.main(["portfolio", "context", "--config-path", str(cfg_us), "--runtime-root", str(root), "--account", "lx", "--json"])
    assert rc_pc == 0
    pc_env = json.loads(capsys.readouterr().out)
    assert pc_env["ok"] is True
    assert pc_env["data"]["account"] == "lx"

    # 7. `config validate` (both `--source yaml` and `--source runtime --allow-empty-symbols`) & `status --view wheel_activation`.
    rc_val_yaml = cli_main.main(["config", "validate", "--source", "yaml", "--config-yaml", str(source), "--market", "us", "--json"])
    assert rc_val_yaml == 0
    val_yaml_env = json.loads(capsys.readouterr().out)
    assert val_yaml_env["ok"] is True

    empty_rt_cfg = root / "empty.us.json"
    empty_cfg_obj = json.loads(cfg_us.read_text(encoding="utf-8"))
    empty_cfg_obj["symbols"] = []
    empty_rt_cfg.write_text(json.dumps(empty_cfg_obj, indent=2), encoding="utf-8")
    rc_val_rt = cli_main.main(["config", "validate", "--source", "runtime", "--config-path", str(empty_rt_cfg), "--market", "us", "--allow-empty-symbols", "--json"])
    assert rc_val_rt == 0
    val_rt_env = json.loads(capsys.readouterr().out)
    assert val_rt_env["ok"] is True

    rc_wa = cli_main.main(["status", "--view", "wheel_activation", "--config-path", str(cfg_us), "--runtime-root", str(root), "--json"])
    assert rc_wa == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 8. `daily-brief latest` (--section + --cursor pagination & bad-cursor rejection), `option-performance report`, `healthcheck` (leaf external probe stubs only!).
    # Persist a multi-action brief large enough to paginate across rendered_markdown chunks.
    big_actions = [
        {**_action(symbol=f"SYM{i:03d}"), "account": "lx", "summary": f"action detail line {i} " + ("x" * 120)}
        for i in range(40)
    ]
    big_brief = _brief(run_id="brief-stage2-paged", account="lx", actions=big_actions)
    big_brief["revision"] = 1
    big_brief["decision_scope"] = {"futu_account_id": "12345", "trade_env": "REAL"}
    persist_daily_decision_brief_success(base=root, brief=big_brief)

    rc_db_md = cli_main.main(["daily-brief", "latest", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--section", "rendered_markdown", "--json"])
    assert rc_db_md == 0
    db_md = json.loads(capsys.readouterr().out)
    assert db_md.get("ok", True) is True
    assert db_md.get("section") == "rendered_markdown"
    assert str(db_md.get("text") or "").strip()

    rc_db_p1 = cli_main.main(["daily-brief", "latest", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--section", "actions", "--json"])
    assert rc_db_p1 == 0
    db_p1 = json.loads(capsys.readouterr().out)
    assert db_p1.get("ok", True) is True
    assert db_p1.get("body_complete") is False
    db_cursor = db_p1.get("next_cursor") or (db_p1.get("pagination") or {}).get("next_cursor")
    assert db_cursor, f"expected pagination next_cursor for large brief actions section: {list(db_p1.keys())}"

    rc_db_p2 = cli_main.main(["daily-brief", "latest", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--section", "actions", "--cursor", str(db_cursor), "--json"])
    assert rc_db_p2 == 0
    db_p2 = json.loads(capsys.readouterr().out)
    assert db_p2.get("ok", True) is True
    assert db_p2.get("text") != db_p1.get("text")
    assert (db_p2.get("body_range") or {}).get("start_char", 0) > 0

    rc_db_bad_cur = cli_main.main(["daily-brief", "latest", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--section", "actions", "--cursor", "invalid-cursor-token", "--json"])
    assert rc_db_bad_cur == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    _seed_ledger_events(root, cfg_us, count=2)
    rc_op = cli_main.main([
        "option-performance", "report",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--view", "breakdowns",
        "--group-by", "symbols",
        "--json",
    ])
    assert rc_op == 0
    op_env = json.loads(capsys.readouterr().out)
    assert isinstance(op_env, dict) and op_env.get("ok", True) is True

    # `healthcheck`: run REAL `run_healthcheck` -> `execute_tool` -> `run_healthcheck_tool`, stubbing ONLY external Futu doctor/broker probes & bare-env plugin check!
    from src.application import plugin_runtime as pr_mod
    from src.application.agent_tools import diagnostics as diag_mod

    seen_doctor: dict[str, Any] = {}
    portfolio_data_cfg = root / "portfolio_custom.json"
    portfolio_data_cfg.write_text(json.dumps({"accounts": {"lx": {"broker": "富途"}}}), encoding="utf-8")

    def fake_futu_doctor(**kwargs: Any) -> dict[str, Any]:
        seen_doctor.update(kwargs)
        return {"ok": True, "checks": [{"name": "opend_stub", "ok": True}]}

    monkeypatch.setattr(pr_mod, "plugin_installed", lambda _plugin_id: True)
    monkeypatch.setattr(diag_mod, "run_futu_doctor", fake_futu_doctor)
    monkeypatch.setattr(
        diag_mod,
        "build_ready_futu_broker_gateway",
        lambda **kwargs: SimpleNamespace(close=lambda: None, get_acc_list=lambda: [{"acc_id": "12345", "trd_env": "REAL"}]),
    )
    rc_hc = cli_main.main([
        "healthcheck",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--data-config", str(portfolio_data_cfg),
        "--timeout-sec", "7",
        "--opend-telnet-host", "127.0.0.2",
        "--opend-telnet-port", "22333",
        "--json",
    ])
    assert rc_hc == 0
    hc_env = json.loads(capsys.readouterr().out)
    assert hc_env["ok"] is True
    assert seen_doctor.get("timeout_sec") == 7
    assert seen_doctor.get("telnet_host") == "127.0.0.2"
    assert seen_doctor.get("telnet_port") == 22333
    assert "portfolio_custom.json" in json.dumps(hc_env)

    # 9. `project_context` / `project_files` MUST NOT be exposed as native CLI commands.
    for forbidden in ("project-context", "project_context", "project-files", "project_files"):
        rc_forb = cli_main.main([forbidden, "--json"])
        assert rc_forb == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False


def test_three_stage_execution_stages_all_five_counterexamples(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _source, cfg_us = _seed_inst(tmp_path)

    # Counterexample 1: Stale `tick_cron_last_result` ok + lock busy -> rc=0, accepted.status="skipped_locked", run_id=None!
    stale_last = root / "output_shared" / "state" / "tick_cron_last_result.json"
    stale_last.parent.mkdir(parents=True, exist_ok=True)
    stale_last.write_text(json.dumps({"status": "ok", "run_id": "STALE_OLD_RUN_999", "ok": True}), encoding="utf-8")

    monkeypatch.setattr(
        cli_main,
        "run_tick_cron",
        lambda **kwargs: {
            "rc": 0,
            "status": "skipped_locked",
            "market": "us",
            "config_path": str(cfg_us),
            "runtime_root": str(root),
            "accounts": ["lx"],
            "symbols": [],
            "wrapper_run_id": None,
            "receipt": None,
        },
    )
    rc_locked = cli_main.main(["run", "tick-cron", "--market", "us", "--config", str(cfg_us), "--runtime-root", str(root), "--json"])
    assert rc_locked == 0
    locked_env = json.loads(capsys.readouterr().out)
    assert locked_env["ok"] is True
    assert locked_env["execution_stages"]["accepted"]["run_id"] is None
    assert locked_env["execution_stages"]["accepted"]["status"] == "skipped_locked"
    assert locked_env["execution_stages"]["persisted_verified"]["status"] == "not_applicable"
    assert "STALE_OLD_RUN_999" not in json.dumps(locked_env)

    # Counterexample 2: `tick-cron` without `child_tick_completion` receipt (--no-send / --symbols / early failure) -> unverified/not_applicable.
    monkeypatch.setattr(
        cli_main,
        "run_tick_cron",
        lambda **kwargs: {
            "rc": 0,
            "status": "returned",
            "market": "us",
            "config_path": str(cfg_us),
            "runtime_root": str(root),
            "accounts": ["lx"],
            "symbols": [],
            "no_send": True,
            "wrapper_run_id": "wrap-002",
            "receipt": None,
        },
    )
    rc_nosend = cli_main.main([
        "run", "tick-cron", "--market", "us", "--config", str(cfg_us),
        "--runtime-root", str(root), "--no-send", "--json",
    ])
    assert rc_nosend == 0
    nosend_env = json.loads(capsys.readouterr().out)
    assert nosend_env["execution_stages"]["persisted_verified"]["status"] == "unverified"
    assert nosend_env["execution_stages"]["notification_delivery"]["status"] in {"skipped", "not_applicable"}

    # Counterexample 3: `tick` partial account failure + failure_alert_sent_accounts separated from normal sent_accounts!
    monkeypatch.setattr(
        run_ops_mod,
        "execute_tick",
        lambda argv: TickExecutionResult(
            rc=1,
            run_created=True,
            market="US",
            run_id="tick-run-partial",
            runtime_root=root,
            accounts=["lx", "acct2"],
            sent_accounts=["lx"],
            notify_failures=["acct2"],
            failure_alert_sent_accounts=["acct2"],
        ),
    )
    rc_part = cli_main.main(["run", "tick", "--config", str(cfg_us), "--runtime-root", str(root), "--json"])
    assert rc_part == 1
    part_env = json.loads(capsys.readouterr().out)
    assert part_env["ok"] is False
    delivery_stage = part_env["execution_stages"]["notification_delivery"]
    assert delivery_stage["status"] == "partial_failed"
    assert delivery_stage["sent_accounts"] == ["lx"]
    assert delivery_stage["failure_alert_sent_accounts"] == ["acct2"]
    assert "acct2" not in delivery_stage["sent_accounts"]

    # Counterexample 4: `tick` positive confirmed delivery with real persisted Daily Decision Brief.
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success
    from test_daily_decision_brief_repository_v2 import _action, _brief

    ok_brief = _brief(run_id="tick-run-ok", account="lx", actions=[{**_action(symbol="NVDA"), "account": "lx"}])
    ok_brief["decision_scope"] = {"futu_account_id": "12345", "trade_env": "REAL"}
    persist_daily_decision_brief_success(base=root, brief=ok_brief)

    monkeypatch.setattr(
        run_ops_mod,
        "execute_tick",
        lambda argv: TickExecutionResult(
            rc=0,
            run_created=True,
            market="US",
            run_id="tick-run-ok",
            runtime_root=root,
            accounts=["lx"],
            sent_accounts=["lx"],
            notify_failures=[],
            failure_alert_sent_accounts=[],
        ),
    )
    rc_tick_ok = cli_main.main(["run", "tick", "--config", str(cfg_us), "--runtime-root", str(root), "--json"])
    assert rc_tick_ok == 0
    tick_ok_env = json.loads(capsys.readouterr().out)
    assert tick_ok_env["ok"] is True
    assert tick_ok_env["execution_stages"]["persisted_verified"]["status"] == "verified"
    assert tick_ok_env["execution_stages"]["notification_delivery"]["status"] == "sent_confirmed"
    assert tick_ok_env["execution_stages"]["notification_delivery"]["sent_accounts"] == ["lx"]

    # Counterexample 5: `scan` content-hash verification against stale `symbols_summary.csv` (same row count, different content).
    scan_out = root / "output_shared" / "agent_tools"
    summary_csv = scan_out / "reports" / "symbols_summary.csv"
    summary_csv.parent.mkdir(parents=True, exist_ok=True)
    # Pre-populate stale CSV with 1 row for OLD_SYM (same row count = 1, different content!).
    summary_csv.write_text("symbol,signal,score\nOLD_SYM,sell_put,10\n", encoding="utf-8")

    # Fake pipeline returns a row for NVDA WITHOUT overwriting summary_csv -> content hash MUST fail verification!
    data_stale, _w, _m = materialization_impl.scan_opportunities_tool(
        {"config_path": str(cfg_us), "output_dir": str(scan_out)},
        load_runtime_config=lambda **_kw: (cfg_us, json.loads(cfg_us.read_text(encoding="utf-8"))),
        resolve_data_config_ref=lambda *_a, **_kw: None,
        resolve_output_root=lambda *_a, **_kw: scan_out,
        repo_base=lambda: REPO,
        load_config=lambda **_kw: json.loads(cfg_us.read_text(encoding="utf-8")),
        run_watchlist_pipeline_default=lambda **_kw: [{"symbol": "NVDA", "signal": "sell_put", "score": 99}],
        scan_summary_rows_fn=lambda rows: {"top_candidates": list(rows)},
    )
    assert data_stale["artifact_verification"]["content_matches_rows"] is False
    assert data_stale["artifact_verification"]["written_this_invocation"] is False

    # Now fake pipeline actually writes the new NVDA row -> content hash matches -> verified!
    def writing_pipeline(**_kw: Any) -> list[dict[str, Any]]:
        summary_csv.write_text("symbol,signal,score\nNVDA,sell_put,99\n", encoding="utf-8")
        return [{"symbol": "NVDA", "signal": "sell_put", "score": 99}]

    data_fresh, _w2, _m2 = materialization_impl.scan_opportunities_tool(
        {"config_path": str(cfg_us), "output_dir": str(scan_out)},
        load_runtime_config=lambda **_kw: (cfg_us, json.loads(cfg_us.read_text(encoding="utf-8"))),
        resolve_data_config_ref=lambda *_a, **_kw: None,
        resolve_output_root=lambda *_a, **_kw: scan_out,
        repo_base=lambda: REPO,
        load_config=lambda **_kw: json.loads(cfg_us.read_text(encoding="utf-8")),
        run_watchlist_pipeline_default=writing_pipeline,
        scan_summary_rows_fn=lambda rows: {"top_candidates": list(rows)},
    )
    assert data_fresh["artifact_verification"]["content_matches_rows"] is True
    assert data_fresh["artifact_verification"]["written_this_invocation"] is True


def test_finding05_option_positions_filters_scoped_history_inspect_and_events_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-account, multi-expiration ledger: verify --exp, --expiration-start/end, JSON --query, scoped history/inspect PERMISSION_DENIED, and events guards."""
    from src.application.ledger.api import record_manual_position_open
    from src.application.secret_store import reset_default_secret_provider

    root, _source, cfg_us = _seed_inst(tmp_path, account="lx")
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv(HMAC_ENV, "test-hmac-secret-key-for-f05")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))
    reset_default_secret_provider()

    cfg = json.loads(cfg_us.read_text(encoding="utf-8"))
    _data_cfg, repo = open_position_ledger_from_runtime_config(base=root, cfg=cfg, config_path=cfg_us, runtime_root=root)

    # Seed 3 distinct open position lots: lx/NVDA/2027-01-15, lx/AAPL/2027-06-18, and unauthorized other_acct/NVDA/2027-01-15.
    seed_specs = [
        ("req-lx-nvda", "lx", "NVDA", "2027-01-15", 100.0, 1766000001000),
        ("req-lx-aapl", "lx", "AAPL", "2027-06-18", 180.0, 1766000002000),
        ("req-other-nvda", "other_acct", "NVDA", "2027-01-15", 100.0, 1766000003000),
    ]
    opened_ids: dict[str, str] = {}
    for req_id, acct, sym, exp, strike, ts in seed_specs:
        before_ids = {str(lot["record_id"]) for lot in repo.list_position_lots()}
        record_manual_position_open(
            repo,
            broker="富途",
            account=acct,
            symbol=sym,
            option_type="put",
            side="short",
            contracts=1,
            currency="USD",
            strike=strike,
            multiplier=100,
            expiration_ymd=exp,
            premium_per_share=2.5,
            opened_at_ms=ts,
            request_id=req_id,
        )
        new_ids = [str(lot["record_id"]) for lot in repo.list_position_lots() if str(lot["record_id"]) not in before_ids]
        assert len(new_ids) == 1
        opened_ids[req_id] = new_ids[0]

    # 1. `list --exp 2027-01-15`: excludes 2027-06-18; adding --account lx isolates lx/NVDA/2027-01-15.
    rc_exp_all = cli_main.main(["option-positions", "list", "--config-path", str(cfg_us), "--runtime-root", str(root), "--exp", "2027-01-15", "--json"])
    assert rc_exp_all == 0
    exp_all_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert len(exp_all_rows) == 2
    assert all(row["expiration_ymd"] == "2027-01-15" for row in exp_all_rows)

    rc_exp = cli_main.main(["option-positions", "list", "--config-path", str(cfg_us), "--runtime-root", str(root), "--account", "lx", "--exp", "2027-01-15", "--json"])
    assert rc_exp == 0
    exp_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert len(exp_rows) == 1
    assert exp_rows[0]["symbol"] == "NVDA"
    assert exp_rows[0]["expiration_ymd"] == "2027-01-15"
    assert exp_rows[0]["account"] == "lx"
    lx_nvda_id = opened_ids["req-lx-nvda"]

    # 2. `list --expiration-start 2027-05-01 --expiration-end 2027-12-31`: returns ONLY AAPL 2027-06-18.
    rc_rng = cli_main.main([
        "option-positions", "list",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--expiration-start", "2027-05-01",
        "--expiration-end", "2027-12-31",
        "--json",
    ])
    assert rc_rng == 0
    rng_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert len(rng_rows) == 1
    assert rng_rows[0]["symbol"] == "AAPL"
    assert rng_rows[0]["expiration_ymd"] == "2027-06-18"

    # 3. `list --query '{"account":"lx","symbol":"NVDA"}'`: JSON object query filters properly; non-JSON rejected!
    rc_jq = cli_main.main([
        "option-positions", "list",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--query", json.dumps({"account": "lx", "symbol": "NVDA"}),
        "--json",
    ])
    assert rc_jq == 0
    jq_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert len(jq_rows) == 1 and jq_rows[0]["symbol"] == "NVDA"

    rc_bad_q = cli_main.main([
        "option-positions", "list",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--query", "not-a-json-object",
        "--json",
    ])
    assert rc_bad_q == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    other_lot_id = opened_ids["req-other-nvda"]

    # 4. Scoped `history` & `inspect`: succeed for authorized lx, reject unauthorized other_acct with PERMISSION_DENIED!
    for sub in ("history", "inspect"):
        rc_ok = cli_main.main([
            "option-positions", sub,
            "--config-path", str(cfg_us),
            "--runtime-root", str(root),
            "--record-id", lx_nvda_id,
            "--json",
        ])
        assert rc_ok == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        rc_deny = cli_main.main([
            "option-positions", sub,
            "--config-path", str(cfg_us),
            "--runtime-root", str(root),
            "--record-id", other_lot_id,
            "--json",
        ])
        assert rc_deny == 2
        deny_env = json.loads(capsys.readouterr().out)
        assert deny_env["ok"] is False
        assert deny_env["error"]["code"] in {"PERMISSION_DENIED", "SCOPE_DENIED"}

    # 4b. Unconfigured `history` (no --config*):
    # - Legacy (no --account) preserves bare array read on `other_lot_id`
    # - Explicit `--account lx` rejects `other_lot_id` with PERMISSION_DENIED (no silent ignore!)
    # - Explicit `--account other_acct` succeeds on `other_lot_id`
    rc_h_leg = cli_main.main(["option-positions", "history", "--runtime-root", str(root), "--record-id", other_lot_id, "--json"])
    assert rc_h_leg == 0
    h_leg = json.loads(capsys.readouterr().out)
    assert isinstance(h_leg, list) and len(h_leg) >= 1

    rc_h_mismatch = cli_main.main(["option-positions", "history", "--runtime-root", str(root), "--record-id", other_lot_id, "--account", "lx", "--json"])
    assert rc_h_mismatch == 2
    h_mm_env = json.loads(capsys.readouterr().out)
    assert h_mm_env["ok"] is False
    assert h_mm_env["error"]["code"] == "PERMISSION_DENIED"

    rc_h_match = cli_main.main(["option-positions", "history", "--runtime-root", str(root), "--record-id", other_lot_id, "--account", "other_acct", "--json"])
    assert rc_h_match == 0
    h_match = json.loads(capsys.readouterr().out)
    assert isinstance(h_match, list) and len(h_match) >= 1 and all(r["account"] == "other_acct" for r in h_match)

    # 5. `events`: reject scoped/filter flags without --paged; reject --side and --position-effect=open; accept --position-effect=close!
    for disallowed_legacy in (
        ["--config-path", str(cfg_us)],
        ["--symbol", "NVDA"],
        ["--option-type", "put"],
        ["--strike", "100"],
        ["--exp", "2027-01-15"],
        ["--position-effect", "close"],
    ):
        rc_dis = cli_main.main(["option-positions", "events", "--runtime-root", str(root), *disallowed_legacy, "--json"])
        assert rc_dis == 2, f"expected refusal for legacy events with {disallowed_legacy}"
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    # Unsupported --side and --position-effect=open rejected by parser even with --paged!
    for bad_paged in (["--side", "sell"], ["--position-effect", "open"]):
        rc_bp = cli_main.main(["option-positions", "events", "--paged", "--config-path", str(cfg_us), "--runtime-root", str(root), *bad_paged, "--json"])
        assert rc_bp == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False

    # Valid --paged --position-effect close succeeds cleanly!
    rc_close = cli_main.main([
        "option-positions", "events",
        "--paged",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--position-effect", "close",
        "--json",
    ])
    assert rc_close == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_finding06_cron_real_perception_events_and_direct_tick_ambiguous_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Chain REAL producers (`tick_account_outcomes` -> `write_child_tick_completion` -> `_completed_receipt` + `build_notification_perception_event`) into cron, plus direct tick ambiguous delivery."""
    from src.application.multi_tick.bot_perception_event import build_notification_perception_event
    from src.application.tick_cron import TickCronPlan, _completed_receipt
    from src.application.tick_run_context import tick_account_outcomes, write_child_tick_completion

    root, _source, cfg_us = _seed_inst(tmp_path)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    def _write_perception(run_id: str, events: list[dict[str, Any]]) -> None:
        audit_path = root / "output_runs" / run_id / "state" / "audit_events.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {
                    "event_type": "assistant_perception",
                    "action": ev["event_kind"],
                    "run_id": run_id,
                    "event_at_utc": ev["created_at_utc"],
                    "extra": ev,
                },
                ensure_ascii=False,
            )
            for ev in events
        ]
        audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _run_cron_from_real_producers(
        inner_run_id: str,
        *,
        accounts: list[str],
        tick_metrics: dict[str, Any],
        rc: int,
    ) -> dict[str, Any]:
        wrapper_id = f"wrap-{inner_run_id}"
        outcomes = tick_account_outcomes(tick_metrics)
        write_child_tick_completion(
            base=root,
            wrapper_run_id=wrapper_id,
            inner_run_id=inner_run_id,
            market="us",
            accounts=accounts,
            account_outcomes=outcomes,
            rc=rc,
        )
        plan = TickCronPlan(
            market="us",
            config_path=str(cfg_us),
            accounts=list(accounts),
            symbols=[],
            timeout_seconds=60,
            lock_path=root / "output_shared" / "state" / "tick_cron_us.lock",
            trigger_env={},
            tick_argv=[],
        )
        # Verify REAL `_completed_receipt` validator accepts the produced receipt!
        validated_receipt = _completed_receipt(root, wrapper_id, plan, rc=rc)
        assert validated_receipt is not None, f"_completed_receipt rejected receipt for {inner_run_id}: {outcomes}"

        monkeypatch.setattr(
            cli_main,
            "run_tick_cron",
            lambda **_kw: {
                "rc": rc,
                "status": "ok" if rc == 0 else "failed",
                "market": "us",
                "config_path": str(cfg_us),
                "runtime_root": str(root),
                "accounts": list(accounts),
                "symbols": [],
                "wrapper_run_id": wrapper_id,
                "inner_run_id": inner_run_id,
                "receipt": validated_receipt,
            },
        )
        exit_rc = cli_main.main(["run", "tick-cron", "--market", "us", "--config", str(cfg_us), "--runtime-root", str(root), "--json"])
        assert exit_rc == rc
        return json.loads(capsys.readouterr().out)

    # Case 1: Real `notification_delivery_completed` with sent_accounts=['lx'] -> sent_confirmed!
    ev_ok = build_notification_perception_event(
        event_kind="notification_delivery_completed",
        run_id="cron-real-ok",
        account_messages={"lx": "hello"},
        sent_accounts=["lx"],
        notify_failures=[],
        send_attempted_count=1,
        send_confirmed_count=1,
        report_refs=[{"account": "lx", "market": "US"}],
    )
    _write_perception("cron-real-ok", [ev_ok])
    out1 = _run_cron_from_real_producers(
        "cron-real-ok",
        accounts=["lx"],
        tick_metrics={"scan_outcomes": {"lx": True}, "notify_failures": [], "scan_failure_notified_accounts": []},
        rc=0,
    )
    assert out1["execution_stages"]["notification_delivery"]["status"] == "sent_confirmed"
    assert out1["execution_stages"]["notification_delivery"]["sent_accounts"] == ["lx"]

    # Case 2: Pure ambiguous send in cron (provider accepted then local confirmation raised -> ambiguous_send=True, rc=1)!
    # MUST report status="ambiguous", ambiguous_accounts=["lx"], failed_accounts=[] (NEVER send_failed!).
    ev_ambig = build_notification_perception_event(
        event_kind="notification_delivery_completed",
        run_id="cron-real-ambig",
        account_messages={"lx": "brief"},
        sent_accounts=[],
        notify_failures=[{"account": "lx", "ambiguous_send": True, "duplicate_risk": True, "reason": "confirm_timeout"}],
        send_attempted_count=1,
        send_confirmed_count=0,
    )
    _write_perception("cron-real-ambig", [ev_ambig])
    out_ambig = _run_cron_from_real_producers(
        "cron-real-ambig",
        accounts=["lx"],
        tick_metrics={
            "scan_outcomes": {"lx": True},
            "notify_failures": [{"account": "lx", "ambiguous_send": True, "duplicate_risk": True}],
            "scan_failure_notified_accounts": [],
        },
        rc=1,
    )
    nd_ambig = out_ambig["execution_stages"]["notification_delivery"]
    assert nd_ambig["status"] == "ambiguous"
    assert nd_ambig["ambiguous_accounts"] == ["lx"]
    assert nd_ambig["failed_accounts"] == []
    assert nd_ambig["sent_accounts"] == []

    # Case 3: Mixed sent (`lx`) + explicit failure (`acct2`) -> partial_failed!
    ev_mix = build_notification_perception_event(
        event_kind="notification_delivery_completed",
        run_id="cron-real-mix",
        account_messages={"lx": "ok", "acct2": "fail"},
        sent_accounts=["lx"],
        notify_failures=[{"account": "acct2", "reason": "webhook_500"}],
        send_attempted_count=2,
        send_confirmed_count=1,
    )
    _write_perception("cron-real-mix", [ev_mix])
    out2 = _run_cron_from_real_producers(
        "cron-real-mix",
        accounts=["lx", "acct2"],
        tick_metrics={
            "scan_outcomes": {"lx": True, "acct2": True},
            "notify_failures": [{"account": "acct2", "reason": "webhook_500"}],
            "scan_failure_notified_accounts": [],
        },
        rc=1,
    )
    nd2 = out2["execution_stages"]["notification_delivery"]
    assert nd2["status"] == "partial_failed"
    assert nd2["sent_accounts"] == ["lx"]
    assert nd2["failed_accounts"] == ["acct2"]
    assert nd2["ambiguous_accounts"] == []

    # Case 4: Explicit send failure only (`lx`, rc=1) -> send_failed!
    ev_fail = build_notification_perception_event(
        event_kind="notification_delivery_completed",
        run_id="cron-real-fail",
        account_messages={"lx": "fail"},
        sent_accounts=[],
        notify_failures=[{"account": "lx", "reason": "webhook_403"}],
        send_attempted_count=1,
        send_confirmed_count=0,
    )
    _write_perception("cron-real-fail", [ev_fail])
    out_fail = _run_cron_from_real_producers(
        "cron-real-fail",
        accounts=["lx"],
        tick_metrics={
            "scan_outcomes": {"lx": True},
            "notify_failures": [{"account": "lx", "reason": "webhook_403"}],
            "scan_failure_notified_accounts": [],
        },
        rc=1,
    )
    nd_fail = out_fail["execution_stages"]["notification_delivery"]
    assert nd_fail["status"] == "send_failed"
    assert nd_fail["failed_accounts"] == ["lx"]
    assert nd_fail["ambiguous_accounts"] == []

    # Case 5: Scan failure + failure alert confirmed only -> skipped (failure_alert_only), NOT sent_confirmed!
    out3 = _run_cron_from_real_producers(
        "cron-fail-alert-only",
        accounts=["lx"],
        tick_metrics={
            "scan_outcomes": {"lx": False},
            "notify_failures": [],
            "scan_failure_notified_accounts": ["lx"],
        },
        rc=1,
    )
    nd3 = out3["execution_stages"]["notification_delivery"]
    assert nd3["status"] == "skipped"
    assert nd3["reason"] == "failure_alert_only"
    assert nd3["sent_accounts"] == []
    assert nd3["failure_alert_sent_accounts"] == ["lx"]

    # Case 6: Real `quiet_hours_skipped` perception event -> skipped (quiet_hours)!
    ev_quiet = build_notification_perception_event(
        event_kind="quiet_hours_skipped",
        run_id="cron-quiet",
        account_messages={"lx": "msg"},
        quiet_hours="23:00-07:00",
        delivery_decision={"action": "skip", "reason": "quiet_hours", "should_send": False},
    )
    _write_perception("cron-quiet", [ev_quiet])
    out4 = _run_cron_from_real_producers(
        "cron-quiet",
        accounts=["lx"],
        tick_metrics={"scan_outcomes": {"lx": True}, "notify_failures": [], "scan_failure_notified_accounts": []},
        rc=0,
    )
    assert out4["execution_stages"]["notification_delivery"]["status"] == "skipped"
    assert out4["execution_stages"]["notification_delivery"]["reason"] == "quiet_hours"

    # Case 7: No perception evidence -> unverified!
    out5 = _run_cron_from_real_producers(
        "cron-no-evidence",
        accounts=["lx"],
        tick_metrics={"scan_outcomes": {"lx": True}, "notify_failures": [], "scan_failure_notified_accounts": []},
        rc=0,
    )
    assert out5["execution_stages"]["notification_delivery"]["status"] == "unverified"

    # Case 8: Direct `run tick` with pure ambiguous send (`ambiguous_send=True`) -> status="ambiguous" (NEVER send_failed)!
    monkeypatch.setattr(
        run_ops_mod,
        "execute_tick",
        lambda argv: TickExecutionResult(
            rc=1,
            run_created=True,
            market="US",
            run_id="tick-ambig-001",
            runtime_root=root,
            accounts=["lx"],
            sent_accounts=[],
            notify_failures=[{"account": "lx", "ambiguous_send": True, "reason": "read_timeout_after_post"}],
            ambiguous_accounts=["lx"],
            failure_alert_sent_accounts=[],
        ),
    )
    rc_amb = cli_main.main(["run", "tick", "--config", str(cfg_us), "--runtime-root", str(root), "--json"])
    assert rc_amb == 1
    amb_env = json.loads(capsys.readouterr().out)
    nd_amb = amb_env["execution_stages"]["notification_delivery"]
    assert nd_amb["status"] == "ambiguous"
    assert nd_amb["ambiguous_accounts"] == ["lx"]
    assert nd_amb["failed_accounts"] == []


def test_finding08_scan_cli_verifies_business_values_and_empty_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Via real `om scan --json`: verify business values, missing columns (sell_limit/option_ccy), zero-byte/garbage empty CSV refusal, and real `build_symbols_summary` empty/non-empty pass."""
    from src.application.agent_tools import materialization as mat_mod
    from src.application.report_builders import build_symbols_summary

    root, _source, cfg_us = _seed_inst(tmp_path)

    # 1. Same contract (NVDA, sell_put, 100, 2027-01-15) written to CSV with DIFFERENT net_income & annualized_net_return!
    def tampered_pipeline(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        csv_path = Path(report_dir) / "symbols_summary.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(
            "symbol,strategy,strike,expiration,net_income,annualized_net_return\n"
            "NVDA,sell_put,100,2027-01-15,999,0.99\n",
            encoding="utf-8",
        )
        return [{"symbol": "NVDA", "strategy": "sell_put", "strike": 100, "expiration": "2027-01-15", "net_income": 250, "annualized_net_return": 0.18}]

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", tampered_pipeline)
    rc1 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out1["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 2. Non-empty row has `sell_limit` & `option_ccy`, but CSV drops those two columns -> MUST be unverified!
    def missing_cols_pipeline(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        csv_path = Path(report_dir) / "symbols_summary.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(
            "symbol,strategy,strike,expiration,net_income,annualized_net_return\n"
            "NVDA,sell_put,100,2027-01-15,250,0.18\n",
            encoding="utf-8",
        )
        return [{
            "symbol": "NVDA", "strategy": "sell_put", "strike": 100, "expiration": "2027-01-15",
            "net_income": 250, "annualized_net_return": 0.18, "sell_limit": 2, "option_ccy": "USD",
        }]

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", missing_cols_pipeline)
    rc_miss_col = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc_miss_col == 0
    out_mc = json.loads(capsys.readouterr().out)
    assert out_mc["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out_mc["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 3. Real `build_symbols_summary` writes full columns (including sell_limit & option_ccy) -> verified!
    def real_builder_nonempty(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        rows = [{
            "symbol": "NVDA", "strategy": "sell_put", "strike": 100, "expiration": "2027-01-15",
            "net_income": 250, "annualized_net_return": 0.18, "sell_limit": 2, "option_ccy": "USD",
        }]
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        build_symbols_summary(rows, Path(report_dir), is_scheduled=True)
        return rows

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", real_builder_nonempty)
    rc2 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["data"]["artifact_verification"]["content_matches_rows"] is True
    assert out2["execution_stages"]["persisted_verified"]["status"] == "verified"

    # 4. Empty rows `[]` with ZERO-BYTE CSV -> MUST be unverified!
    def zero_byte_pipeline(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        csv_path = Path(report_dir) / "symbols_summary.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text("", encoding="utf-8")
        return []

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", zero_byte_pipeline)
    rc_zb = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc_zb == 0
    out_zb = json.loads(capsys.readouterr().out)
    assert out_zb["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out_zb["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 5. Empty rows `[]` with GARBAGE header (`not_a_summary_header`) -> MUST be unverified!
    def garbage_header_pipeline(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        csv_path = Path(report_dir) / "symbols_summary.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text("garbage_col_a,garbage_col_b\n", encoding="utf-8")
        return []

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", garbage_header_pipeline)
    rc_gh = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc_gh == 0
    out_gh = json.loads(capsys.readouterr().out)
    assert out_gh["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out_gh["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 6. Empty rows `[]` written by REAL `build_symbols_summary([], report_dir)` -> verified!
    def real_builder_empty(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        build_symbols_summary([], Path(report_dir), is_scheduled=True)
        return []

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", real_builder_empty)
    rc3 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["data"]["artifact_verification"]["content_matches_rows"] is True
    assert out3["execution_stages"]["persisted_verified"]["status"] == "verified"

    # 7. Real canonical producer (`normalize_processor_rows` -> `build_symbols_summary`) with boolean `event_flag=False`
    # and null `sell_limit=None`: pandas serializes `False` as `"False"`, MUST verify as `verified`!
    from domain.domain.canonical_schema import normalize_processor_rows
    import csv as _csv
    import io as _io

    def real_normalized_producer(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        rows = normalize_processor_rows([{"symbol": "NVDA", "strategy": "sell_put"}])
        assert rows[0]["event_flag"] is False
        assert rows[0]["sell_limit"] is None
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        build_symbols_summary(rows, Path(report_dir), is_scheduled=True)
        return rows

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", real_normalized_producer)
    rc4 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc4 == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["data"]["artifact_verification"]["content_matches_rows"] is True
    assert out4["execution_stages"]["persisted_verified"]["status"] == "verified"

    # 8. Real normalized producer, but CSV flips boolean `event_flag` from `False` to `True` -> MUST be `unverified`!
    def real_normalized_bool_flip(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        rows = normalize_processor_rows([{"symbol": "NVDA", "strategy": "sell_put"}])
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        build_symbols_summary(rows, Path(report_dir), is_scheduled=True)
        csv_path = Path(report_dir) / "symbols_summary.csv"
        parsed = list(_csv.DictReader(_io.StringIO(csv_path.read_text(encoding="utf-8"))))
        fieldnames = list(parsed[0].keys())
        parsed[0]["event_flag"] = "True"
        buf = _io.StringIO()
        writer = _csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(parsed)
        csv_path.write_text(buf.getvalue(), encoding="utf-8")
        return rows

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", real_normalized_bool_flip)
    rc5 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc5 == 0
    out5 = json.loads(capsys.readouterr().out)
    assert out5["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out5["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 9. Real normalized producer (`sell_limit=None`), but CSV tampers `sell_limit` to `2` -> MUST be `unverified`!
    def real_normalized_null_tampered(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        rows = normalize_processor_rows([{"symbol": "NVDA", "strategy": "sell_put"}])
        assert rows[0]["sell_limit"] is None
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        build_symbols_summary(rows, Path(report_dir), is_scheduled=True)
        csv_path = Path(report_dir) / "symbols_summary.csv"
        parsed = list(_csv.DictReader(_io.StringIO(csv_path.read_text(encoding="utf-8"))))
        fieldnames = list(parsed[0].keys())
        parsed[0]["sell_limit"] = "2"
        buf = _io.StringIO()
        writer = _csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(parsed)
        csv_path.write_text(buf.getvalue(), encoding="utf-8")
        return rows

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", real_normalized_null_tampered)
    rc6 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc6 == 0
    out6 = json.loads(capsys.readouterr().out)
    assert out6["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out6["execution_stages"]["persisted_verified"]["status"] == "unverified"

    # 10. Non-boolean string column `note="False"` vs CSV `note="false"` -> MUST remain case-sensitive (`unverified`)!
    def non_bool_string_case_mismatch(*, report_dir: Path, **_kw: Any) -> list[dict[str, Any]]:
        csv_path = Path(report_dir) / "symbols_summary.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text("symbol,strategy,note\nNVDA,sell_put,false\n", encoding="utf-8")
        return [{"symbol": "NVDA", "strategy": "sell_put", "note": "False"}]

    monkeypatch.setattr(mat_mod, "run_watchlist_pipeline_default", non_bool_string_case_mismatch)
    rc7 = cli_main.main(["scan", "--config-path", str(cfg_us), "--runtime-root", str(root), "--no-context", "--json"])
    assert rc7 == 0
    out7 = json.loads(capsys.readouterr().out)
    assert out7["data"]["artifact_verification"]["content_matches_rows"] is False
    assert out7["execution_stages"]["persisted_verified"]["status"] == "unverified"


def test_finding11_portfolio_timeout_deadline_and_config_validate_allow_empty_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --timeout-sec reaches leaf `load_account_portfolio_context` as a real monotonic deadline, and `config validate --allow-empty-symbols` still checks market & related config."""
    import time
    from src.application import pipeline_context as pc_mod

    root, _source, cfg_us = _seed_inst(tmp_path)

    # 1. `portfolio context --timeout-sec 7` forwards monotonic deadline to leaf `load_account_portfolio_context`.
    captured_deadlines: list[float | None] = []
    t_before = time.monotonic()

    def spy_load_account_portfolio_context(*, account: str, deadline: float | None = None, **_kw: Any) -> dict[str, Any]:
        captured_deadlines.append(deadline)
        return {
            "account": account,
            "broker": "富途",
            "cash_by_currency": {"USD": 5000.0},
            "stocks_by_symbol": {},
            "source": "stub",
        }

    monkeypatch.setattr(pc_mod, "load_account_portfolio_context", spy_load_account_portfolio_context)
    rc_to = cli_main.main([
        "portfolio", "context",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--timeout-sec", "7",
        "--json",
    ])
    t_after = time.monotonic()
    assert rc_to == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert len(captured_deadlines) == 1 and isinstance(captured_deadlines[0], float)
    assert t_before + 6.5 <= captured_deadlines[0] <= t_after + 7.5

    # Non-positive timeout_sec is rejected.
    for bad_to in ("0", "-5"):
        rc_bad = cli_main.main([
            "portfolio", "context",
            "--config-path", str(cfg_us),
            "--runtime-root", str(root),
            "--account", "lx",
            "--timeout-sec", bad_to,
            "--json",
        ])
        assert rc_bad == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    # 2. `config validate --allow-empty-symbols` with valid empty-symbol US config:
    empty_us = root / "empty.us.json"
    obj = json.loads(cfg_us.read_text(encoding="utf-8"))
    obj["symbols"] = []
    empty_us.write_text(json.dumps(obj, indent=2), encoding="utf-8")

    # Opposite market (`--market hk`) MUST fail!
    rc_wrong_mkt = cli_main.main([
        "config", "validate",
        "--config-path", str(empty_us),
        "--market", "hk",
        "--allow-empty-symbols",
        "--json",
    ])
    assert rc_wrong_mkt == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Nonexistent `--related-config-path` MUST fail!
    rc_bad_rel = cli_main.main([
        "config", "validate",
        "--config-path", str(empty_us),
        "--market", "us",
        "--related-config-path", str(tmp_path / "does_not_exist_hk.json"),
        "--allow-empty-symbols",
        "--json",
    ])
    assert rc_bad_rel == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Valid US market without broken related config succeeds!
    rc_valid = cli_main.main([
        "config", "validate",
        "--config-path", str(empty_us),
        "--market", "us",
        "--allow-empty-symbols",
        "--json",
    ])
    assert rc_valid == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_finding13_wheel_call_legacy_aliases_live_preview_and_reject_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Prove BOTH legacy Wheel Call aliases (`wheel_call_intent` & `wheel_call_linkage`) execute successful live CLI previews
    with real isolated SQLite Call branch, intent, and linkage candidate (ZERO core business stubs!), verify business identity,
    dry_run=True, write_applied=False, and zero ledger mutation, while preserving Call-only rejection on `--direction put`.
    """
    from datetime import datetime, timezone
    from unittest.mock import patch

    from domain.domain.ledger import ContractKey, TradeEvent
    from domain.domain.portfolio_scope import portfolio_scope_id
    from src.application.ledger.api import decision_state_snapshot
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.writer import persist_trade_event_objects_atomically
    from src.application.wheel import build_wheel_read_model, create_wheel_call_intent
    from tests.cash_evidence_helpers import cash_portfolio

    root, _source, cfg_us = _seed_inst(tmp_path)
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    db_path = root / "output_shared" / "state" / "option_positions.sqlite3"
    repo = SQLiteOptionPositionsRepository(db_path)

    put_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100,
        expiration_ymd="2026-08-21",
    )
    call_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="call",
        strike=110,
        expiration_ymd="2026-08-21",
    )

    # 1. Seed a real assigned short put + active Call Wheel branch (`lot_id`).
    put_lot_id = "f13-source-put-lot"
    persist_trade_event_objects_atomically(
        repo,
        [
            TradeEvent(
                event_id="f13-put-open",
                event_type="open",
                event_time_ms=1_000,
                contract_key=put_key,
                contracts=1,
                price=2.5,
                currency="USD",
                source="test",
                multiplier=100,
                lot_id=put_lot_id,
                raw_payload={
                    "source_type": "broker_trade_event",
                    "source_deal_id": "f13-put-open",
                    "external_event_key": "futu:f13-put-open",
                    "multiplier_source": "payload",
                    "side": "sell",
                },
            )
        ],
    )
    with patch(
        "src.application.ledger.repository_assigned_stock.now_ms",
        return_value=500,
    ), repo._writer_connection(begin_immediate=True) as conn:
        repo.open_wheel_activation_window(
            market="us",
            account="lx",
            expected_current_generation=0,
            policy_hash="a" * 64,
            request_id="f13-wheel-activation",
            request_hash="b" * 64,
            conn=conn,
        )
    assignment_event_id = "f13-put-assignment"
    persist_trade_event_objects_atomically(
        repo,
        [
            TradeEvent(
                event_id=assignment_event_id,
                event_type="assignment",
                event_time_ms=2_000,
                contract_key=put_key,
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
    lot_id = f"assigned-stock-{assignment_event_id}"

    # 2. Seed a real active Call intent on that Call branch.
    initial_batch = build_wheel_read_model(repo, "lx", 3_000, market="us")["batches"][0]
    observed_at = datetime.now(timezone.utc).isoformat()
    decision = decision_state_snapshot(
        repo,
        account="lx",
        portfolio_scope_id=portfolio_scope_id("lx"),
        source_observed_at=observed_at,
        current_decision_now_ms=4_000,
    )
    coverage = {
        "position_evidence": cash_portfolio({"source_observed_at": observed_at}),
        "account": "lx",
        "symbol": "NVDA",
        "source_observed_at": observed_at,
        "decision_state_fingerprint": decision["decision_state_fingerprint"],
        "capacity_identity_hash": "f13-capacity-1",
        "status": "available",
        "shares_eligible": 100,
        "shares_locked": 0,
        "shares_reserved": 0,
        "shares_available_for_cover": 100,
    }
    coverage["position_evidence"]["position_snapshot_input"]["observed_at_utc"] = observed_at
    created_intent = create_wheel_call_intent(
        repo,
        candidate_snapshot={
            "account": "lx",
            "snapshot_hash": "f13-snapshot-1",
            "strategy_policy_sha256": "b" * 64,
            "batches": [
                {
                    "stock_lot_id": lot_id,
                    "batch_generation_hash": initial_batch["batch_generation_hash"],
                    "final_candidate": {
                        "final_candidate_id": "f13-candidate-1",
                        "symbol": "NVDA",
                        "stock_lot_id": lot_id,
                        "strike": 110,
                        "expiration_ymd": "2026-08-21",
                        "granted_contracts": 1,
                        "multiplier": 100,
                        "capacity_identity_hash": "f13-capacity-1",
                    },
                }
            ],
        },
        current_strategy_policy_sha256="b" * 64,
        account="lx",
        lot_id=lot_id,
        final_candidate_id="f13-candidate-1",
        expected_snapshot_hash="f13-snapshot-1",
        expected_batch_generation_hash=initial_batch["batch_generation_hash"],
        expires_at_ms=20_000,
        request_id="f13-intent-create-1",
        actor="tester",
        coverage_fact=coverage,
        new_intent_enabled=True,
        account_configured=True,
        market="us",
        activation_descriptor={
            "market": "us",
            "account": "lx",
            "generation": 1,
            "activated_at_ms": 500,
            "deactivated_at_ms": None,
            "policy_hash": "a" * 64,
        },
        policy_sha256="a" * 64,
        apply_changes=True,
        as_of_ms=4_000,
    )
    assert created_intent["status"] == "created"

    # 3. Seed an unlinked short Call open lot so a real linkage candidate exists for the same Call branch.
    call_lot_id = "f13-unlinked-call-lot-1"
    persist_trade_event_objects_atomically(
        repo,
        [
            TradeEvent(
                event_id="f13-unlinked-call-open-1",
                event_type="open",
                event_time_ms=4_500,
                contract_key=call_key,
                contracts=1,
                price=2.0,
                currency="USD",
                source="test",
                multiplier=100,
                lot_id=call_lot_id,
                raw_payload={"side": "sell"},
            )
        ],
    )

    model = build_wheel_read_model(repo, "lx", 5_000, market="us")
    branch = model["batches"][0]
    candidate = model["linkage_candidates"][0]
    assert branch["direction"] == "call"
    assert branch["stock_lot_id"] == lot_id
    assert (candidate.get("option_lot_id") or candidate.get("call_lot_id") or candidate.get("call_record_id")) == call_lot_id

    before_wheel_events = repo.list_wheel_events(account="lx")
    before_trade_events = repo.list_trade_events()

    # 4. Live CLI SUCCESS preview for legacy alias #1 (`wheel_call_intent` -> `wheel intent cancel --direction call --stock-lot-id`).
    rc_intent_ok = cli_main.main([
        "wheel", "intent", "cancel",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "call",
        "--stock-lot-id", lot_id,
        "--intent-id", created_intent["intent_id"],
        "--broker-order-inactive-confirmed",
        "--reason", "preview cancel via legacy stock-lot-id alias",
        "--expected-batch-generation-hash", branch["batch_generation_hash"],
        "--request-id", "f13-cli-intent-cancel-preview",
        "--actor", "operator",
        "--as-of-ms", "6000",
        "--json",
    ])
    assert rc_intent_ok == 0
    intent_out = json.loads(capsys.readouterr().out)
    assert intent_out["dry_run"] is True
    assert intent_out["write_applied"] is False
    assert intent_out["status"] == "planned"
    assert intent_out["direction"] == "call"
    assert intent_out["wheel_branch_id"] == branch["wheel_branch_id"]
    assert intent_out["stock_lot_id"] == lot_id
    assert intent_out["intent_id"] == created_intent["intent_id"]
    assert intent_out["request_id"] == "f13-cli-intent-cancel-preview"
    assert repo.list_wheel_events(account="lx") == before_wheel_events
    assert repo.list_trade_events() == before_trade_events

    # 5. Live CLI SUCCESS preview for legacy alias #2 (`wheel_call_linkage` -> `wheel linkage reject --direction call --stock-lot-id --call-record-id`).
    rc_link_ok = cli_main.main([
        "wheel", "linkage", "reject",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "call",
        "--stock-lot-id", lot_id,
        "--call-record-id", call_lot_id,
        "--linkage-candidate-id", candidate["linkage_candidate_id"],
        "--expected-input-hash", candidate["input_snapshot_hash"],
        "--expected-batch-generation-hash", candidate["batch_generation_hash"],
        "--reason", "preview reject via legacy stock-lot-id and call-record-id aliases",
        "--request-id", "f13-cli-linkage-reject-preview",
        "--actor", "operator",
        "--as-of-ms", "6000",
        "--json",
    ])
    assert rc_link_ok == 0
    link_out = json.loads(capsys.readouterr().out)
    assert link_out["dry_run"] is True
    assert link_out["write_applied"] is False
    assert link_out["status"] == "planned"
    assert link_out["direction"] == "call"
    assert link_out["wheel_branch_id"] == branch["wheel_branch_id"]
    assert link_out["stock_lot_id"] == lot_id
    assert link_out["option_record_id"] == call_lot_id
    assert link_out["request_id"] == "f13-cli-linkage-reject-preview"
    assert link_out["market"] == "us"
    assert link_out.get("event_id")
    assert repo.list_wheel_events(account="lx") == before_wheel_events
    assert repo.list_trade_events() == before_trade_events

    # 6. Rejection counterexamples preserved: `--stock-lot-id` with `--direction put` is rejected as Call-only without writes.
    rc_put_intent = cli_main.main([
        "wheel", "intent", "cancel",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "put",
        "--stock-lot-id", lot_id,
        "--intent-id", created_intent["intent_id"],
        "--reason", "put rejects legacy stock-lot-id",
        "--expected-batch-generation-hash", branch["batch_generation_hash"],
        "--request-id", "f13-cli-put-intent-reject",
        "--actor", "operator",
        "--as-of-ms", "6000",
        "--json",
    ])
    assert rc_put_intent == 2
    put_intent_err = json.loads(capsys.readouterr().out)
    assert put_intent_err["ok"] is False
    assert "call-only" in put_intent_err["error"]["message"].lower()

    rc_put_link = cli_main.main([
        "wheel", "linkage", "reject",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "put",
        "--stock-lot-id", lot_id,
        "--call-record-id", call_lot_id,
        "--linkage-candidate-id", candidate["linkage_candidate_id"],
        "--expected-input-hash", candidate["input_snapshot_hash"],
        "--expected-batch-generation-hash", candidate["batch_generation_hash"],
        "--reason", "put rejects legacy stock-lot-id",
        "--request-id", "f13-cli-put-link-reject",
        "--actor", "operator",
        "--as-of-ms", "6000",
        "--json",
    ])
    assert rc_put_link == 2
    put_link_err = json.loads(capsys.readouterr().out)
    assert put_link_err["ok"] is False
    assert "call-only" in put_link_err["error"]["message"].lower()
    assert repo.list_wheel_events(account="lx") == before_wheel_events
    assert repo.list_trade_events() == before_trade_events
