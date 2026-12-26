"""Offline tests for non-config business write guards (`om withdrawals correct` and `om version update`)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.application import withdrawal_reserve as reserve_service
from src.application.agent_tools import withdrawals as withdrawals_tool
from src.application.config_yaml_init import init_yaml_config
from src.application.version_check import update_local_version
from src.interfaces.cli import main as cli_main

REPO = Path(__file__).resolve().parents[1]

NOW = datetime(2026, 11, 26, 3, tzinfo=timezone.utc)
SOURCE_RECORD = {
    "record_id": "pm1",
    "account": "lx",
    "broker": "富途",
    "currency": "HKD",
    "flow_date": "2026-11-25",
    "amount": "-10000",
}
ACTUAL_FLOW = {
    "cashflow_id": "flow1",
    "clearing_date": "2026-11-25",
    "currency": "HKD",
    "cashflow_type": "其他",
    "cashflow_direction": "OUT",
    "cashflow_amount": "-10000",
    "cashflow_remark": "",
}


def _fake_pm(rows: list[dict[str, Any]]):
    return SimpleNamespace(
        read_cash_flows=lambda **kwargs: {
            "schema_version": "portfolio.cash_flows.v1",
            "account": "lx",
            "source_identity": "pm.cash_flow",
            "complete": True,
            "records": rows,
            "row_errors": [],
            "freshness": {
                "status": "fresh",
                "trust_status": "trusted",
                "observed_at_utc": NOW.isoformat(),
            },
        }
    )


class _FakeGateway:
    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.rows = list(rows or [])

    def get_cash_flows(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [row for row in self.rows if row["clearing_date"] == kwargs["clearing_date"]]

    def get_account_balance(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "hk_cash": 90000,
                "us_cash": 0,
                "cn_cash": 0,
                "pending_asset": 0,
                "currency": "CNH",
                "fund_assets": 0,
            }
        ]

    def close(self) -> None:
        return None


def _write_runtime_cfg(tmp_path: Path, *, account_id: str = "12345") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "config.yaml"
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=tmp_path,
        markets=["us"],
        futu_acc_id=account_id,
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    return tmp_path / "config.us.json"


def _seed_withdrawal_state(tmp_path: Path) -> tuple[Path, Path]:
    cfg_path = _write_runtime_cfg(tmp_path)
    db_path = tmp_path / "output_shared" / "state" / "withdrawal_reserve.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    obs = reserve_service.observe(
        cfg={},
        account="lx",
        account_id="12345",
        environment="REAL",
        gateway=_FakeGateway(),
        client=_fake_pm([SOURCE_RECORD]),
        path=db_path,
        now=NOW,
    )
    assert obs["reserved_by_currency"] == {"HKD": 10000}
    return cfg_path, db_path


def test_withdrawals_correct_preview_guards_stale_hash_idempotency_and_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path, db_path = _seed_withdrawal_state(tmp_path)
    pm_rows = [dict(SOURCE_RECORD)]

    from src.application import withdrawal_correction as corr_mod
    from src.infrastructure import futu_gateway as futu_gw_mod

    monkeypatch.setattr(futu_gw_mod, "build_ready_futu_broker_gateway", lambda **kwargs: _FakeGateway([ACTUAL_FLOW]))
    monkeypatch.setattr(corr_mod, "resolve_portfolio_management_client", lambda *args, **kwargs: _fake_pm(pm_rows))
    monkeypatch.setattr(corr_mod, "database_path", lambda *_args, **_kwargs: db_path)
    monkeypatch.setattr(corr_mod, "datetime", SimpleNamespace(now=lambda tz=None: NOW))

    base_args = [
        "withdrawals", "correct",
        "--config-path", str(cfg_path),
        "--account", "lx",
        "--record-id", "pm1",
        "--action", "settle",
        "--flow-id", "flow1",
        "--reason", "bank receipt",
        "--actor", "operator",
        "--json",
    ]

    # 1. Preview mode NEVER enters write branch even if --expected-hash / --operation-id are passed.
    rc_preview = cli_main.main([*base_args, "--expected-hash", "any-hash", "--operation-id", "op-ignored"])
    assert rc_preview == 0
    preview_env = json.loads(capsys.readouterr().out)
    assert preview_env["ok"] is True
    preview_data = preview_env["data"]
    assert preview_data["applied"] is False
    assert preview_data["dry_run"] is True
    assert preview_data["write_applied"] is False
    assert preview_data["preview_hash"]
    assert isinstance(preview_data["before_summary"], dict)
    assert isinstance(preview_data["after_summary"], dict)
    preview_hash = preview_data["preview_hash"]

    # 2. Missing --confirm, --operation-id, or --expected-hash is rejected before write.
    for bad_extra in (
        ["--apply"],
        ["--confirm"],
        ["--apply", "--confirm", "--expected-hash", preview_hash],
        ["--apply", "--confirm", "--operation-id", "op-1"],
    ):
        rc_bad = cli_main.main([*base_args, *bad_extra])
        assert rc_bad == 2
        err_env = json.loads(capsys.readouterr().out)
        assert err_env["ok"] is False
        assert err_env["error"]["code"] == "CONFIRMATION_REQUIRED"

    # 3. Stale preview hash is rejected with STALE_PREVIEW.
    rc_stale = cli_main.main([*base_args, "--apply", "--confirm", "--expected-hash", "0" * 64, "--operation-id", "op-stale"])
    assert rc_stale == 2
    stale_env = json.loads(capsys.readouterr().out)
    assert stale_env["ok"] is False
    assert stale_env["error"]["code"] == "STALE_PREVIEW"

    # 4. Valid apply succeeds and writes audit/state.
    rc_apply = cli_main.main([*base_args, "--apply", "--confirm", "--expected-hash", preview_hash, "--operation-id", "op-1"])
    assert rc_apply == 0
    apply_env = json.loads(capsys.readouterr().out)
    assert apply_env["ok"] is True
    assert apply_env["data"]["applied"] is True
    assert apply_env["data"]["write_applied"] is True
    assert apply_env["data"]["dry_run"] is False
    assert apply_env["data"]["audit_id"] == "op-1"

    # 5. Idempotent replay with same operation_id + same request succeeds identically.
    rc_replay = cli_main.main([*base_args, "--apply", "--confirm", "--expected-hash", preview_hash, "--operation-id", "op-1"])
    assert rc_replay == 0
    replay_env = json.loads(capsys.readouterr().out)
    assert replay_env["ok"] is True
    assert replay_env["data"]["applied"] is True

    # 6. Same operation_id with different request/hash is rejected.
    rc_conflict = cli_main.main([
        "withdrawals", "correct",
        "--config-path", str(cfg_path),
        "--account", "lx",
        "--record-id", "pm1",
        "--action", "cancel",
        "--reason", "different action",
        "--actor", "operator",
        "--apply", "--confirm",
        "--expected-hash", preview_hash,
        "--operation-id", "op-1",
        "--json",
    ])
    assert rc_conflict == 2
    conflict_env = json.loads(capsys.readouterr().out)
    assert conflict_env["ok"] is False

    # 7. Unconfigured account is rejected.
    rc_unconf = cli_main.main([
        "withdrawals", "correct",
        "--config-path", str(cfg_path),
        "--account", "unknown_acct",
        "--record-id", "pm1",
        "--action", "settle",
        "--reason", "x",
        "--actor", "operator",
        "--json",
    ])
    assert rc_unconf == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 8. Multi-physical-account binding (account configured with two futu account IDs) is rejected.
    multi_dir = tmp_path / "multi"
    multi_cfg = _write_runtime_cfg(multi_dir, account_id="111")
    cfg_obj = json.loads(multi_cfg.read_text(encoding="utf-8"))
    cfg_obj["account_settings"]["lx"]["futu"]["account_ids"] = ["111", "222"]
    multi_cfg.write_text(json.dumps(cfg_obj, indent=2), encoding="utf-8")
    rc_multi = cli_main.main([
        "withdrawals", "correct",
        "--config-path", str(multi_cfg),
        "--account", "lx",
        "--record-id", "pm1",
        "--action", "settle",
        "--reason", "x",
        "--actor", "operator",
        "--json",
    ])
    assert rc_multi == 2
    multi_env = json.loads(capsys.readouterr().out)
    assert multi_env["ok"] is False


def test_version_update_manual_auto_stale_digest_and_confirm_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    version_file = fake_repo / "VERSION"
    version_file.write_text("4.6.100\n", encoding="utf-8")

    # Redirect repo_base inside cli.main so repository VERSION is NEVER touched.
    monkeypatch.setattr(cli_main, "repo_base", lambda: fake_repo)

    # 1. Manual preview (default dry-run) does not touch VERSION.
    rc_prev = cli_main.main(["version", "update", "--bump", "patch", "--json"])
    assert rc_prev == 0
    prev_env = json.loads(capsys.readouterr().out)
    assert prev_env["ok"] is True
    assert prev_env["data"]["dry_run"] is True
    assert prev_env["data"]["write_applied"] is False
    assert prev_env["data"]["target_version"] == "4.6.101"
    assert version_file.read_text(encoding="utf-8").strip() == "4.6.100"

    # 2. Missing --confirm is rejected with CONFIRMATION_REQUIRED.
    rc_no_confirm = cli_main.main(["version", "update", "--bump", "patch", "--apply", "--json"])
    assert rc_no_confirm == 2
    no_confirm_env = json.loads(capsys.readouterr().out)
    assert no_confirm_env["ok"] is False
    assert no_confirm_env["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert version_file.read_text(encoding="utf-8").strip() == "4.6.100"

    # 3. Manual apply with --apply --confirm updates isolated VERSION.
    rc_apply = cli_main.main(["version", "update", "--bump", "patch", "--apply", "--confirm", "--json"])
    assert rc_apply == 0
    apply_env = json.loads(capsys.readouterr().out)
    assert apply_env["ok"] is True
    assert apply_env["data"]["dry_run"] is False
    assert apply_env["data"]["write_applied"] is True
    assert apply_env["data"]["before_summary"]["version"] == "4.6.100"
    assert apply_env["data"]["after_summary"]["version"] == "4.6.101"
    assert version_file.read_text(encoding="utf-8").strip() == "4.6.101"

    # 4. --bump auto preview + stale recommendation_digest rejection (using offline recommendation stub).
    stub_state = {"digest": "sha256:" + "a" * 64, "base": "4.6.101", "target": "4.6.102"}

    def fake_recommendation(*, base_dir: Path, remote_name: str = "origin", **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "recommended",
            "remote_name": remote_name,
            "base": {"version": stub_state["base"], "tag": f"v{stub_state['base']}", "commit": "1" * 40},
            "recommendation": {"bump": "patch", "target_version": stub_state["target"], "reasons": ["bug fix"]},
            "recommendation_digest": stub_state["digest"],
            "unreleased": {"sections": {"Bug Fixes": ["fix"]}},
        }

    def wrapped_update_local_version(*args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["recommendation_fn"] = fake_recommendation
        return update_local_version(*args, **kwargs)

    import src.application.version_check as version_check_mod
    monkeypatch.setattr(version_check_mod, "update_local_version", wrapped_update_local_version)

    rc_auto_prev = cli_main.main(["version", "update", "--bump", "auto", "--json"])
    assert rc_auto_prev == 0
    auto_prev_env = json.loads(capsys.readouterr().out)
    assert auto_prev_env["ok"] is True
    assert auto_prev_env["data"]["dry_run"] is True
    assert auto_prev_env["data"]["recommendation_digest"] == "sha256:" + "a" * 64

    # Simulate recommendation drift -> stale digest must exit 2 with STALE_PREVIEW and leave VERSION unchanged.
    stub_state["digest"] = "sha256:" + "b" * 64
    rc_auto_stale = cli_main.main([
        "version", "update",
        "--bump", "auto",
        "--apply", "--confirm",
        "--recommendation-digest", "sha256:" + "a" * 64,
        "--expected-base-version", "4.6.101",
        "--expected-target-version", "4.6.102",
        "--json",
    ])
    assert rc_auto_stale == 2
    auto_stale_env = json.loads(capsys.readouterr().out)
    assert auto_stale_env["ok"] is False
    assert auto_stale_env["error"]["code"] == "STALE_PREVIEW"
    assert version_file.read_text(encoding="utf-8").strip() == "4.6.101"
