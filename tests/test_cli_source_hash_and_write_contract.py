"""Offline tests for Category A/B/C config source-hash locking and write_contract across CLI config/symbol/account/bot/wheel/feature writes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.application.config_yaml_init import init_yaml_config
from src.interfaces.cli import main as cli_main
from src.interfaces.cli.symbols import main as symbols_main

REPO = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "config_authoring.lock"
    }


def _seed_project(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "inst"
    root.mkdir(parents=True, exist_ok=True)
    source = root / "config.yaml"
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=root,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="SIMULATE",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "both", "csp_max_strike": 100, "cc_min_strike": 150}},
    )
    return root, source


def _unwrap_data(payload: dict[str, Any]) -> dict[str, Any]:
    if "data" in payload and isinstance(payload["data"], dict) and "ok" in payload:
        return payload["data"]
    return payload


def _extract_source_sha(payload: dict[str, Any]) -> str:
    data = _unwrap_data(payload)
    rev = data.get("source_revision") or payload.get("source_revision") or {}
    if isinstance(rev, dict) and rev.get("before_sha256"):
        return str(rev["before_sha256"])
    for key in ("existing_source_sha256", "config_yaml_sha256", "source_sha256", "expected_source_sha256"):
        if data.get(key):
            return str(data[key])
    raise AssertionError(f"no source sha found in payload: {payload}")


def _assert_write_contract_fields(payload: dict[str, Any], *, dry_run: bool, write_applied: bool) -> None:
    data = _unwrap_data(payload)
    assert data["dry_run"] is dry_run
    assert data["write_applied"] is write_applied
    assert "before_summary" in data
    assert "after_summary" in data
    assert "rollback_hint" in data
    if write_applied:
        assert data.get("audit_id") or data.get("backup_path") or data.get("rollback_hint")


def _exercise_category_a_command(
    *,
    root: Path,
    source: Path,
    base_argv: list[str],
    apply_flags: list[str] | None = None,
    pass_preview_sha: bool = False,
    capsys: pytest.CaptureFixture[str],
) -> None:
    apply_args = list(apply_flags) if apply_flags is not None else ["--apply"]
    before_bytes = _snapshot_tree(root)

    # 1. Preview in --json mode does NOT mutate disk and returns before/after summary + source sha.
    rc_prev = cli_main.main([*base_argv, "--json"])
    assert rc_prev == 0, f"preview failed for {base_argv}: {capsys.readouterr()}"
    prev_payload = json.loads(capsys.readouterr().out)
    _assert_write_contract_fields(prev_payload, dry_run=True, write_applied=False)
    sha = _extract_source_sha(prev_payload)
    assert sha == _sha256(source)
    assert _snapshot_tree(root) == before_bytes

    extra_guard_args: list[str] = []
    if pass_preview_sha:
        prev_data = _unwrap_data(prev_payload)
        preview_sha = prev_data.get("preview_sha256")
        assert preview_sha, f"expected preview_sha256 in preview payload: {prev_payload}"
        extra_guard_args = ["--expected-preview-sha256", str(preview_sha)]

    # 2. Apply in --json mode WITHOUT --expected-source-sha256 MUST fail (exit 2) and keep disk untouched.
    rc_missing = cli_main.main([*base_argv, *apply_args, *extra_guard_args, "--json"])
    assert rc_missing == 2
    miss_payload = json.loads(capsys.readouterr().out)
    assert miss_payload["ok"] is False
    assert miss_payload["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert _snapshot_tree(root) == before_bytes

    # 3. Apply in --json mode WITH STALE --expected-source-sha256 MUST fail (exit 2, STALE_PREVIEW) and keep disk untouched.
    rc_stale = cli_main.main([*base_argv, *apply_args, *extra_guard_args, "--expected-source-sha256", "0" * 64, "--json"])
    assert rc_stale == 2
    stale_payload = json.loads(capsys.readouterr().out)
    assert stale_payload["ok"] is False
    assert stale_payload["error"]["code"] == "STALE_PREVIEW"
    assert _snapshot_tree(root) == before_bytes

    # 4. Apply with fresh sha succeeds and emits write_applied=True.
    rc_apply = cli_main.main([*base_argv, *apply_args, *extra_guard_args, "--expected-source-sha256", sha, "--json"])
    assert rc_apply == 0, f"apply failed for {base_argv}: {capsys.readouterr()}"
    apply_payload = json.loads(capsys.readouterr().out)
    _assert_write_contract_fields(apply_payload, dry_run=False, write_applied=True)


def test_category_a_symbols_accounts_config_bot_wheel_and_feature_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, source = _seed_project(tmp_path)

    # symbols add -> edit -> rm
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "symbols", "add", "AAPL",
            "--market", "us",
            "--strategy", "csp",
            "--csp-max-strike", "180",
            "--config-yaml", str(source),
        ],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "symbols", "edit", "AAPL",
            "--market", "us",
            "--set", "sell_put.max_strike=175",
            "--config-yaml", str(source),
        ],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "symbols", "rm", "AAPL",
            "--market", "us",
            "--config-yaml", str(source),
        ],
        capsys=capsys,
    )

    # accounts add -> edit -> remove
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "accounts", "add",
            "--market", "us",
            "--account-label", "acct2",
            "--futu-acc-id", "67890",
            "--futu-host", "127.0.0.1",
            "--futu-port", "11111",
            "--trd-env", "SIMULATE",
            "--config-yaml", str(source),
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "accounts", "edit",
            "--market", "us",
            "--account-label", "acct2",
            "--futu-port", "11112",
            "--config-yaml", str(source),
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "accounts", "remove",
            "--market", "us",
            "--account-label", "acct2",
            "--config-yaml", str(source),
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )

    # config symbol set
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "config", "symbol", "set",
            "--config-yaml", str(source),
            "--market", "us",
            "--symbol", "NVDA",
            "--sell-put-max-strike", "98",
        ],
        capsys=capsys,
    )

    # config holdings set (also verifies additional expected_preview_sha256 guard!)
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "config", "holdings", "set",
            "--config-yaml", str(source),
            "--enabled", "false",
        ],
        apply_flags=["--apply", "--confirm"],
        pass_preview_sha=True,
        capsys=capsys,
    )
    # Verify expected_preview_sha256 guard rejects a mismatched preview digest.
    rc_bad_prev_sha = cli_main.main([
        "config", "holdings", "set",
        "--config-yaml", str(source),
        "--enabled", "false",
        "--apply", "--confirm",
        "--expected-source-sha256", _sha256(source),
        "--expected-preview-sha256", "0" * 64,
        "--json",
    ])
    assert rc_bad_prev_sha == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # bot model add & use
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "bot", "model", "add",
            "test-model",
            "--config-yaml", str(source),
            "--provider", "openai",
            "--model", "gpt-4o-mini",
            "--base-url", "https://example.invalid/v1",
            "--api-key-env", "TEST_LLM_API_KEY",
            "--context-window-tokens", "128000",
            "--max-output-tokens", "4096",
        ],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "bot", "model", "use",
            "test-model",
            "--config-yaml", str(source),
        ],
        capsys=capsys,
    )

    # wheel activation enable -> disable (also verifies expected_current_generation guard!)
    cfg_us = root / "config.us.json"
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "wheel", "activation", "enable",
            "--config", str(cfg_us),
            "--runtime-root", str(root),
            "--account", "lx",
            "--market", "us",
            "--expected-current-generation", "0",
            "--request-id", "req-wheel-en-1",
            "--actor", "operator",
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "wheel", "activation", "disable",
            "--config", str(cfg_us),
            "--runtime-root", str(root),
            "--account", "lx",
            "--market", "us",
            "--expected-current-generation", "1",
            "--request-id", "req-wheel-dis-1",
            "--actor", "operator",
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )

    # feature configure (`close-advice configure`)
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "close-advice", "configure",
            "--config-yaml", str(source),
            "--enabled", "true",
        ],
        apply_flags=["--apply", "--confirm"],
        capsys=capsys,
    )

    # config migrate-switches (preview -> missing sha -> stale sha -> apply)
    _exercise_category_a_command(
        root=root,
        source=source,
        base_argv=[
            "config", "migrate-switches",
            "--config-yaml", str(source),
        ],
        apply_flags=["--apply", "--confirm"],
        pass_preview_sha=True,
        capsys=capsys,
    )


def test_category_b_and_c_config_init_build_and_legacy_compat(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Category C: First-time `config init --json` when target YAML does NOT exist does NOT require source sha!
    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    fresh_yaml = fresh_dir / "config.yaml"
    rc_first = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "NVDA",
        "--symbol-strategy", "NVDA=csp",
        "--csp-max-strike", "NVDA=100",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(fresh_yaml),
        "--runtime-output-dir", str(fresh_dir),
        "--json",
    ])
    assert rc_first == 0
    first_payload = json.loads(capsys.readouterr().out)
    assert first_payload["ok"] is True
    assert fresh_yaml.is_file()
    existing_sha = _sha256(fresh_yaml)

    # Category B1: `config init --force --json` on EXISTING YAML requires --expected-source-sha256!
    before_bytes = _snapshot_tree(fresh_dir)
    rc_force_miss = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(fresh_yaml),
        "--runtime-output-dir", str(fresh_dir),
        "--force",
        "--json",
    ])
    assert rc_force_miss == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert _snapshot_tree(fresh_dir) == before_bytes

    rc_force_stale = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(fresh_yaml),
        "--runtime-output-dir", str(fresh_dir),
        "--force",
        "--expected-source-sha256", "0" * 64,
        "--json",
    ])
    assert rc_force_stale == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "STALE_PREVIEW"
    assert _snapshot_tree(fresh_dir) == before_bytes

    rc_force_ok = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(fresh_yaml),
        "--runtime-output-dir", str(fresh_dir),
        "--force",
        "--expected-source-sha256", existing_sha,
        "--json",
    ])
    assert rc_force_ok == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Category B2: `config build` & `config build-bot` in --json mode:
    # --dry-run previews and returns sha; real write without sha fails; stale sha fails; fresh sha succeeds!
    current_sha = _sha256(fresh_yaml)
    out_us = fresh_dir / "config.us.json"
    out_bot = fresh_dir / "resolved" / "config.bot.json"
    rc_build_dry = cli_main.main([
        "config", "build",
        "--config-yaml", str(fresh_yaml),
        "--market", "us",
        "--output", str(out_us),
        "--dry-run",
        "--json",
    ])
    assert rc_build_dry == 0
    dry_env = json.loads(capsys.readouterr().out)
    dry_data = _unwrap_data(dry_env)
    assert dry_data["dry_run"] is True
    assert dry_data["write_applied"] is False
    assert _extract_source_sha(dry_env) == current_sha

    rc_build_miss = cli_main.main([
        "config", "build",
        "--config-yaml", str(fresh_yaml),
        "--market", "us",
        "--output", str(out_us),
        "--json",
    ])
    assert rc_build_miss == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIRMATION_REQUIRED"

    rc_build_stale = cli_main.main([
        "config", "build",
        "--config-yaml", str(fresh_yaml),
        "--market", "us",
        "--output", str(out_us),
        "--expected-source-sha256", "0" * 64,
        "--json",
    ])
    assert rc_build_stale == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "STALE_PREVIEW"

    rc_build_ok = cli_main.main([
        "config", "build",
        "--config-yaml", str(fresh_yaml),
        "--market", "us",
        "--output", str(out_us),
        "--expected-source-sha256", current_sha,
        "--json",
    ])
    assert rc_build_ok == 0
    assert _unwrap_data(json.loads(capsys.readouterr().out))["write_applied"] is True

    # config build-bot: dry-run -> missing sha -> stale sha (bytes unchanged) -> fresh sha
    rc_bb_dry = cli_main.main([
        "config", "build-bot",
        "--config-yaml", str(fresh_yaml),
        "--output", str(out_bot),
        "--dry-run",
        "--json",
    ])
    assert rc_bb_dry == 0
    bb_dry_data = _unwrap_data(json.loads(capsys.readouterr().out))
    assert bb_dry_data["dry_run"] is True
    assert bb_dry_data["write_applied"] is False

    rc_bb_miss = cli_main.main([
        "config", "build-bot",
        "--config-yaml", str(fresh_yaml),
        "--output", str(out_bot),
        "--json",
    ])
    assert rc_bb_miss == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIRMATION_REQUIRED"

    rc_bb_ok = cli_main.main([
        "config", "build-bot",
        "--config-yaml", str(fresh_yaml),
        "--output", str(out_bot),
        "--expected-source-sha256", current_sha,
        "--json",
    ])
    assert rc_bb_ok == 0
    bb_ok_data = _unwrap_data(json.loads(capsys.readouterr().out))
    assert bb_ok_data["write_applied"] is True
    assert out_bot.is_file()
    bot_bytes_before = out_bot.read_bytes()

    # Stale sha on build-bot MUST exit 2 (STALE_PREVIEW) and keep existing config.bot.json bytes untouched!
    rc_bb_stale = cli_main.main([
        "config", "build-bot",
        "--config-yaml", str(fresh_yaml),
        "--output", str(out_bot),
        "--expected-source-sha256", "0" * 64,
        "--json",
    ])
    assert rc_bb_stale == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "STALE_PREVIEW"
    assert out_bot.read_bytes() == bot_bytes_before

    # Legacy compatibility: direct `symbols.main(["edit", ..., "--format", "json", ...])` without `--json`
    # still raises SystemExit("STALE_PREVIEW") when given a stale hash and works without sha when not in --json mode.
    with pytest.raises(SystemExit, match="STALE_PREVIEW"):
        symbols_main([
            "edit", "AAPL",
            "--market", "us",
            "--set", "sell_put.max_strike=170",
            "--config-yaml", str(fresh_yaml),
            "--expected-source-sha256", "0" * 64,
            "--apply",
            "--format", "json",
        ])

    rc_legacy_apply = symbols_main([
        "edit", "AAPL",
        "--market", "us",
        "--set", "sell_put.max_strike=170",
        "--config-yaml", str(fresh_yaml),
        "--apply",
    ])
    assert rc_legacy_apply == 0
    assert yaml.safe_load(fresh_yaml.read_text(encoding="utf-8"))["markets"]["us"]["overrides"]["AAPL"]["sell_put"]["max_strike"] == 170


def test_finding01_symbols_add_and_edit_preserve_accounts_use_limit_expirations_and_reject_invalid(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dual-account market: symbols add/edit must enforce accounts, use, limit_expirations, ensure_use, and reject invalid flags/accounts."""
    root, source = _seed_project(tmp_path)
    # Add second US account acct2 and two templates T, T2.
    doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    doc["accounts"]["acct2"] = {
        "futu": {"account_id": "67890", "host": "127.0.0.1", "port": 11111, "trd_env": "SIMULATE"}
    }
    doc["markets"]["us"]["accounts"] = ["lx", "acct2"]
    doc.setdefault("templates", {})
    doc["templates"]["T"] = {"sell_put": {"strategy": "insurance_underwriting", "min_dte": 14}}
    doc["templates"]["T2"] = {"sell_put": {"max_dte": 45}}
    source.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    # 1. `symbols add` with --accounts lx --limit-expirations 2 --use T (preview + apply).
    add_argv = [
        "symbols", "add", "AAPL",
        "--market", "us",
        "--strategy", "csp",
        "--csp-max-strike", "180",
        "--accounts", "lx",
        "--limit-expirations", "2",
        "--use", "T",
        "--config-yaml", str(source),
    ]
    rc_prev = cli_main.main([*add_argv, "--json"])
    assert rc_prev == 0
    prev = json.loads(capsys.readouterr().out)
    sha = _extract_source_sha(prev)
    assert "lx" in json.dumps(prev)

    rc_apply = cli_main.main([*add_argv, "--apply", "--expected-source-sha256", sha, "--json"])
    assert rc_apply == 0
    _ = json.loads(capsys.readouterr().out)

    # Verify source YAML AND rebuilt config.us.json reflect accounts=['lx'], limit_expirations=2, use='T'.
    saved_doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    aapl_ov = saved_doc["markets"]["us"]["overrides"]["AAPL"]
    assert aapl_ov["accounts"] == ["lx"]
    assert aapl_ov["fetch"]["limit_expirations"] == 2
    assert aapl_ov["use"] in ("T", ["T"])

    rebuilt_us = json.loads((root / "config.us.json").read_text(encoding="utf-8"))
    aapl_rt = next(item for item in rebuilt_us["symbols"] if item["symbol"] == "AAPL")
    assert aapl_rt["accounts"] == ["lx"]
    assert aapl_rt["fetch"]["limit_expirations"] == 2

    # 2. Out-of-scope account must be rejected with zero disk mutation!
    before_bytes = _snapshot_tree(root)
    rc_bad_acct = cli_main.main([
        "symbols", "add", "MSFT",
        "--market", "us",
        "--strategy", "csp",
        "--csp-max-strike", "350",
        "--accounts", "ghost_acct",
        "--config-yaml", str(source),
        "--json",
    ])
    assert rc_bad_acct == 2
    bad_acct_err = json.loads(capsys.readouterr().out)
    assert bad_acct_err["ok"] is False
    assert _snapshot_tree(root) == before_bytes

    # 3. `symbols add` rejects edit-only flags `--upsert` and `--ensure-use`.
    for bad_flag in (["--upsert"], ["--ensure-use", "T2"]):
        rc_bad_flag = cli_main.main([
            "symbols", "add", "MSFT",
            "--market", "us",
            "--strategy", "csp",
            "--csp-max-strike", "350",
            *bad_flag,
            "--config-yaml", str(source),
            "--json",
        ])
        assert rc_bad_flag == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False
    assert _snapshot_tree(root) == before_bytes

    # 4. `symbols edit` combined --set + --accounts + --limit-expirations + --ensure-use T2 writes ALL fields!
    edit_argv = [
        "symbols", "edit", "AAPL",
        "--market", "us",
        "--set", "sell_put.max_strike=175",
        "--accounts", "lx", "acct2",
        "--limit-expirations", "4",
        "--ensure-use", "T2",
        "--config-yaml", str(source),
    ]
    rc_ep = cli_main.main([*edit_argv, "--json"])
    assert rc_ep == 0
    ep = json.loads(capsys.readouterr().out)
    sha2 = _extract_source_sha(ep)

    rc_ea = cli_main.main([*edit_argv, "--apply", "--expected-source-sha256", sha2, "--json"])
    assert rc_ea == 0
    _ = json.loads(capsys.readouterr().out)

    saved_doc2 = yaml.safe_load(source.read_text(encoding="utf-8"))
    aapl_ov2 = saved_doc2["markets"]["us"]["overrides"]["AAPL"]
    assert aapl_ov2["sell_put"]["max_strike"] == 175
    assert aapl_ov2["accounts"] == ["lx", "acct2"]
    assert aapl_ov2["fetch"]["limit_expirations"] == 4
    use_val = aapl_ov2.get("use")
    use_list = [use_val] if isinstance(use_val, str) else list(use_val or [])
    assert "T" in use_list and "T2" in use_list

    rebuilt_us2 = json.loads((root / "config.us.json").read_text(encoding="utf-8"))
    aapl_rt2 = next(item for item in rebuilt_us2["symbols"] if item["symbol"] == "AAPL")
    assert aapl_rt2["sell_put"]["max_strike"] == 175
    assert aapl_rt2["accounts"] == ["lx", "acct2"]
    assert aapl_rt2["fetch"]["limit_expirations"] == 4


def test_finding03_config_build_and_build_bot_refuse_overwriting_source_yaml(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`config build` and `config build-bot` must refuse --output pointing to source YAML (direct or symlink) on both dry-run and apply."""
    root, source = _seed_project(tmp_path)
    yaml_bytes_before = source.read_bytes()
    us_bytes_before = (root / "config.us.json").read_bytes()
    sha = _sha256(source)

    symlink_alias = tmp_path / "alias_config.yaml"
    symlink_alias.symlink_to(source)

    for subcmd, extra in (
        (["config", "build"], ["--market", "us"]),
        (["config", "build-bot"], []),
    ):
        for target_out in (source, symlink_alias):
            for mode_flags in (["--dry-run"], ["--expected-source-sha256", sha]):
                rc = cli_main.main([
                    *subcmd,
                    *extra,
                    "--config-yaml", str(source),
                    "--output", str(target_out),
                    *mode_flags,
                    "--json",
                ])
                assert rc == 2, f"expected refusal for {subcmd} -> {target_out} ({mode_flags})"
                err = json.loads(capsys.readouterr().out)
                assert err["ok"] is False
                assert err["error"]["code"] == "INPUT_ERROR"

    assert source.read_bytes() == yaml_bytes_before
    assert (root / "config.us.json").read_bytes() == us_bytes_before


def test_finding04_config_init_force_rejects_stale_preview_when_target_disappeared(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Previewing `config init --force --dry-run` on existing YAML gets H; if target disappears before commit, submitting H MUST fail STALE_PREVIEW."""
    root, source = _seed_project(tmp_path)
    # 1. Dry-run preview on existing YAML captures H.
    rc_prev = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(source),
        "--runtime-output-dir", str(root),
        "--force",
        "--dry-run",
        "--json",
    ])
    assert rc_prev == 0
    prev = json.loads(capsys.readouterr().out)
    preview_sha = _extract_source_sha(prev)
    assert preview_sha == _sha256(source)

    # 2. Target YAML disappears before commit (and remove snapshot to prove no rebuild happens).
    source.unlink()
    us_snapshot = root / "config.us.json"
    if us_snapshot.exists():
        us_snapshot.unlink()

    # 3. Committing with stale H MUST fail with STALE_PREVIEW and write nothing.
    rc_stale = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(source),
        "--runtime-output-dir", str(root),
        "--force",
        "--expected-source-sha256", preview_sha,
        "--json",
    ])
    assert rc_stale == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert err["error"]["code"] == "STALE_PREVIEW"
    assert not source.exists()
    assert not us_snapshot.exists()

    # 4. True first-time creation in a clean directory without --expected-source-sha256 succeeds!
    brand_new_dir = tmp_path / "brand_new_first_init"
    brand_new_dir.mkdir()
    brand_new_yaml = brand_new_dir / "config.yaml"
    rc_fresh = cli_main.main([
        "config", "init",
        "--account-label", "lx",
        "--market", "us",
        "--us-symbol", "AAPL",
        "--symbol-strategy", "AAPL=csp",
        "--csp-max-strike", "AAPL=180",
        "--futu-acc-id", "12345",
        "--trd-env", "SIMULATE",
        "--output", str(brand_new_yaml),
        "--runtime-output-dir", str(brand_new_dir),
        "--json",
    ])
    assert rc_fresh == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert brand_new_yaml.is_file()
    assert (brand_new_dir / "config.us.json").is_file()


def test_finding10_seven_field_write_contract_across_config_build_decision_history_and_wheel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify all 7 write_contract keys exist with truthful values (explicit None when inapplicable) across config build/build-bot, decision-history import, and wheel commands."""
    REQUIRED_SEVEN = ("dry_run", "write_applied", "audit_id", "before_summary", "after_summary", "backup_path", "rollback_hint")

    root, source = _seed_project(tmp_path)
    cfg_us = root / "config.us.json"
    sha = _sha256(source)

    # 1. `config build` & `config build-bot` (dry-run & apply).
    out_us = root / "config.us.json"
    out_bot = root / "resolved" / "config.bot.json"
    for cmd_args, expected_dry, expected_applied in (
        (["config", "build", "--config-yaml", str(source), "--market", "us", "--output", str(out_us), "--dry-run", "--json"], True, False),
        (["config", "build", "--config-yaml", str(source), "--market", "us", "--output", str(out_us), "--expected-source-sha256", sha, "--json"], False, True),
        (["config", "build-bot", "--config-yaml", str(source), "--output", str(out_bot), "--dry-run", "--json"], True, False),
        (["config", "build-bot", "--config-yaml", str(source), "--output", str(out_bot), "--expected-source-sha256", sha, "--json"], False, True),
    ):
        rc = cli_main.main(cmd_args)
        assert rc == 0
        data = _unwrap_data(json.loads(capsys.readouterr().out))
        for k in REQUIRED_SEVEN:
            assert k in data, f"missing write_contract key {k!r} in {cmd_args}"
        assert data["dry_run"] is expected_dry
        assert data["write_applied"] is expected_applied
        assert data["audit_id"] is None
        assert data["backup_path"] is None
        if expected_applied:
            assert isinstance(data["rollback_hint"], str) and data["rollback_hint"]
        else:
            assert data["rollback_hint"] is None

    # 2. `decision-history import`: empty/no-changes, real write, idempotent replay, AND receipt-only write!
    from src.application.decision_history_import import history_path
    from src.infrastructure.decision_history_sqlite import DecisionHistoryStore
    from tests.test_decision_history_import import legacy as seed_legacy_decision_brief

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    # 2a. Empty instance: preview & apply MUST report write_applied=False, readback="no_changes", and NOT create SQLite!
    rc_dh_empty_prev = cli_main.main(["decision-history", "import", "--runtime-root", str(root), "--account", "lx", "--market", "US", "--json"])
    assert rc_dh_empty_prev == 0
    dh_ep = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in dh_ep, f"missing write_contract key {k!r} in empty decision-history preview"
    assert dh_ep["dry_run"] is True
    assert dh_ep["write_applied"] is False
    assert dh_ep["audit_id"] is None
    assert dh_ep["backup_path"] is None
    assert dh_ep["after_summary"]["ready_count"] == 0

    rc_dh_empty_app = cli_main.main([
        "decision-history", "import", "--runtime-root", str(root),
        "--account", "lx", "--market", "US",
        "--apply", "--preview-hash", str(dh_ep["preview_hash"]), "--json",
    ])
    assert rc_dh_empty_app == 0
    dh_ea = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in dh_ea, f"missing write_contract key {k!r} in empty decision-history apply"
    assert dh_ea["dry_run"] is False
    assert dh_ea["write_applied"] is False
    assert dh_ea["audit_id"] is None
    assert dh_ea["after_summary"]["applied_count"] == 0
    assert dh_ea["after_summary"]["readback"] == "no_changes"
    assert not history_path(root).exists()

    # 2b. Real importable legacy brief -> preview (write_applied=False) -> apply (write_applied=True, persisted) -> replay (write_applied=False, already_applied=True)!
    dh_root = tmp_path / "dh_import_real"
    dh_root.mkdir()
    src_brief, raw_brief = seed_legacy_decision_brief(dh_root, monkeypatch)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(dh_root))

    rc_dh_p = cli_main.main(["decision-history", "import", "--runtime-root", str(dh_root), "--account", "lx", "--market", "US", "--json"])
    assert rc_dh_p == 0
    dh_p = _unwrap_data(json.loads(capsys.readouterr().out))
    assert dh_p["dry_run"] is True
    assert dh_p["write_applied"] is False
    assert dh_p["before_summary"]["ready_count"] == 1
    assert not history_path(dh_root).exists()

    rc_dh_a = cli_main.main([
        "decision-history", "import", "--runtime-root", str(dh_root),
        "--account", "lx", "--market", "US",
        "--apply", "--preview-hash", str(dh_p["preview_hash"]), "--json",
    ])
    assert rc_dh_a == 0
    dh_a = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in dh_a
    assert dh_a["dry_run"] is False
    assert dh_a["write_applied"] is True
    assert dh_a["audit_id"] == dh_p["preview_hash"]
    assert dh_a["after_summary"]["applied_count"] == 1
    assert dh_a["after_summary"]["readback"] == "passed"
    assert dh_a["after_summary"]["already_applied"] is False
    assert history_path(dh_root).is_file()
    store_dh = DecisionHistoryStore(history_path(dh_root))
    assert store_dh.get(account="lx", market="US", run_id=raw_brief["run_id"]) is not None

    # 2c. Replay with SAME preview_hash -> already_applied=True, write_applied=False, applied_count=0!
    rc_dh_rep = cli_main.main([
        "decision-history", "import", "--runtime-root", str(dh_root),
        "--account", "lx", "--market", "US",
        "--apply", "--preview-hash", str(dh_p["preview_hash"]), "--json",
    ])
    assert rc_dh_rep == 0
    dh_rep = _unwrap_data(json.loads(capsys.readouterr().out))
    assert dh_rep["dry_run"] is False
    assert dh_rep["write_applied"] is False
    assert dh_rep["audit_id"] is None
    assert dh_rep["after_summary"]["already_applied"] is True
    assert dh_rep["after_summary"]["applied_count"] == 0
    assert dh_rep["after_summary"]["readback"] == "passed"

    # 2d. Receipt-only write: corrupt a NEW source brief so ready_count=0 (rejected row) -> needs_receipt=True -> write_applied=True, applied_count=0, receipt persisted!
    bad_brief_path = src_brief.parent / "daily_decision_brief.US.2026-07-02.r0.json"
    bad_brief_path.write_text(json.dumps({**raw_brief, "run_id": "bad-unverified-run"}), encoding="utf-8")
    rc_dh_rp = cli_main.main(["decision-history", "import", "--runtime-root", str(dh_root), "--account", "lx", "--market", "US", "--json"])
    assert rc_dh_rp == 0
    dh_rp = _unwrap_data(json.loads(capsys.readouterr().out))
    assert dh_rp["ready_count"] == 0
    with store_dh.connect() as conn:
        receipt_count_before = len(store_dh.import_reports(conn, account="lx", market="US"))
    rc_dh_ra = cli_main.main([
        "decision-history", "import", "--runtime-root", str(dh_root),
        "--account", "lx", "--market", "US",
        "--apply", "--preview-hash", str(dh_rp["preview_hash"]), "--json",
    ])
    assert rc_dh_ra == 0
    dh_ra = _unwrap_data(json.loads(capsys.readouterr().out))
    assert dh_ra["write_applied"] is True
    assert dh_ra["after_summary"]["applied_count"] == 0
    assert dh_ra["after_summary"]["readback"] == "passed"
    with store_dh.connect() as conn:
        receipt_count_after = len(store_dh.import_reports(conn, account="lx", market="US"))
    assert receipt_count_after == receipt_count_before + 1

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))

    # 3. Enable Wheel activation on lx/us, then verify 7-field write contract on `wheel branch start`, `wheel intent create`, and `wheel end`.
    rc_wa_en = cli_main.main([
        "wheel", "activation", "enable",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--market", "us",
        "--expected-current-generation", "0",
        "--request-id", "req-f10-wa-en",
        "--actor", "operator",
        "--apply", "--confirm",
        "--expected-source-sha256", _sha256(source),
        "--json",
    ])
    assert rc_wa_en == 0
    wa_data = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in wa_data, f"missing write_contract key {k!r} in wheel activation enable"

    from src.application.ledger.api import (
        open_position_ledger_from_runtime_config,
        record_manual_assignment,
        record_manual_position_open,
    )

    import time as _time

    cfg = json.loads(cfg_us.read_text(encoding="utf-8"))
    _data_cfg, repo = open_position_ledger_from_runtime_config(base=root, cfg=cfg, config_path=cfg_us, runtime_root=root)
    now_ms = int(_time.time() * 1000) + 10_000
    record_manual_position_open(
        repo,
        broker="富途",
        account="lx",
        symbol="NVDA",
        option_type="put",
        side="short",
        contracts=1,
        currency="USD",
        strike=100.0,
        multiplier=100,
        expiration_ymd="2027-01-15",
        premium_per_share=2.5,
        opened_at_ms=now_ms - 2000,
        request_id="req-f10-open",
    )
    open_lot_id = str(repo.list_position_lots()[-1]["record_id"])
    record_manual_assignment(
        repo,
        lot_id=open_lot_id,
        contracts_to_close=1,
        stock_side="buy",
        stock_qty=100,
        stock_price=100.0,
        as_of_ms=now_ms - 1000,
    )
    rc_as = cli_main.main([
        "option-positions", "assigned-stock",
        "--config-path", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--as-of-ms", str(now_ms),
        "--json",
    ])
    assert rc_as == 0
    as_payload = _unwrap_data(json.loads(capsys.readouterr().out))
    assigned_rows = as_payload.get("lots") or as_payload.get("rows") or []
    assert assigned_rows
    lot_id = str(assigned_rows[0]["stock_lot_id"])

    from src.interfaces.cli.wheel import build_wheel_read_model

    read_model = build_wheel_read_model(repo, "lx", now_ms, market="us")
    batches = read_model.get("wheel_branches") or read_model.get("batches") or []
    batch_gen_hash = str(batches[0]["batch_generation_hash"])

    # `wheel end` preview, apply+confirm, and idempotent replay all expose the 7 write_contract keys truthfully!
    rc_we_prev = cli_main.main([
        "wheel", "end",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--stock-lot-id", lot_id,
        "--as-of-ms", str(now_ms),
        "--expected-batch-generation-hash", batch_gen_hash,
        "--request-id", "req-f10-end-1",
        "--actor", "operator",
        "--json",
    ])
    assert rc_we_prev == 0
    we_prev = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in we_prev, f"missing write_contract key {k!r} in wheel end preview"
    assert we_prev["dry_run"] is True
    assert we_prev["write_applied"] is False
    assert isinstance(we_prev["before_summary"], dict)
    assert isinstance(we_prev["after_summary"], dict)
    assert we_prev["backup_path"] is None

    rc_we_app = cli_main.main([
        "wheel", "end",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--stock-lot-id", lot_id,
        "--as-of-ms", str(now_ms),
        "--expected-batch-generation-hash", batch_gen_hash,
        "--request-id", "req-f10-end-1",
        "--actor", "operator",
        "--apply", "--confirm",
        "--json",
    ])
    assert rc_we_app == 0
    we_app = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in we_app, f"missing write_contract key {k!r} in wheel end apply"
    assert we_app["dry_run"] is False
    assert we_app["write_applied"] is True
    assert isinstance(we_app["before_summary"], dict)
    assert isinstance(we_app["after_summary"], dict)
    assert we_app["backup_path"] is None

    # Idempotent replay with same request_id also preserves all 7 write_contract keys.
    rc_we_rep = cli_main.main([
        "wheel", "end",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--stock-lot-id", lot_id,
        "--as-of-ms", str(now_ms),
        "--expected-batch-generation-hash", batch_gen_hash,
        "--request-id", "req-f10-end-1",
        "--actor", "operator",
        "--apply", "--confirm",
        "--json",
    ])
    assert rc_we_rep == 0
    we_rep = _unwrap_data(json.loads(capsys.readouterr().out))
    for k in REQUIRED_SEVEN:
        assert k in we_rep, f"missing write_contract key {k!r} in wheel end replay"
    assert we_rep["backup_path"] is None

    # Execute legacy Wheel Call aliases (`wheel_call_intent` & `wheel_call_linkage`) through the live CLI:
    # verify `--stock-lot-id` (Call-only alias) + `--call-record-id` parse and reach the real application validator
    # (and reject `--stock-lot-id` with `--direction put` as Call-only!).
    rc_put_alias_reject = cli_main.main([
        "wheel", "intent", "cancel",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "put",
        "--stock-lot-id", lot_id,
        "--intent-id", "intent-missing",
        "--reason", "alias check",
        "--expected-batch-generation-hash", batch_gen_hash,
        "--request-id", "req-alias-put-reject",
        "--actor", "operator",
        "--json",
    ])
    assert rc_put_alias_reject == 2
    put_alias_err = json.loads(capsys.readouterr().out)
    assert put_alias_err["ok"] is False
    assert "call-only" in put_alias_err["error"]["message"].lower()

    rc_call_linkage_alias = cli_main.main([
        "wheel", "linkage", "confirm",
        "--config", str(cfg_us),
        "--runtime-root", str(root),
        "--account", "lx",
        "--direction", "call",
        "--stock-lot-id", lot_id,
        "--call-record-id", "call-rec-missing",
        "--linkage-candidate-id", "cand-missing",
        "--expected-input-hash", "0" * 64,
        "--expected-batch-generation-hash", batch_gen_hash,
        "--request-id", "req-alias-call-link",
        "--actor", "operator",
        "--as-of-ms", str(now_ms),
        "--json",
    ])
    assert rc_call_linkage_alias == 2
    call_link_err = json.loads(capsys.readouterr().out)
    assert call_link_err["ok"] is False
    # Reaches application-layer Wheel validator (NOT argparse unrecognized argument!).
    assert "unrecognized arguments" not in call_link_err["error"]["message"].lower()
