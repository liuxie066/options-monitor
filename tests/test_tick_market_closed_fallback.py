"""Tick prefetch all-symbols market_closed fallback and fail-closed regressions."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from domain.domain.engine import SchedulerDecisionView
from src.application import multi_account_tick as tick_mod
from src.application import opend_market_snapshot_fetching as snap_mod
from src.application import opend_symbol_chain_fetching as chain_mod
from src.application import plugin_runtime as plugin_rt
from src.application import tick_account_execution as exec_mod
from src.application import tick_cron as cron_mod
from src.application import tick_notification_flow as notif_mod
from src.application import tick_scheduler_context as sched_ctx_mod
from src.application.agent_tools.runtime_status_impl import _tick_health_from_artifacts
from src.application.channels import plugins as channel_plugins
from src.application.multi_tick import required_data_prefetch as prefetch_mod
from src.application.notification_delivery_route import notification_reminder_route_key
from src.application.prepared_option_positions_context import (
    PREPARED_OPTION_POSITIONS_CONTEXT_SCHEMA,
    PREPARED_OPTION_POSITIONS_MANIFEST_NAME,
    PreparedOptionPositionsBatch,
)
from src.application.tick_guard_flow import TickGuardOutcome
from src.infrastructure import futu_gateway as fg_mod
from src.infrastructure.io_utils import atomic_write_json
from src.interfaces.cli import main as cli_main


REPO_ROOT = Path(__file__).resolve().parents[1]
HK_SYMBOLS = [
    ("0700.HK", "HK.00700", 420.0),
    ("0883.HK", "HK.00883", 18.5),
    ("3690.HK", "HK.03690", 160.0),
    ("9992.HK", "HK.09992", 92.0),
]
PRICE_BY_CODE = {code: price for _, code, price in HK_SYMBOLS}
TRADING_DAY = datetime.now(ZoneInfo("Asia/Hong_Kong")).date()  # Align with runtime wall clock for failure brief market_trading_date
EXP_DATE = (TRADING_DAY + timedelta(days=35)).isoformat()


def _load_source_plugin(monkeypatch: pytest.MonkeyPatch, module_name: str, rel_init: str):
    if module_name in sys.modules:
        return sys.modules[module_name]
    path = REPO_ROOT / rel_init
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


class _FakeGateway:
    def __init__(self, *, market_state_by_code: dict[str, str], fail_codes: set[str] | None = None):
        self._market_state_by_code = dict(market_state_by_code)
        self._fail_codes = set(fail_codes or ())

    def is_connected(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def get_snapshot(self, codes, **_kw):
        rows = []
        for code in codes:
            if code in self._fail_codes:
                continue
            rows.append(
                {
                    "code": code,
                    "last_price": PRICE_BY_CODE.get(code, 100.0),
                    "update_time": f"{TRADING_DAY.isoformat()} 10:00:00",
                    "sec_status": "NORMAL",
                    "suspension": False,
                }
            )
        return pd.DataFrame(rows)

    def get_snapshot_with_request_hook(self, codes, *, before_request=None, **_kw):
        if callable(before_request):
            before_request()
        return self.get_snapshot(codes)

    def get_market_state(self, codes, **_kw):
        return pd.DataFrame(
            [
                {"code": code, "market_state": self._market_state_by_code.get(code, "CLOSED")}
                for code in codes
                if code not in self._fail_codes
            ]
        )

    def get_option_expiration_dates(self, code, **_kw):
        return pd.DataFrame([{"strike_time": EXP_DATE}])


def _valid_market_closed_evidence(symbols: tuple[str, ...] = ("0700.HK", "0883.HK")):
    manifest = {
        "schema_version": "required_data_snapshot_manifest.v1",
        "run_id": "run-1",
        "status": "failed",
        "plan_id": "a" * 64,
        "symbols": {
            sym: {
                "status": "failed",
                "reason": "market_closed",
                "error_type": "RequiredDataFetchError",
            }
            for sym in symbols
        },
        "summary": {
            "symbols_total": len(symbols),
            "ready": 0,
            "failed": len(symbols),
        },
    }
    prefetch_summary = {
        "fetched_ok": 0,
        "errors": len(symbols),
        "skipped": 0,
        "skipped_count": 0,
        "budget_triggered": False,
        "opend_rate_limit_classes": [],
        "opend_rate_limit_items": [],
        "execution_mode": "inprocess",
        "global_required_data_plan": {
            "plan_id": "a" * 64,
            "discovery_complete": True,
            "planning_complete": True,
            "symbols": [
                {"symbol": sym, "fetch_plan": {"failed_planning_scopes": []}}
                for sym in symbols
            ],
        },
        "symbols": [
            {"symbol": sym, "status": "error", "execution_mode": "inprocess", "duration_sec": 0.1}
            for sym in symbols
        ],
        "results": {sym: "market_closed" for sym in symbols},
        "audit": [
            {
                "symbol": sym,
                "ok": False,
                "status": "error",
                "message": "market_closed",
                "execution_mode": "inprocess",
                "payload": {
                    "symbol": sym,
                    "meta": {
                        "status": "error",
                        "source_outcome": "not_attempted",
                        "reason_code": "market_closed",
                        "error_code": "market_closed",
                        "underlier_observation": {
                            "schema_version": "opening_underlier_observation.v1",
                            "code": f"HK.0{sym[:4]}",
                            "market": "HK",
                            "status": "market_closed",
                            "reason_code": "market_closed",
                            "market_state": "CLOSED",
                        },
                    },
                },
            }
            for sym in symbols
        ],
    }
    return manifest, prefetch_summary


def test_is_all_symbols_market_closed_accepts_strict_valid_evidence() -> None:
    manifest, summary = _valid_market_closed_evidence(("0700.HK", "0883.HK", "3690.HK", "9992.HK"))
    assert exec_mod._is_all_symbols_market_closed(manifest, summary) is True


@pytest.mark.parametrize(
    "mutator",
    [
        # 1. Partial market_closed (one symbol different reason)
        lambda m, s: m["symbols"]["0883.HK"].update(reason="quote_receipt_unavailable"),
        # 2. Non-failed manifest status (e.g. partial)
        lambda m, s: m.update(status="partial"),
        # 3. Empty target symbol set
        lambda m, s: (m.update(symbols={}, summary={"symbols_total": 0, "ready": 0, "failed": 0}), s.update(audit=[], symbols=[], results={})),
        # 4. Non-RequiredDataFetchError error_type / detail present
        lambda m, s: m["symbols"]["0700.HK"].update(error_type="TimeoutError"),
        lambda m, s: m["symbols"]["0700.HK"].update(detail="provider timeout"),
        # 5. Summary budget/rate-limit/skipped/fetched_ok (including bool!)
        lambda m, s: s.update(budget_triggered=True),
        lambda m, s: s.update(fetched_ok=1),
        lambda m, s: s.update(fetched_ok=True),
        lambda m, s: s.update(skipped=1),
        lambda m, s: s.update(skipped=True),
        lambda m, s: s.update(skipped_count=1),
        lambda m, s: s.update(skipped_count=False),
        lambda m, s: s.update(opend_rate_limit_items=[{"symbol": "0700.HK"}]),
        lambda m, s: s.update(opend_rate_limit_classes=["HK"]),
        # 6. Plan mismatch / failed planning scope / incomplete planning
        lambda m, s: s["global_required_data_plan"]["symbols"].append({"symbol": "9992.HK", "fetch_plan": {"failed_planning_scopes": []}}),
        lambda m, s: s["global_required_data_plan"]["symbols"][0]["fetch_plan"].update(failed_planning_scopes=[{"outcome": "provider_error"}]),
        lambda m, s: s["global_required_data_plan"].update(planning_complete=False),
        # 7. Audit missing / wildcard / RATE_LIMIT / missing payload / wrong underlier status
        lambda m, s: s.update(audit=[]),
        lambda m, s: s.pop("audit"),
        lambda m, s: s["audit"].append({"symbol": "*", "ok": False, "status": "error", "message": "budget"}),
        lambda m, s: s["audit"][0].update(error_code="RATE_LIMIT"),
        lambda m, s: s["audit"][0].pop("payload"),
        lambda m, s: s["audit"][0]["payload"]["meta"].update(source_outcome="provider_error"),
        lambda m, s: s["audit"][0]["payload"]["meta"]["underlier_observation"].update(status="data_unavailable", reason_code="underlier_quote_stale"),
        # 8. Results dict non-market_closed / symbol_items status mismatch
        lambda m, s: s["results"].update({"0883.HK": "timeout"}),
        lambda m, s: s["symbols"][0].update(status="fetched"),
    ],
)
def test_is_all_symbols_market_closed_fail_closed_matrix(mutator) -> None:
    manifest, summary = _valid_market_closed_evidence(("0700.HK", "0883.HK"))
    m, s = deepcopy(manifest), deepcopy(summary)
    mutator(m, s)
    assert exec_mod._is_all_symbols_market_closed(m, s) is False


def _run_e2e_tick_cron(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    use_proactive_fanout: bool,
    gateway: _FakeGateway,
    initial_last_result: dict,
    json_mode: bool = False,
    break_account_config: str | None = None,
    seal_raises: bool = False,
):
    runtime = tmp_path / "runtime"
    (runtime / "output_shared/state/current").mkdir(parents=True, exist_ok=True)
    last_result_path = runtime / "output_shared/state/current/tick_cron_last_result.hk.current.json"
    last_result_path.write_text(json.dumps(initial_last_result), encoding="utf-8")

    notifications_cfg: dict = {"enabled": True}
    if use_proactive_fanout:
        notifications_cfg["routes"] = [
            {"id": "feishu_lx", "provider": "feishu_app", "target": "ou_lx", "accounts": ["lx"]},
            {"id": "feishu_sy", "provider": "feishu_app", "target": "ou_sy", "accounts": ["sy"]},
        ]
    else:
        notifications_cfg.update(provider="feishu_app", channel="feishu_app", target="ou_legacy")

    cfg = {
        "_generated": {"schema_version": "1.0", "market": "hk", "source_format": "yaml", "generator": "options-monitor"},
        "accounts": ["lx", "sy"],
        "account_settings": {
            "lx": {"type": "futu", "futu": {"host": "127.0.0.1", "port": 11111, "account_id": "1001", "trd_env": "REAL"}},
            "sy": {"type": "futu", "futu": {"host": "127.0.0.1", "port": 11111, "account_id": "1002", "trd_env": "REAL"}},
        },
        "portfolio": {"broker": "富途", "source": "futu", "base_currency": "CNY", "futu": {"host": "127.0.0.1", "port": 11111}},
        "runtime": {"portfolio_timeout_sec": 5, "prefetch": {"execution_mode": "inprocess", "max_workers": 2}},
        "notifications": notifications_cfg,
        "close_advice": {"enabled": False},
        "schedule": {
            "enabled": True,
            "timezone": "Asia/Hong_Kong",
            "beijing_timezone": "Asia/Shanghai",
            "cron_interval_min": 10,
            "run_window": {"start": "09:30", "end": "16:00", "breaks": [{"start": "12:00", "end": "13:00"}]},
            "run_points": {"start_plus_min": 10, "hourly_minute": 0, "end_minus_min": 10},
        },
        "symbols": [
            {
                "symbol": sym,
                "broker": "HK",
                "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111},
                "sell_put": {"enabled": True, "min_dte": 7, "max_dte": 90, "max_strike": price},
                "sell_call": {"enabled": False},
            }
            for sym, _code, price in HK_SYMBOLS
        ],
    }
    cfg_path = runtime / "config.hk.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    source_plugins = {
        "market-opend": _load_source_plugin(monkeypatch, "src.application.plugins.market_opend", "src/application/plugins/market_opend/__init__.py"),
        "broker-futu": _load_source_plugin(monkeypatch, "src.application.plugins.broker_futu", "src/application/plugins/broker_futu/__init__.py"),
    }
    orig_require = plugin_rt.require_plugin
    orig_installed = plugin_rt.plugin_installed
    monkeypatch.setattr(plugin_rt, "require_plugin", lambda pid: source_plugins[pid] if pid in source_plugins else orig_require(pid))
    monkeypatch.setattr(plugin_rt, "plugin_installed", lambda pid: True if pid in source_plugins else orig_installed(pid))

    def deny_network(*_a, **_kw):
        raise AssertionError("real network call forbidden")

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("OM_FEISHU_BOT_APP_ID", "fixture-app")
    monkeypatch.setenv("OM_FEISHU_BOT_USER_OPEN_ID", "ou_legacy")
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(fg_mod, "build_ready_futu_gateway", lambda **_kw: gateway)
    monkeypatch.setattr(fg_mod, "build_ready_futu_quote_gateway", lambda **_kw: gateway)
    monkeypatch.setattr(chain_mod, "build_ready_futu_quote_gateway", lambda **_kw: gateway)
    monkeypatch.setattr(snap_mod, "build_ready_futu_quote_gateway", lambda **_kw: gateway)
    monkeypatch.setattr(chain_mod, "get_trading_date", lambda _m: TRADING_DAY)
    monkeypatch.setattr("src.application.opend_utils.get_trading_date", lambda _m: TRADING_DAY)
    monkeypatch.setattr(
        "src.application.earnings_calendar.prefetch_market_earnings_calendars",
        lambda **kw: {"schema_version": "opend_earnings_calendar.v1", "source": "opend", "market_count": 1, "markets": {}},
    )
    monkeypatch.setattr(exec_mod, "seal_run_fx_snapshot", lambda **_kw: (None, "f" * 64))
    if seal_raises:
        monkeypatch.setattr(exec_mod, "seal_required_data_snapshot", lambda **_kw: (_ for _ in ()).throw(RuntimeError("seal failed")))

    def fake_prepare_portfolio(**kwargs):
        out = {}
        for account, state_dir in kwargs["account_state_dirs"].items():
            authority = kwargs["account_config_authorities"][account]
            state_dir = Path(state_dir)
            state_dir.mkdir(parents=True, exist_ok=True)
            manifest_path = state_dir / "prepared_portfolio_context.v1.json"
            if break_account_config == account:
                manifest = {
                    "schema_version": "prepared_portfolio_context.v1",
                    "run_id": kwargs["run_id"],
                    "account": account,
                    "status": "unavailable",
                    "reason": "portfolio_context_corrupt",
                    "error_code": "ACCOUNT_CONFIG_PREPARED_CONTEXT_INVALID",
                    "account_config_sha256": authority.account_config_sha256,
                }
                atomic_write_json(manifest_path, manifest)
                out[account] = {**manifest, "manifest_path": str(manifest_path), "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()}
                continue
            context = {
                "filters": {"account": account},
                "portfolio_source_name": "futu",
                "source_account_identifiers": [account],
                "source_observed_at": f"{TRADING_DAY.isoformat()}T02:00:01+00:00",
                "source_observation_status": "trusted",
                "stocks_by_symbol": {},
                "fx_snapshot_sha256": kwargs.get("fx_snapshot_sha256"),
            }
            ctx_path = state_dir / "portfolio_context.json"
            atomic_write_json(ctx_path, context)
            manifest = {
                "schema_version": "prepared_portfolio_context.v1",
                "run_id": kwargs["run_id"],
                "account": account,
                "status": "ready",
                "account_config_sha256": authority.account_config_sha256,
                "portfolio_context_relpath": ctx_path.name,
                "payload_sha256": hashlib.sha256(ctx_path.read_bytes()).hexdigest(),
                "portfolio_source_name": "futu",
                "portfolio_source_account": account,
            }
            atomic_write_json(manifest_path, manifest)
            out[account] = {**manifest, "manifest_path": str(manifest_path), "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()}
        return out

    def fake_prepare_options(**kwargs):
        manifests = {}
        for account, authority in kwargs["account_config_authorities"].items():
            state_dir = Path(kwargs["base"]) / "output_runs" / kwargs["run_id"] / "accounts" / account / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            manifest_path = state_dir / PREPARED_OPTION_POSITIONS_MANIFEST_NAME
            manifest = {
                "schema_version": PREPARED_OPTION_POSITIONS_CONTEXT_SCHEMA,
                "run_id": kwargs["run_id"],
                "account": account,
                "status": "ready",
                "account_config_sha256": authority.account_config_sha256,
                "run_fx_snapshot_sha256": kwargs.get("fx_snapshot_sha256"),
            }
            atomic_write_json(manifest_path, manifest)
            manifests[account] = {**manifest, "manifest_path": str(manifest_path), "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()}
        return PreparedOptionPositionsBatch(
            manifests=manifests,
            position_records_by_account={a: [] for a in manifests},
            unavailable_by_account={},
            observed_at_utc=f"{TRADING_DAY.isoformat()}T02:00:01+00:00",
            ledger_read_count=1,
            fx_observation_count=1,
        )

    monkeypatch.setattr(exec_mod, "prepare_portfolio_contexts", fake_prepare_portfolio)
    monkeypatch.setattr(exec_mod, "prepare_option_positions_contexts", fake_prepare_options)
    monkeypatch.setattr(tick_mod, "resolve_config_contract", lambda *_a, **_kw: {})
    monkeypatch.setattr(tick_mod, "ensure_runtime_canonical_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(tick_mod, "ensure_runtime_schedule_matches_market", lambda *_a, **_kw: {"market": "hk"})
    monkeypatch.setattr(tick_mod, "ensure_runtime_config_freshness", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        tick_mod,
        "run_tick_guard_flow",
        lambda r: TickGuardOutcome(True, 0, r.base_cfg, r.accounts, r.default_account, ZoneInfo("Asia/Shanghai")),
    )

    decision_payload = {
        "schema_kind": "scheduler_decision",
        "schema_version": "1.0",
        "now_utc": f"{TRADING_DAY.isoformat()}T02:00:00+00:00",
        "now_market": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
        "now_beijing": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
        "in_run_window": True,
        "should_run_scan": True,
        "is_notify_window_open": True,
        "should_notify": True,
        "reason": "到达运行点 10:00：执行扫描并允许通知。",
        "next_run_utc": f"{TRADING_DAY.isoformat()}T02:00:00+00:00",
        "next_run_market": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
        "next_run_beijing": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
        "run_window_start_beijing": f"{TRADING_DAY.isoformat()}T09:30:00+08:00",
        "run_window_end_beijing": f"{TRADING_DAY.isoformat()}T16:00:00+08:00",
        "schedule_key": "schedule",
        "scheduled_scan_target_market": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
        "scheduled_target_market": f"{TRADING_DAY.isoformat()}T10:00:00+08:00",
    }
    sched_ctx = sched_ctx_mod.TickSchedulerContext(
        markets_to_run=["HK"],
        scheduler_markets=["HK"],
        state_path=runtime / "output_shared/state/scheduler_state_hk.json",
        scheduler_schedule_key="schedule",
        scheduler_ms=5,
        scheduler_decision=decision_payload,
        scheduler_view=SchedulerDecisionView.from_payload(decision_payload),
        notify_decision_by_account={a: True for a in ("lx", "sy")},
        scan_decision_by_account={
            a: {"should_run": True, "reason": decision_payload["reason"], "source": "account_scheduler", "scheduler_decision": decision_payload}
            for a in ("lx", "sy")
        },
        should_run_global=True,
        reason_global=decision_payload["reason"],
    )
    monkeypatch.setattr(
        tick_mod,
        "build_tick_scheduler_context",
        lambda _r: sched_ctx_mod.TickSchedulerOutcome(True, 0, sched_ctx, []),
    )

    sent_messages: list[dict] = []
    system_alerts: list[dict] = []
    monkeypatch.setattr(channel_plugins, "channel_plugin_installed", lambda _p: True)

    def fake_send(**kwargs):
        sent_messages.append({"target": kwargs.get("target"), "message": kwargs.get("message")})
        return {
            "delivery_confirmed": True,
            "attribution_route_key": notification_reminder_route_key(
                config={"notifications": kwargs["notifications"]}, base=REPO_ROOT
            ),
        }

    monkeypatch.setattr(
        notif_mod,
        "select_notification_delivery_adapter",
        lambda _p: SimpleNamespace(send_fn=fake_send, normalize_fn=lambda *, send_result: send_result, failure_stage="fixture"),
    )
    monkeypatch.setattr(notif_mod, "utc_now", lambda: f"{TRADING_DAY.isoformat()}T02:00:10+00:00")
    monkeypatch.setattr(cron_mod, "report_system_failure", lambda **kw: system_alerts.append(kw))

    def run_child_inprocess(command, **kw):
        child_argv = list(command[1:])
        if json_mode and "--json" not in child_argv:
            child_argv = ["--json", *child_argv]
        for k, v in kw["env"].items():
            if k.startswith("OM_"):
                monkeypatch.setenv(k, v)
        rc_inner = cli_main.main(child_argv)
        return subprocess.CompletedProcess(command, int(rc_inner))

    monkeypatch.setattr(cron_mod, "_run_tick_process_group", run_child_inprocess)
    rc = cron_mod.run_tick_cron(
        market="hk",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(runtime / "tick.lock"),
        runtime_root=runtime,
        preflight_config_fn=None,
        cwd=REPO_ROOT,
    )
    return SimpleNamespace(
        rc=rc,
        runtime=runtime,
        sent_messages=sent_messages,
        system_alerts=system_alerts,
        last_result=json.loads(last_result_path.read_text(encoding="utf-8")),
        tick_health=_tick_health_from_artifacts(
            shared_state_dir=runtime / "output_shared/state",
            market="hk",
            account_status={},
            read_json_object_or_empty=lambda p: json.loads(p.read_text(encoding="utf-8")) if p.exists() else {},
        ),
    )


@pytest.mark.parametrize("use_proactive_fanout", [True, False], ids=["multi-route-fanout", "legacy-single-route"])
@pytest.mark.parametrize("json_mode", [False, True], ids=["human", "json"])
def test_real_prefetch_all_market_closed_skips_gracefully_with_zero_exit_and_no_alert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    use_proactive_fanout: bool,
    json_mode: bool,
) -> None:
    gateway = _FakeGateway(market_state_by_code={code: "CLOSED" for _, code, _ in HK_SYMBOLS})
    morning_ok = {"status": "ok", "run_id": "morning-ok", "market": "hk", "accounts": ["lx", "sy"], "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=use_proactive_fanout,
        gateway=gateway,
        initial_last_result=morning_ok,
        json_mode=json_mode,
    )
    out = capsys.readouterr()

    assert res.rc == 0
    assert "EXEC_FAILED_RC_" not in out.err
    assert res.sent_messages == []
    assert res.system_alerts == []
    assert res.last_result == morning_ok
    assert res.tick_health["status"] == "ok"
    assert res.tick_health["reason_code"] == "TICK_COMPLETED"

    manifests = sorted((res.runtime / "output_runs").glob("*/state/required_data_snapshot_manifest.json"))
    assert len(manifests) == 1
    manifest_data = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest_data["status"] == "failed"
    assert manifest_data["summary"] == {"symbols_total": 4, "ready": 0, "failed": 4}
    assert all(
        row == {"status": "failed", "reason": "market_closed", "error_type": "RequiredDataFetchError"}
        for row in manifest_data["symbols"].values()
    )
    assert list((res.runtime / "output_runs").glob("*/accounts/*/state/daily_decision_brief_failure.*.json")) == []
    assert list((res.runtime / "output_runs").glob("*/state/child_tick_completion.json")) == []

    for acct in ("lx", "sy"):
        metrics_files = list((res.runtime / "output_runs").glob(f"*/accounts/{acct}/state/account_metrics.json"))
        assert len(metrics_files) == 1
        metrics = json.loads(metrics_files[0].read_text(encoding="utf-8"))
        assert metrics["account"] == acct
        assert metrics["ran_scan"] is False
        assert metrics["ran_pipeline"] is False
        assert metrics["should_notify"] is False
        assert metrics["scan_outcome"] == "market_closed_skipped"
        assert metrics["reason"] == "market_closed"
        assert metrics["typed_reason"] == "market_closed"
        assert metrics["snapshot_status"] == "failed"

    if json_mode:
        payload = json.loads(out.out)
        assert payload["ok"] is True
        assert payload["data"]["rc"] == 0
        assert payload["execution_stages"]["persisted_verified"]["status"] == "skipped"
        assert payload["execution_stages"]["notification_delivery"]["status"] == "skipped"
        assert payload["execution_stages"]["notification_delivery"]["reason"] == "no_daily_brief_delivery"
    else:
        assert "调度跳过" in out.out
        assert "本次结果来源不可用" not in out.out


def test_market_closed_skip_does_not_clear_prior_real_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateway = _FakeGateway(market_state_by_code={code: "CLOSED" for _, code, _ in HK_SYMBOLS})
    prior_fail = {"status": "failed", "run_id": "earlier-fail", "market": "hk", "accounts": ["lx", "sy"], "error_code": "TICK_EXEC_FAILED", "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=True,
        gateway=gateway,
        initial_last_result=prior_fail,
    )
    assert res.rc == 0
    assert res.sent_messages == []
    assert res.last_result == prior_fail
    assert res.tick_health["status"] == "failed"
    assert res.tick_health["reason_code"] == "TICK_EXEC_FAILED"


@pytest.mark.parametrize("use_proactive_fanout", [True, False], ids=["multi-route-fanout", "legacy-single-route"])
def test_partial_market_closed_with_one_unknown_market_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_proactive_fanout: bool,
) -> None:
    # 3 symbols market_closed, 1 symbol has valid last_price (planning succeeds)
    # but invalid market_state="UNKNOWN" -> manifest status="failed" with 3 market_closed + 1 non-market_closed -> MUST FAIL!
    states = {code: "CLOSED" for _, code, _ in HK_SYMBOLS}
    states["HK.09992"] = "UNKNOWN"
    gateway = _FakeGateway(market_state_by_code=states)
    morning_ok = {"status": "ok", "run_id": "morning-ok", "market": "hk", "accounts": ["lx", "sy"], "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=use_proactive_fanout,
        gateway=gateway,
        initial_last_result=morning_ok,
    )
    assert res.rc == 1
    assert len(res.sent_messages) == 2
    assert all("数据异常" in msg["message"] for msg in res.sent_messages)
    assert len(list((res.runtime / "output_runs").glob("*/accounts/*/state/daily_decision_brief_failure.HK.json"))) == 2
    manifests = sorted((res.runtime / "output_runs").glob("*/state/required_data_snapshot_manifest.json"))
    assert len(manifests) == 1
    manifest_data = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest_data["status"] == "failed"
    assert manifest_data["summary"] == {"symbols_total": 4, "ready": 0, "failed": 4}
    assert manifest_data["symbols"]["0700.HK"]["reason"] == "market_closed"
    assert manifest_data["symbols"]["9992.HK"]["reason"] != "market_closed"
    assert res.last_result["status"] == "failed"
    assert res.last_result["error_code"] == "TICK_EXEC_FAILED"


def test_partial_market_closed_with_one_missing_underlier_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 3 symbols market_closed, 1 symbol (HK.09992) missing from OpenD snapshot -> data_unavailable -> MUST FAIL!
    gateway = _FakeGateway(
        market_state_by_code={code: "CLOSED" for _, code, _ in HK_SYMBOLS},
        fail_codes={"HK.09992"},
    )
    morning_ok = {"status": "ok", "run_id": "morning-ok", "market": "hk", "accounts": ["lx", "sy"], "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=True,
        gateway=gateway,
        initial_last_result=morning_ok,
    )
    assert res.rc == 1
    assert len(res.sent_messages) == 2
    assert all("数据异常" in msg["message"] for msg in res.sent_messages)
    assert len(list((res.runtime / "output_runs").glob("*/accounts/*/state/daily_decision_brief_failure.HK.json"))) == 2
    assert res.last_result["status"] == "failed"
    assert res.last_result["error_code"] == "TICK_EXEC_FAILED"


def test_seal_exception_remains_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateway = _FakeGateway(market_state_by_code={code: "CLOSED" for _, code, _ in HK_SYMBOLS})
    morning_ok = {"status": "ok", "run_id": "morning-ok", "market": "hk", "accounts": ["lx", "sy"], "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=True,
        gateway=gateway,
        initial_last_result=morning_ok,
        seal_raises=True,
    )
    assert res.rc == 1
    assert res.last_result["status"] == "failed"
    assert res.last_result["error_code"] == "TICK_EXEC_FAILED"


@pytest.mark.parametrize("use_proactive_fanout", [True, False], ids=["multi-route-fanout", "legacy-single-route"])
def test_one_account_config_error_still_fails_closed_even_when_market_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_proactive_fanout: bool,
) -> None:
    gateway = _FakeGateway(market_state_by_code={code: "CLOSED" for _, code, _ in HK_SYMBOLS})
    morning_ok = {"status": "ok", "run_id": "morning-ok", "market": "hk", "accounts": ["lx", "sy"], "event_at_utc": f"{TRADING_DAY.isoformat()}T01:40:10Z"}

    res = _run_e2e_tick_cron(
        monkeypatch,
        tmp_path,
        use_proactive_fanout=use_proactive_fanout,
        gateway=gateway,
        initial_last_result=morning_ok,
        break_account_config="sy",
    )
    assert res.rc == 1
    assert res.last_result["status"] == "failed"
    assert res.last_result["error_code"] == "TICK_EXEC_FAILED"


def test_experience_mode_is_excluded_from_market_closed_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manifest, summary = _valid_market_closed_evidence(("0700.HK",))
    run_dir = tmp_path / "output_runs" / "exp-run"
    shared = run_dir / "required_data"
    shared.mkdir(parents=True, exist_ok=True)
    cfg = {
        "runtime": {"portfolio_timeout_sec": 1},
        "symbols": [{"symbol": "0700.HK", "broker": "HK", "sell_put": {"enabled": True}, "sell_call": {"enabled": False}}],
    }
    monkeypatch.setattr(exec_mod, "prefetch_required_data", lambda **_kw: summary)

    def fake_seal(**kwargs):
        atomic_write_json(kwargs["manifest_path"], manifest)
        return manifest

    monkeypatch.setattr(exec_mod, "seal_required_data_snapshot", fake_seal)
    monkeypatch.setattr(exec_mod, "resolve_experience_account_display_name", lambda **_kw: "模拟账户")
    monkeypatch.setattr(exec_mod, "run_one_account", lambda **_kw: (_ for _ in ()).throw(AssertionError("must hit barrier")))

    req = exec_mod.TickAccountExecutionRequest(
        account_ids=["lx"],
        account_workers=1,
        base=tmp_path,
        base_cfg=cfg,
        cfg_path=tmp_path / "config.hk.json",
        vpy=Path(sys.executable),
        markets_to_run=["HK"],
        scheduler_ms=1,
        scheduler_view={},
        notify_decision_by_account={"lx": False},
        should_run_global=True,
        reason_global="force",
        run_id="exp-run",
        run_dir=run_dir,
        shared_required=shared,
        accounts_root=tmp_path / "output_accounts",
        force_mode=True,
        smoke=False,
        no_send=True,
        scan_decision_by_account={"lx": {"should_run": True}},
        state_path=tmp_path / "scheduler_state.json",
        scheduler_schedule_key="schedule",
        runlog=SimpleNamespace(safe_event=lambda *_a, **_kw: None),
        audit_helper=SimpleNamespace(audit=lambda *_a, **_kw: None, fail_schema_validation=lambda **_kw: None),
        experience=True,
    )
    outcome = exec_mod.run_tick_account_execution(req)
    assert outcome.results[0].decision_reason == "required_data_snapshot_failed"
    assert outcome.scan_outcomes["lx"] is False
