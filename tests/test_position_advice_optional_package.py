"""Built-in independent Position Advice strategy module boundary and cold-start tests."""
from __future__ import annotations

import ast
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys

import pytest

from domain.domain.close_advice import evaluate_close_advice, select_close_advice_notification_rows
from tests.test_strict_close_advice import _input


ROOT = Path(__file__).resolve().parents[1]


def _run(code: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
        timeout=60, env={**os.environ, "OM_SECRET_BACKEND": "env"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("entry,args", [
    ("src.interfaces.cli.main", ["help"]),
    ("src.interfaces.cli.main", ["--version", "--json"]),
    ("src.interfaces.cli.main", ["--schema"]),
])
def test_core_public_startup_keeps_builtin_position_advice_cold(entry, args):
    _run(f'''
import sys
from importlib import import_module
assert import_module({entry!r}).main({args!r}) == 0
assert "domain.domain.position_advice" not in sys.modules
assert "om_position_advice_plugin" not in sys.modules
''')


def test_core_inputs_helpers_and_history_import_stay_lazy():
    _run('''
import sys
from domain.domain.close_advice import (
    CloseAdviceInput, evaluate_close_advice,
    safe_float, safe_int, sort_advice_rows, select_close_advice_notification_rows,
)
from src.application.position_advice_plugin import position_advice_plugin_status
import src.application.agent_tools.close_advice_read_impl
from tests.test_strict_close_advice import _input
inp = _input()
assert isinstance(inp, CloseAdviceInput) and inp.input_source == "ledger"
assert inp.input_id is None and inp.input_as_of_utc is None
assert safe_float("nan") is None and safe_int(True) is None
assert sort_advice_rows([]) == [] and select_close_advice_notification_rows([]) == []
assert position_advice_plugin_status({"close_advice": {"enabled": True}}) == "available"
assert "domain.domain.position_advice" not in sys.modules
row = evaluate_close_advice(inp)
assert row["recommendation_state"] in {"close", "hold", "not_evaluable"}
assert "domain.domain.position_advice" in sys.modules
''')


def test_disabled_status_never_loads_builtin_policy():
    _run('''
import sys
import src.application.position_advice_plugin as boundary
for config in (None, {}, {"close_advice": {"enabled": False}}):
    assert boundary.position_advice_plugin_status(config) == "disabled"
assert "domain.domain.position_advice" not in sys.modules
assert "om_position_advice_plugin" not in sys.modules
''')


def test_enabled_status_checks_availability_without_importing_policy():
    _run('''
import sys
from src.application.position_advice_plugin import position_advice_plugin_status, require_position_advice_plugin
assert position_advice_plugin_status({"close_advice": {"enabled": True}}) == "available"
assert "domain.domain.position_advice" not in sys.modules
plugin = require_position_advice_plugin()
assert callable(plugin.evaluate_close_advice) and callable(plugin.format_close_advice_reason)
''')


def test_stale_residual_external_package_cannot_hijack_builtin_policy(tmp_path):
    package = tmp_path / "om_position_advice_plugin"
    package.mkdir()
    (package / "__init__.py").write_text("raise AssertionError('stale external package must never be loaded')\n")
    _run(f"import sys; from pathlib import Path; sys.path.insert(0, {str(tmp_path)!r})\n" + f'''
import src
from src.application.position_advice_plugin import require_position_advice_plugin
from domain.domain.close_advice import evaluate_close_advice
from tests.test_strict_close_advice import _input
mod = require_position_advice_plugin()
assert Path(mod.__file__).resolve().is_relative_to((Path({str(ROOT)!r}) / "domain/domain/position_advice").resolve())
row = evaluate_close_advice(_input())
assert row["evaluation_status"] == "priced"
import om_position_advice_plugin as legacy
assert legacy.evaluate_close_advice is mod.evaluate_close_advice
''')


@pytest.mark.parametrize("option_type,spot", [("put", 120), ("call", 80)])
def test_manual_identity_has_same_economics_without_ledger_lot(option_type, spot):
    ledger = evaluate_close_advice(_input(option_type=option_type, spot=spot))
    manual = evaluate_close_advice(_input(
        option_type=option_type, spot=spot, position_lot_id=None,
        input_source="user_provided", input_id="holding-1", input_as_of_utc="2026-06-01T14:30:00Z",
    ))
    identity = {"position_lot_id", "input_source", "input_id", "input_as_of_utc"}
    assert {k: v for k, v in manual.items() if k not in identity} == {
        k: v for k, v in ledger.items() if k not in identity
    }
    assert manual["position_lot_id"] is None
    assert manual["input_source"] == "user_provided"
    assert manual["input_id"] == "holding-1"
    assert manual["input_as_of_utc"] == "2026-06-01T14:30:00Z"


@pytest.mark.parametrize("overrides,flag", [
    ({"position_lot_id": None}, "missing_position_lot_id"),
    ({"position_lot_id": None, "input_source": "user_provided"}, "missing_input_id"),
    ({"input_source": "user_provided", "input_id": "manual-1"}, "manual_position_has_ledger_lot"),
    ({"input_source": "unknown"}, "invalid_input_source"),
])
def test_identity_errors_are_not_evaluable(overrides, flag):
    row = evaluate_close_advice(_input(**overrides))
    assert row["recommendation_state"] == "not_evaluable"
    assert flag in row["data_quality_flags"]


@pytest.mark.parametrize("option_type,spot,otm", [("put", 120, True), ("call", 120, False)])
@pytest.mark.parametrize("missing", [
    "premium", "estimated_open_fee", "estimated_close_fee", "fee_calc_status", "fee_calc_basis",
])
def test_missing_cost_or_fees_keeps_independent_diagnostics_only(option_type, spot, otm, missing):
    inp = replace(_input(option_type=option_type, spot=spot), **{missing: None})
    row = evaluate_close_advice(inp)
    assert row["recommendation_state"] == "not_evaluable"
    assert row["is_otm"] is otm
    assert row["spread_ratio"] == pytest.approx((0.08 - 0.07) / 0.075)
    assert row["bid"] == 0.07 and row["ask"] == 0.08 and row["dte"] == 30
    for metric in ("net_capture_ratio", "estimated_pnl_if_close_net", "remaining_max_annualized_return"):
        assert row[metric] is None


def test_invalid_quote_does_not_acquire_plausible_spread():
    row = evaluate_close_advice(_input(bid=0.09, ask=0.08, estimated_close_fee=None))
    assert row["recommendation_state"] == "not_evaluable"
    assert row["is_otm"] is True
    assert row["spread_ratio"] is None


@pytest.mark.parametrize("mode", ["historical", "unavailable", "", None, "CURRENT"])
def test_explicit_noncurrent_rows_are_never_notifiable(mode):
    row = evaluate_close_advice(_input())
    assert select_close_advice_notification_rows([row]) == [row]  # legacy report compatibility
    assert select_close_advice_notification_rows([{**row, "assessment_mode": "current"}])
    assert select_close_advice_notification_rows([{**row, "assessment_mode": mode}]) == []


def test_builtin_position_advice_is_pure_domain_and_unidirectional():
    package_dir = ROOT / "domain/domain/position_advice"
    assert package_dir.is_dir()
    assert not (ROOT / "plugins/position-advice").exists()
    for source in package_dir.glob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                       [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not any(m.split(".")[0] in {"src", "scripts"} for m in modules)
    assert "./plugins/position-advice" not in (ROOT / "requirements/dev.txt").read_text(encoding="utf-8")
    assert "position-advice" not in (ROOT / "requirements/runtime.txt").read_text(encoding="utf-8")


def test_builtin_position_advice_unavailable_reports_consistent_status_while_core_risk_stays_independent(
    tmp_path, monkeypatch,
):
    """When built-in position-advice is unavailable, disabled stays disabled, enabled reports unavailable, and core_risk stays ready."""
    from datetime import datetime, timezone
    import src.application.position_advice_plugin as boundary
    from src.application.close_advice_required_data import build_close_advice_required_data_plan
    from src.application.position_advice import evaluate_position_advice

    monkeypatch.setattr(boundary, "plugin_installed", lambda plugin_id: False if plugin_id == "position-advice" else True)
    assert boundary.position_advice_plugin_status({"close_advice": {"enabled": False}}) == "disabled"
    assert boundary.position_advice_plugin_status({"close_advice": {"enabled": True}}) == "unavailable"

    base_cfg = {
        "accounts": ["lx"],
        "portfolio": {"account": "lx", "broker": "富途"},
        "symbols": [{"symbol": "NVDA", "broker": "US", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}}],
    }
    manual_pos = [{
        "input_source": "user_provided", "input_id": "m-1", "input_as_of_utc": "2026-06-01T14:30:00Z",
        "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "put", "side": "short",
        "expiration": "2026-06-19", "strike": 100.0, "contracts_open": 1, "multiplier": 100, "currency": "USD", "premium": 2.0,
    }]
    now = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)

    # Enabled advice + core_risk_enabled=False -> unavailable
    cfg_advice_only = {**base_cfg, "close_advice": {"enabled": True, "core_risk_enabled": False}}
    plan_advice_only = build_close_advice_required_data_plan(
        run_id="unavail-advice-only", run_started_at_utc=now,
        account_configs={"lx": cfg_advice_only}, base_config=cfg_advice_only,
        markets_to_run=["US"], position_records_by_account={},
        manual_positions_by_account={"lx": manual_pos},
    )
    assert plan_advice_only["accounts"]["lx"]["status"] == "unavailable"

    # Enabled advice + core_risk_enabled=True -> core_risk stays ready (core_risk_only), independent of plugin availability!
    cfg_with_core = {**base_cfg, "close_advice": {"enabled": True, "core_risk_enabled": True}}
    plan_with_core = build_close_advice_required_data_plan(
        run_id="unavail-with-core", run_started_at_utc=now,
        account_configs={"lx": cfg_with_core}, base_config=cfg_with_core,
        markets_to_run=["US"], position_records_by_account={},
        manual_positions_by_account={"lx": manual_pos},
    )
    assert plan_with_core["accounts"]["lx"]["status"] == "ready"
    assert plan_with_core["accounts"]["lx"]["requirements"][0]["requirement_purpose"] == "core_risk_only"

    # Active evaluation also reports plugin unavailable consistently
    eval_res = evaluate_position_advice(
        {"account": "lx", "positions": manual_pos},
        config=cfg_advice_only,
        config_path=tmp_path / "config.us.json",
        base_dir=ROOT,
        runtime_root=tmp_path,
        now_utc=now,
    )
    assert eval_res["status"] == "unavailable"
    assert eval_res["reason"] == "持仓建议不可用"


def test_builtin_position_advice_rejects_symlink_escape_but_allows_symlinked_release_root(tmp_path):
    """A symlinked domain/domain/position_advice escaping release root is rejected; a symlinked release root stays valid."""
    import shutil
    from src.application.plugin_runtime import builtin_plugin_available
    from src.application import service_upgrade as upgrade

    # 1. Build a normal release copy AND a symlinked release root (`current -> release`)
    rel = tmp_path / "releases" / "1.0.1"
    for item in (
        "VERSION",
        "src/__init__.py",
        "src/application/__init__.py",
        "src/application/plugin_runtime.py",
        "src/application/position_advice_plugin.py",
        "domain/__init__.py",
        "domain/domain/__init__.py",
        "domain/domain/close_advice.py",
        "domain/domain/close_advice_contracts.py",
        "domain/domain/option_position_identity.py",
        "domain/domain/trade_contract_identity.py",
        "domain/domain/symbol_identity.py",
        "domain/domain/money.py",
        "domain/domain/expiration_dates.py",
    ):
        dst = rel / item
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / item, dst)
    shutil.copytree(
        ROOT / "domain/domain/position_advice",
        rel / "domain/domain/position_advice",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    current = tmp_path / "current"
    current.symlink_to(rel, target_is_directory=True)

    # Normal release root AND symlinked release root (`current`) are both available!
    assert builtin_plugin_available("position-advice", repo_root=rel) is True
    assert builtin_plugin_available("position-advice", repo_root=current) is True

    # 2. Replace `domain/domain/position_advice` with a symlink pointing OUTSIDE the release tree
    outside = tmp_path / "outside_rogue_advice"
    shutil.copytree(rel / "domain/domain/position_advice", outside)
    shutil.rmtree(rel / "domain/domain/position_advice")
    (rel / "domain/domain/position_advice").symlink_to(outside, target_is_directory=True)

    assert builtin_plugin_available("position-advice", repo_root=rel) is False
    assert builtin_plugin_available("position-advice", repo_root=current) is False

    # And isolated subprocess running inside `rel` also sees plugin_installed == False and never loads it!
    proc = subprocess.run(
        [
            sys.executable, "-I", "-c",
            "import sys\n"
            f"sys.path.insert(0, {str(rel)!r})\n"
            "from src.application.plugin_runtime import plugin_installed\n"
            "assert plugin_installed('position-advice') is False\n"
            "assert 'domain.domain.position_advice' not in sys.modules\n",
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # And _validate_optional_runtime rejects the escaped symlink target too!
    py = rel / ".venv/bin/python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
    py.chmod(0o755)
    with pytest.raises(RuntimeError):
        upgrade._validate_optional_runtime(
            target_dir=rel, include_pm=False, include_longbridge=False,
            include_position_advice=False, position_advice_builtin=True,
            run_cmd=subprocess.run, operations=[],
        )
