"""End-to-end and contract tests for `om option-positions attribution-batch` and shared batch attribution."""
from __future__ import annotations

from copy import deepcopy
import io
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control import attribution_operations as bot_ops
from src.application.bot.control import command_parser as bot_parser
from src.application.config_yaml import build_yaml_runtime_config_file
from src.application.config_yaml_init import init_yaml_config
from src.application.ledger import api as ledger_api
from src.application.ledger import trade_attribution as ledger_attr
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.trades import attribution as trades_attribution
from src.application.wheel.config import resolve_wheel_activation_descriptor
from src.interfaces.cli import main as cli_main
import yaml
from test_attribution_conflict_decision import _conflict, _statuses
from test_manual_wheel_restoration import _capacity, _view
from test_trade_attribution_full_branches import EVIDENCE, NOW, _ingest
from test_trade_attribution_meituan import _meituan_repo, _ms

REPO = Path(__file__).resolve().parents[1]


def _seed_three_member_conflict_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Create a real runtime instance with 3 interlocked conflicted short Calls (1 multi + 2 single)."""
    initial = _ms("2026-09-28T00:00:00Z")
    monkeypatch.setattr("time.time", lambda: initial / 1000)
    repo, config, _ = _meituan_repo(tmp_path / "seed", call_contracts=3)
    view = _view(repo, config, complete=True, now=initial)
    multi = next(row for row in view["rows"] if row["contracts_open"] == 3)
    branches = sorted(candidate["wheel_branch_id"] for candidate in multi["candidates"])
    selected = tuple(branches[:3])
    ledger_api.apply_trade_attribution(
        repo,
        account="lx",
        market="hk",
        config=config,
        execution_key=multi["execution_key"],
        candidate_id="wheel-multi:" + canonical_sha256(sorted(selected))[:24],
        expected_input_hash=multi["input_hash"],
        request_id="orig:multi",
        actor="test:op",
        combo_evidence=EVIDENCE,
        capacity_observation=_capacity(repo, initial),
        combo_mode="confirm",
        manual=True,
        wheel_branch_ids=selected,
    )
    for name, stamp, branch in (
        ("prior-single", "2026-09-29T00:00:00Z", branches[3]),
        ("new-later", "2026-10-06T07:34:03Z", branches[4]),
    ):
        instant = _ms(stamp) + 1000
        monkeypatch.setattr("time.time", lambda instant=instant: instant / 1000)
        execution, _ = _ingest(repo, config, tmp_path / "seed", deal_id=name, occurred_at=stamp)
        row = next(
            item
            for item in _view(repo, config, complete=True, now=instant)["rows"]
            if item["execution_key"] == execution
        )
        ledger_api.apply_trade_attribution(
            repo,
            account="lx",
            market="hk",
            config=config,
            execution_key=execution,
            candidate_id="wheel:" + branch,
            expected_input_hash=row["input_hash"],
            request_id="orig:" + name,
            actor="test:op",
            combo_evidence=EVIDENCE,
            capacity_observation=_capacity(repo, instant),
            combo_mode="confirm",
            manual=True,
        )

    monkeypatch.setattr("time.time", lambda: NOW / 1000)
    monkeypatch.setattr(trades_attribution.time, "time", lambda: NOW / 1000)
    monkeypatch.setattr(ledger_attr.time, "time", lambda: NOW / 1000)
    original = [row for row in ledger_api.read_trade_attribution_facts(repo, account="lx") if row["contracts_open"]]
    assert len(original) == 3
    conflict_id = _conflict(
        repo,
        _view(repo, config, complete=True, now=NOW),
        keys=tuple(row["execution_key"] for row in original),
    )

    inst = tmp_path / "inst"
    inst.mkdir(parents=True, exist_ok=True)
    yaml_path = inst / "config.yaml"
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=yaml_path,
        runtime_output_dir=inst,
        markets=["hk"],
        futu_acc_id="1001",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        hk_symbols=["3690.HK"],
        symbol_policies={"3690.HK": {"strategy": "both", "csp_max_strike": 100, "cc_min_strike": 120}},
    )
    yaml_doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    yaml_doc["markets"]["hk"].setdefault("features", {})["wheel"] = {
        "accounts": ["lx"],
        "activation_by_account": {
            "lx": {
                "generation": 1,
                "activated_at_ms": _ms("2026-09-01T00:00:00Z"),
                "deactivated_at_ms": None,
            }
        },
    }
    yaml_path.write_text(yaml.safe_dump(yaml_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    cfg_path = inst / "config.hk.json"
    build_yaml_runtime_config_file(
        repo_root=REPO,
        market="hk",
        config_path=yaml_path,
        output_config_path=cfg_path,
        runtime_root=inst,
    )
    cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
    std_db = inst / "output_shared" / "state" / "option_positions.sqlite3"
    std_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo.db_path, std_db)
    std_repo = SQLiteOptionPositionsRepository(std_db)
    descriptor = resolve_wheel_activation_descriptor(cfg_obj, market="hk", account="lx")
    with std_repo._writer_connection(begin_immediate=True) as conn:
        current_hash = conn.execute(
            "SELECT policy_hash FROM wheel_activation_windows WHERE market='hk' AND account='lx'"
        ).fetchone()[0]
    if current_hash != descriptor["policy_hash"]:
        std_repo.append_wheel_policy_binding(
            market="hk",
            account="lx",
            generation=1,
            policy_hash=descriptor["policy_hash"],
            request_id="seed-rebind",
            request_hash="c" * 64,
            actor="test:seed",
        )
    obs = _capacity(std_repo, NOW)
    monkeypatch.setattr("src.application.wheel.capacity.observe_trade_attribution_capacity", lambda **_kw: obs)

    batch_members: list[dict[str, Any]] = []
    # Put the 3-contract multi-allocation member first as primary.
    ordered_original = sorted(original, key=lambda r: (0 if r["contracts"] == 3 else 1, r["execution_key"]))
    for fact in ordered_original:
        allocations = deepcopy(fact.get("wheel_call_allocations") or [])
        if allocations:
            batch_members.append({
                "execution_key": fact["execution_key"],
                "action": "wheel",
                "wheel_call_allocations": allocations,
            })
        else:
            batch_members.append({
                "execution_key": fact["execution_key"],
                "action": "wheel",
                "target_id": fact["wheel_branch_id"],
            })

    return {
        "inst": inst,
        "cfg_path": cfg_path,
        "repo": std_repo,
        "conflict_id": conflict_id,
        "original": ordered_original,
        "batch_payload": {
            "conflict_event_ids": [conflict_id],
            "members": batch_members,
        },
        "observation": obs,
    }


def _repo_state(repo: SQLiteOptionPositionsRepository) -> tuple[Any, Any, Any]:
    return deepcopy((repo.list_trade_events(), repo.list_wheel_events(account="lx"), repo.list_position_lots()))


def test_single_source_of_truth_shared_between_bot_and_cli() -> None:
    assert bot_parser.validate_attribution_batch is trades_attribution.validate_attribution_batch
    assert bot_ops.validate_attribution_batch is trades_attribution.validate_attribution_batch
    assert bot_ops._member_decision is trades_attribution.build_attribution_member_decision


@pytest.mark.parametrize("confirm_flag", ["--confirm", "--yes"])
@pytest.mark.parametrize("input_mode", ["json", "file", "stdin"])
def test_three_member_interlocked_conflict_end_to_end_via_native_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    confirm_flag: str,
    input_mode: str,
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    conflict_id = env["conflict_id"]
    batch_payload = env["batch_payload"]
    batch_text = json.dumps(batch_payload, ensure_ascii=False)

    # 1. `option-positions attribution --prepare-confirmation` exposes conflict_event_ids & unresolved_conflicts.
    rc_read = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution",
        "--account", "lx", "--config-path", str(cfg_path),
        "--prepare-confirmation", "--json",
    ])
    assert rc_read == 0
    read_env = json.loads(capsys.readouterr().out)
    assert read_env["ok"] is True
    read_data = read_env["data"]
    assert read_data["unresolved_conflicts"] == [{
        "conflict_event_id": conflict_id,
        "execution_keys": sorted(m["execution_key"] for m in batch_payload["members"]),
        "invalid_resolution_event_ids": [],
    }]
    primary_key = batch_payload["members"][0]["execution_key"]
    primary_row = next(r for r in read_data["rows"] if r["execution_key"] == primary_key)
    assert primary_row["status"] == "conflict"
    assert primary_row["conflict_event_ids"] == [conflict_id]
    primary_hash = primary_row["input_hash"]

    # Single-execution filter still exposes full interlocked execution_keys in unresolved_conflicts.
    rc_filtered = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution",
        "--account", "lx", "--config-path", str(cfg_path),
        "--execution-key", primary_key, "--prepare-confirmation", "--json",
    ])
    assert rc_filtered == 0
    filt_data = json.loads(capsys.readouterr().out)["data"]
    assert filt_data["rows"] == [primary_row]
    assert filt_data["unresolved_conflicts"] == read_data["unresolved_conflicts"]

    def _payload_args() -> list[str]:
        if input_mode == "json":
            return ["--batch-json", batch_text]
        if input_mode == "file":
            f = tmp_path / "batch.json"
            f.write_text(batch_text, encoding="utf-8")
            return ["--batch-file", str(f)]
        monkeypatch.setattr(sys, "stdin", io.StringIO(batch_text))
        return ["--batch-file", "-"]

    # 2. Default dry-run preview (omitting --request-id uses one-shot non-colliding preview ID) writes nothing.
    before = _repo_state(repo)
    rc_preview = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        *_payload_args(),
        "--json",
    ])
    assert rc_preview == 0
    preview_env = json.loads(capsys.readouterr().out)
    assert preview_env["ok"] is True
    assert preview_env["tool_name"] == "option-positions.attribution-batch"
    preview = preview_env["data"]
    assert preview["dry_run"] is True
    assert preview["write_applied"] is False
    assert preview["status"] == "planned"
    assert preview["expected_input_hash"] == primary_hash
    assert preview["primary_execution_key"] == primary_key
    assert preview["conflict_event_ids"] == [conflict_id]
    assert preview["remaining_conflict_event_ids"] == []
    assert preview["member_count"] == 3
    assert len(preview["proof_event_ids"]) == 3
    assert len(preview["resolution_event_ids"]) == 1
    assert preview["request_content"]["conflict_event_ids"] == [conflict_id]
    assert preview["request_id"].startswith("dry-run-preview:")
    assert _repo_state(repo) == before

    # 3. Apply with --apply + (--confirm | --yes) resolves conflict and restores all 3 members + trusted branches.
    req_id = f"cli-batch-{input_mode}-{confirm_flag.lstrip('-')}"
    rc_apply = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        *_payload_args(),
        "--expected-input-hash", primary_hash,
        "--request-id", req_id,
        "--actor", "operator:cli",
        "--apply", confirm_flag,
        "--json",
    ])
    assert rc_apply == 0
    apply_env = json.loads(capsys.readouterr().out)
    assert apply_env["ok"] is True
    applied = apply_env["data"]
    assert applied["dry_run"] is False
    assert applied["write_applied"] is True
    assert applied["status"] == "applied"
    assert applied["audit_id"] == req_id
    assert len(applied["proof_event_ids"]) == 3
    assert len(applied["resolution_event_ids"]) == 1
    assert applied["remaining_conflict_event_ids"] == []
    assert applied["request_content"]["conflict_event_ids"] == [conflict_id]
    assert _statuses(repo)[conflict_id]["resolved"] is True

    # Economics unchanged & all 3 members linked; all 5 branches trusted.
    after_events = repo.list_trade_events()
    assert after_events[:len(before[0])] == before[0]
    assert len(after_events) == len(before[0]) + 3
    assert all(
        ev["event_type"] == "adjust" and ev["contracts"] == float(ev["price"]) == float(ev["fees"]) == 0
        for ev in after_events[len(before[0]):]
    )
    current = {row["execution_key"]: row for row in ledger_api.read_trade_attribution_facts(repo, account="lx")}
    for orig in env["original"]:
        cur = current[orig["execution_key"]]
        assert cur["status"] == "linked"
        assert cur["contracts"] == orig["contracts"]
        assert cur["price"] == orig["price"]
        assert cur.get("wheel_branch_id") == orig.get("wheel_branch_id")
        assert cur.get("wheel_call_allocations") == orig.get("wheel_call_allocations")

    snap = ledger_api.read_trade_attribution_snapshot(repo, account="lx", market="hk")
    cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
    after_view = ledger_api.build_trade_attribution_view(
        snap, config=cfg_obj, account="lx", market="hk", now_ms=NOW, capacity_observation=env["observation"],
    )
    assert all(b["integrity_status"] == "trusted" for b in after_view["wheel_model"]["wheel_branches"])

    # 4. Idempotent retry (--apply and dry-run with same request_id) returns status="idempotent" with full resolution_event_ids and no provider I/O.
    stable = _repo_state(repo)
    monkeypatch.setattr(
        "src.application.wheel.capacity.observe_trade_attribution_capacity",
        lambda **_kw: pytest.fail("idempotent retry must not query provider"),
    )
    for is_apply in (True, False):
        flags = ["--apply", confirm_flag] if is_apply else ["--dry-run"]
        rc_retry = cli_main.main([
            "--no-local-env-file", "--runtime-root", str(inst),
            "option-positions", "attribution-batch",
            "--account", "lx", "--config-path", str(cfg_path),
            *_payload_args(),
            "--expected-input-hash", primary_hash,
            "--request-id", req_id,
            "--actor", "operator:cli",
            *flags,
            "--json",
        ])
        assert rc_retry == 0
        retry = json.loads(capsys.readouterr().out)["data"]
        assert retry["status"] == "idempotent"
        assert retry["write_applied"] is False
        assert retry["dry_run"] is (not is_apply)
        assert retry["proof_event_ids"] == applied["proof_event_ids"]
        assert retry["resolution_event_ids"] == applied["resolution_event_ids"]
        assert retry["request_content"] == applied["request_content"]
        assert retry["member_count"] == 3
        assert _repo_state(repo) == stable

    # 5. Same request_id with different payload is rejected fail-closed.
    altered = deepcopy(batch_payload)
    altered["members"][1] = {"execution_key": altered["members"][1]["execution_key"], "action": "ordinary"}
    rc_conflict_req = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        "--batch-json", json.dumps(altered),
        "--expected-input-hash", primary_hash,
        "--request-id", req_id,
        "--actor", "operator:cli",
        "--apply", confirm_flag,
        "--json",
    ])
    assert rc_conflict_req == 2
    err_env = json.loads(capsys.readouterr().out)
    assert err_env["ok"] is False and err_env["error"]["code"] == "INPUT_ERROR"
    assert _repo_state(repo) == stable


def test_attribution_batch_write_controls_errors_and_text_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    batch_text = json.dumps(env["batch_payload"], ensure_ascii=False)
    before = _repo_state(repo)

    base = [
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        "--batch-json", batch_text,
    ]

    # Check both default --format json (without global --json) and explicit --json return standard om_envelope + exit 2.
    cases = [
        (["--dry-run", "--apply"], "INPUT_ERROR"),
        (["--dry-run", "--confirm"], "INPUT_ERROR"),
        (["--dry-run", "--yes"], "INPUT_ERROR"),
        (["--confirm"], "CONFIRMATION_REQUIRED"),
        (["--yes"], "CONFIRMATION_REQUIRED"),
        (["--apply"], "CONFIRMATION_REQUIRED"),
        (["--apply", "--confirm"], "CONFIRMATION_REQUIRED"),
        (["--apply", "--confirm", "--expected-input-hash", "abc", "--request-id", "r1"], "CONFIRMATION_REQUIRED"),
    ]
    for extra, expected_code in cases:
        for mode_flags in ([], ["--json"]):
            rc = cli_main.main([*base, *extra, *mode_flags])
            assert rc == 2, (extra, mode_flags)
            out = json.loads(capsys.readouterr().out)
            assert out["ok"] is False
            assert out["tool_name"] == "option-positions.attribution-batch"
            assert out["error"]["code"] == expected_code
        # Text mode writes to stderr and exits 2 (never SystemExit(str) => 1).
        rc_txt = cli_main.main([*base, *extra, "--format", "text"])
        assert rc_txt == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert expected_code in captured.err

    # Stale expected_input_hash -> STALE_PREVIEW (exit 2)
    rc_stale = cli_main.main([
        *base,
        "--expected-input-hash", "0" * 64,
        "--request-id", "req-stale",
        "--actor", "operator:cli",
        "--apply", "--confirm", "--json",
    ])
    assert rc_stale == 2
    stale_out = json.loads(capsys.readouterr().out)
    assert stale_out["ok"] is False and stale_out["error"]["code"] == "STALE_PREVIEW"

    # Text-mode dry-run preview succeeds with exit 0.
    rc_txt_ok = cli_main.main([*base, "--format", "text"])
    assert rc_txt_ok == 0
    assert "[DRY_RUN]" in capsys.readouterr().out
    assert _repo_state(repo) == before


def test_attribution_batch_rejects_malformed_duplicate_oversized_and_unbounded_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    before = _repo_state(repo)

    base = [
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
    ]

    bad_jsons = [
        '{"conflict_event_ids":["c"],"members":[],"members":[]}',
        '{"conflict_event_ids":["c","c"],"members":[{"execution_key":"e","action":"ordinary"}]}',
        '{"conflict_event_ids":["c"],"members":[{"execution_key":"e","action":"ordinary","target_id":"w"}]}',
        '{"conflict_event_ids":["c"],"members":[{"execution_key":"e","action":"wheel"}]}',
        '{"conflict_event_ids":["c"],"members":[{"execution_key":"e","action":"ordinary","actor":"forged"}]}',
        json.dumps({"conflict_event_ids": ["c" * 17000], "members": [{"execution_key": "e", "action": "ordinary"}]}),
    ]
    for bad in bad_jsons:
        rc = cli_main.main([*base, "--batch-json", bad, "--json"])
        assert rc == 2
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["error"]["code"] == "INPUT_ERROR"

    # Oversized file (> 16 KiB) rejected via bounded read.
    big_file = tmp_path / "big.json"
    big_file.write_bytes(b"{" + b" " * 20000 + b"}")
    rc_big_file = cli_main.main([*base, "--batch-file", str(big_file), "--json"])
    assert rc_big_file == 2
    assert "16 KiB" in json.loads(capsys.readouterr().out)["error"]["message"]

    # Oversized stdin stream is read bounded (never consumes unbounded stream).
    class _BoundedProbeStream:
        def __init__(self) -> None:
            self.bytes_read = 0

        def read(self, n: int = -1) -> bytes:
            assert n > 0 and n <= trades_attribution.ATTRIBUTION_BATCH_MAX_BYTES + 1
            self.bytes_read += n
            return b"a" * n

        @property
        def buffer(self) -> "_BoundedProbeStream":
            return self

    probe = _BoundedProbeStream()
    monkeypatch.setattr(sys, "stdin", probe)
    rc_big_stdin = cli_main.main([*base, "--batch-file", "-", "--json"])
    assert rc_big_stdin == 2
    assert probe.bytes_read == trades_attribution.ATTRIBUTION_BATCH_MAX_BYTES + 1
    assert "16 KiB" in json.loads(capsys.readouterr().out)["error"]["message"]

    # Invalid UTF-8 & missing file -> INPUT_ERROR
    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    rc_utf8 = cli_main.main([*base, "--batch-file", str(bad_utf8), "--json"])
    assert rc_utf8 == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"

    rc_missing = cli_main.main([*base, "--batch-file", str(tmp_path / "missing.json"), "--json"])
    assert rc_missing == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INPUT_ERROR"
    assert _repo_state(repo) == before


def test_attribution_batch_guard_failure_and_permission_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    batch_text = json.dumps(env["batch_payload"], ensure_ascii=False)
    before = _repo_state(repo)

    # 1. Unconfigured account -> PERMISSION_DENIED
    rc_perm = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "other", "--config-path", str(cfg_path),
        "--batch-json", batch_text, "--json",
    ])
    assert rc_perm == 2
    perm_out = json.loads(capsys.readouterr().out)
    assert perm_out["ok"] is False and perm_out["error"]["code"] == "PERMISSION_DENIED"

    # 2. ledger_store_write_guard failure returns standard om_envelope (JSON) and exit 2 (text), writing nothing.
    from src.interfaces.cli import option_positions as op_cli

    fake_guard = {
        "ok": False,
        "errors": ["multiple populated ledger SQLite candidates detected"],
        "active": {"sqlite_path": str(repo.db_path), "runtime_root": str(inst), "runtime_root_source": "argument"},
        "remediation": ["re-run with --runtime-root /var/lib/options-monitor"],
    }
    monkeypatch.setattr(op_cli, "ledger_store_write_guard", lambda *_a, **_kw: fake_guard)

    common_apply = [
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        "--batch-json", batch_text,
        "--expected-input-hash", "a" * 64,
        "--request-id", "req-guard",
        "--actor", "operator:cli",
        "--apply", "--confirm",
    ]
    rc_guard_json = cli_main.main([*common_apply, "--json"])
    assert rc_guard_json == 2
    guard_env = json.loads(capsys.readouterr().out)
    assert guard_env["ok"] is False
    assert guard_env["tool_name"] == "option-positions.attribution-batch"
    assert guard_env["error"]["code"] == "CONFIG_ERROR"
    assert guard_env["error"]["details"]["ledger_store_guard"] == fake_guard

    rc_guard_txt = cli_main.main([*common_apply, "--format", "text"])
    assert rc_guard_txt == 2
    txt_cap = capsys.readouterr()
    assert txt_cap.out == ""
    assert "[LEDGER_FAIL]" in txt_cap.err
    assert _repo_state(repo) == before


def test_attribution_batch_supports_mixed_ordinary_and_wheel_decisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    mixed = deepcopy(env["batch_payload"])
    # Change one single-contract member to ordinary while keeping the other 2 on Wheel.
    mixed["members"][2] = {"execution_key": mixed["members"][2]["execution_key"], "action": "ordinary"}

    rc_preview = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        "--batch-json", json.dumps(mixed),
        "--json",
    ])
    assert rc_preview == 0
    preview = json.loads(capsys.readouterr().out)["data"]
    assert preview["status"] == "planned"
    primary_hash = preview["expected_input_hash"]

    rc_apply = cli_main.main([
        "--no-local-env-file", "--runtime-root", str(inst),
        "option-positions", "attribution-batch",
        "--account", "lx", "--config-path", str(cfg_path),
        "--batch-json", json.dumps(mixed),
        "--expected-input-hash", primary_hash,
        "--request-id", "req-mixed-ordinary",
        "--actor", "operator:cli",
        "--apply", "--confirm", "--json",
    ])
    assert rc_apply == 0
    applied = json.loads(capsys.readouterr().out)["data"]
    assert applied["status"] == "applied" and applied["write_applied"] is True
    facts = {row["execution_key"]: row for row in ledger_api.read_trade_attribution_facts(repo, account="lx")}
    assert facts[mixed["members"][2]["execution_key"]]["status"] == "ordinary"
    assert facts[mixed["members"][0]["execution_key"]]["status"] == "linked"
    assert facts[mixed["members"][1]["execution_key"]]["status"] == "linked"
    assert _statuses(repo)[env["conflict_id"]]["resolved"] is True


def test_apply_batch_trade_attribution_rejects_mismatched_ledger_identity_inside_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path, repo = env["inst"], env["cfg_path"], env["repo"]
    before = _repo_state(repo)
    _, config, authority, mapping = trades_attribution.attribution_runtime(
        config_key=None,
        config_path=str(cfg_path),
        account="lx",
        runtime_root=inst,
    )

    preview = trades_attribution.apply_batch_trade_attribution(
        repo,
        account="lx",
        config=config,
        runtime_root=Path(authority["runtime_root"]),
        mapping=mapping,
        batch=env["batch_payload"],
        expected_input_hash=None,
        request_id=None,
        actor=None,
        apply_changes=False,
    )
    assert preview["status"] == "planned"
    assert _repo_state(repo) == before

    tx_entered = 0
    in_tx_snapshot_reads = 0
    orig_tx = ledger_attr.with_sqlite_repo_transaction
    orig_read = ledger_attr.read_trade_attribution_snapshot

    def _spy_tx(tx_repo: Any, fn: Any, **kwargs: Any) -> Any:
        nonlocal tx_entered
        tx_entered += 1

        def _wrapped(active: Any, conn: Any) -> Any:
            assert conn is not None and conn.in_transaction
            return fn(active, conn)

        return orig_tx(tx_repo, _wrapped, **kwargs)

    def _spy_read(read_repo: Any, *, account: str, market: str, conn: Any = None) -> dict[str, Any]:
        nonlocal in_tx_snapshot_reads
        if conn is not None:
            in_tx_snapshot_reads += 1
        return orig_read(read_repo, account=account, market=market, conn=conn)

    monkeypatch.setattr(ledger_attr, "with_sqlite_repo_transaction", _spy_tx)
    monkeypatch.setattr(ledger_attr, "read_trade_attribution_snapshot", _spy_read)

    mismatched_identity = {**authority["ledger"], "identity_sha256": "0" * 64}
    with pytest.raises(AgentToolError) as exc_info:
        trades_attribution.apply_batch_trade_attribution(
            repo,
            account="lx",
            config=config,
            runtime_root=Path(authority["runtime_root"]),
            mapping=mapping,
            batch=env["batch_payload"],
            expected_input_hash=preview["expected_input_hash"],
            request_id="req-mismatched-identity",
            actor="operator:cli",
            apply_changes=True,
            expected_ledger_identity=mismatched_identity,
        )

    assert exc_info.value.code == "PERMISSION_DENIED"
    assert "账本文件已变化" in exc_info.value.message
    assert tx_entered == 1
    assert in_tx_snapshot_reads == 0
    assert _repo_state(repo) == before
    assert _statuses(repo)[env["conflict_id"]]["resolved"] is False


@pytest.mark.parametrize("runtime_root_before_cmd", [False, True])
def test_option_positions_attribution_direct_call_forwards_runtime_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runtime_root_before_cmd: bool,
) -> None:
    from src.application.agent_tools.positions import TRADE_ATTRIBUTION_READ_TOOL
    from src.interfaces.cli import option_positions as option_positions_cli

    env = _seed_three_member_conflict_instance(tmp_path, monkeypatch)
    inst, cfg_path = env["inst"], env["cfg_path"]
    conflict_id = env["conflict_id"]
    batch_payload = env["batch_payload"]
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

    if runtime_root_before_cmd:
        argv = [
            "--runtime-root", str(inst),
            "attribution",
            "--account", "lx", "--config-path", str(cfg_path),
            "--prepare-confirmation", "--json",
        ]
    else:
        argv = [
            "attribution",
            "--runtime-root", str(inst),
            "--account", "lx", "--config-path", str(cfg_path),
            "--prepare-confirmation", "--json",
        ]

    rc = option_positions_cli.main(argv)
    assert rc == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True
    assert envelope["tool_name"] == "option-positions.attribution"
    assert envelope["data"]["unresolved_conflicts"] == [{
        "conflict_event_id": conflict_id,
        "execution_keys": sorted(m["execution_key"] for m in batch_payload["members"]),
        "invalid_resolution_event_ids": [],
    }]

    # External agent-tool schema remains closed to runtime_root injection.
    with pytest.raises(AgentToolError) as err_info:
        TRADE_ATTRIBUTION_READ_TOOL.call({
            "account": "lx",
            "config_path": str(cfg_path),
            "runtime_root": str(inst),
        })
    assert err_info.value.code == "INPUT_ERROR"
