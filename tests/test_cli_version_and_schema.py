"""Offline contract tests for `./om --version`, `./om version`, and `./om --schema`."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from src.interfaces.cli import main as cli_main

REPO = Path(__file__).resolve().parents[1]
LOCAL_VERSION = (REPO / "VERSION").read_text(encoding="utf-8").strip()


def _isolated_env(tmp_path: Path, *, disable_git: bool = False) -> dict[str, str]:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    env = {
        key: val
        for key, val in os.environ.items()
        if key not in {"OM_RUNTIME_ROOT", "OM_OUTPUT_DIR", "OM_ENV_FILE"}
    }
    env["HOME"] = str(fake_home)
    env["OM_PYTHON"] = sys.executable
    env["OM_SECRET_BACKEND"] = "env"
    if disable_git:
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir(parents=True, exist_ok=True)
        fake_git = fake_bin / "git"
        fake_git.write_text("#!/bin/sh\necho 'git-should-not-be-called' >&2\nexit 99\n", encoding="utf-8")
        fake_git.chmod(0o755)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    return env


def _run_om(args: list[str], *, env: dict[str, str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(REPO / "om"), *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_local_version_is_strictly_offline_and_never_calls_git_or_network(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path, disable_git=True)
    # Pollute fake HOME runtime-root record and ensure --version never reads it.
    rec = tmp_path / "home" / ".config" / "options-monitor" / "runtime-root"
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text("/nonexistent/poisoned/path\n", encoding="utf-8")

    proc_text = _run_om(["--version"], env=env)
    assert proc_text.returncode == 0
    assert proc_text.stdout.strip() == f"om {LOCAL_VERSION}"
    assert "git-should-not-be-called" not in proc_text.stderr

    proc_json = _run_om(["--version", "--json"], env=env)
    assert proc_json.returncode == 0
    payload = json.loads(proc_json.stdout)
    assert payload["ok"] is True
    assert payload["tool_name"] == "om.version.local"
    assert payload["data"]["version"] == LOCAL_VERSION
    assert payload["data"]["source"] == "local_version_file"
    assert payload["data"]["network_checked"] is False
    assert "git-should-not-be-called" not in proc_json.stderr


def test_version_subcommand_preserves_remote_check_semantics(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[dict[str, Any]] = []

    def fake_check_version_update(*, remote_name: str = "origin", **kwargs: Any) -> dict[str, Any]:
        calls.append({"remote_name": remote_name, **kwargs})
        return {
            "current_version": LOCAL_VERSION,
            "latest_version": "9.9.9",
            "update_available": True,
            "remote_name": remote_name,
        }

    monkeypatch.setattr(cli_main, "check_version_update", fake_check_version_update)
    rc = cli_main.main(["version", "--remote-name", "upstream", "--json"])
    assert rc == 0
    assert calls and calls[0]["remote_name"] == "upstream"
    out = json.loads(capsys.readouterr().out)
    assert out["latest_version"] == "9.9.9"
    assert out["update_available"] is True


def test_top_level_and_resource_schemas_are_offline_and_well_typed(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path, disable_git=True)

    root_proc = _run_om(["--schema"], env=env)
    assert root_proc.returncode == 0
    root = json.loads(root_proc.stdout)
    assert root["cli"] == "om"
    assert root["version"] == LOCAL_VERSION
    assert root["approval_model"] == "external"
    assert root["legacy_compat_entries"] == []
    assert "tools" not in root["resources"]
    assert "project_context" not in root["resources"]
    assert "project_files" not in root["resources"]
    assert set(root["excluded_internal_tools"]) == {"project_context", "project_files"}

    # Non-prescriptive approval_note: must not instruct Agent to "must ask user" or "require approval".
    note_lower = str(root["approval_note"]).lower()
    assert "must ask" not in note_lower
    assert "must confirm with user" not in note_lower
    assert "outside om" in note_lower

    # Single-command resource returns direct detail without listing subactions.
    hc_proc = _run_om(["healthcheck", "--schema"], env=env)
    assert hc_proc.returncode == 0
    hc = json.loads(hc_proc.stdout)
    assert hc["kind"] == "single_command"
    assert hc["command"] == "om healthcheck"
    assert "parameters" in hc and "side_effects" in hc and "exit_codes" in hc

    # Hybrid resources list BOTH direct_invocation AND actions.
    for hybrid_name, expected_actions in (("version", {"update"}), ("scheduler", {"status", "tasks"})):
        proc = _run_om([hybrid_name, "--schema"], env=env)
        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        assert payload["kind"] == "hybrid"
        assert "direct_invocation" in payload
        assert payload["direct_invocation"]["command"] == f"om {hybrid_name}"
        assert expected_actions.issubset(set(payload["actions"].keys()))

    # Resource group + action + nested subaction schemas.
    sym_group = json.loads(_run_om(["symbols", "--schema"], env=env).stdout)
    assert sym_group["kind"] == "resource_group"
    assert {"list", "resolve", "show", "add", "edit", "rm"}.issubset(set(sym_group["actions"].keys()))

    sym_add = json.loads(_run_om(["symbols", "add", "--schema"], env=env).stdout)
    assert sym_add["command"] == "om symbols add"
    assert sym_add["side_effects"]["mutating"] is True
    assert sym_add["side_effects"]["optimistic_lock"] == "config_source_sha256"

    wheel_act_group = json.loads(_run_om(["wheel", "activation", "--schema"], env=env).stdout)
    assert wheel_act_group["action_group"] == "activation"
    assert {"enable", "disable"}.issubset(set(wheel_act_group["actions"].keys()))

    wheel_enable = json.loads(_run_om(["wheel", "activation", "enable", "--schema"], env=env).stdout)
    assert wheel_enable["command"] == "om wheel activation enable"
    assert wheel_enable["side_effects"]["optimistic_lock"] == "config_source_sha256"


def test_schema_metadata_matches_factual_side_effects_and_network_deps(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path, disable_git=True)

    # sell-put-cash must disclose read_with_local_cache.
    spc = json.loads(_run_om(["sell-put-cash", "--schema"], env=env).stdout)
    assert spc["side_effects"]["mode"] == "read_with_local_cache"
    assert spc["side_effects"]["mutating"] is False

    # config build must disclose default_write_behavior == writes_unless_dry_run.
    cfg_build = json.loads(_run_om(["config", "build", "--schema"], env=env).stdout)
    assert cfg_build["side_effects"]["default_write_behavior"] == "writes_unless_dry_run"
    assert "--dry-run" in cfg_build["side_effects"]["preview_flags"]
    assert cfg_build["side_effects"]["optimistic_lock"] == "config_source_sha256"

    # version update must disclose read-only git/remote dependency for --bump auto.
    ver_update = json.loads(_run_om(["version", "update", "--schema"], env=env).stdout)
    net_deps = " ".join(ver_update["side_effects"]["network_dependencies"]).lower()
    assert "git" in net_deps and "auto" in net_deps
    assert ver_update["side_effects"]["default_write_behavior"] == "preview_by_default"
    assert ver_update["side_effects"]["optimistic_lock"] == "recommendation_digest"

    # option-positions events must document both legacy default mode and explicit --paged mode.
    op_events = json.loads(_run_om(["option-positions", "events", "--schema"], env=env).stdout)
    modes = op_events["output_format"].get("modes") or {}
    assert "legacy_default" in modes and "paged" in modes
    assert modes["paged"]["trigger"] == "--paged"


def test_schema_unknown_resource_or_action_exits_2_with_single_error_json(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path, disable_git=True)

    for argv in (
        ["nonexistent-resource", "--schema"],
        ["symbols", "nonexistent-action", "--schema"],
        ["healthcheck", "extra-subaction", "--schema"],
        ["project-context", "--schema"],
        ["project_files", "--schema"],
    ):
        proc = _run_om(argv, env=env)
        assert proc.returncode == 2
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "UNKNOWN_COMMAND"


def test_finding12_version_failure_exit_code_legacy_vs_machine_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Legacy `om version` returns 0 on remote/version failure; `om version --json` exits 2."""
    monkeypatch.setattr(
        cli_main,
        "check_version_update",
        lambda **_kw: {
            "ok": False,
            "status": "remote_failed",
            "current_version": LOCAL_VERSION,
            "error": "simulated offline remote failure",
        },
    )

    rc_legacy = cli_main.main(["version"])
    assert rc_legacy == 0
    legacy_out = json.loads(capsys.readouterr().out)
    assert legacy_out["ok"] is False
    assert legacy_out["status"] == "remote_failed"

    rc_machine = cli_main.main(["version", "--json"])
    assert rc_machine == 2
    machine_out = json.loads(capsys.readouterr().out)
    assert machine_out["ok"] is False
    assert machine_out["status"] == "remote_failed"


def test_finding09_schema_matches_real_parsers_write_guards_and_offline_readbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Validate all 77 schema leaves against actual argparse parsers and execute key readback commands offline."""
    import argparse
    from src.application.config_yaml_init import init_yaml_config
    from src.interfaces.cli import option_positions as opt_pos_mod
    from src.interfaces.cli import schema_registry as sr
    from src.interfaces.cli import symbols as symbols_mod
    from src.interfaces.cli import trade_events as trade_events_mod
    from src.interfaces.cli import wheel as wheel_mod

    class _Capture(Exception):
        def __init__(self, parser: argparse.ArgumentParser) -> None:
            self.parser = parser

    def capture_parser(fn: Any) -> argparse.ArgumentParser:
        orig = argparse.ArgumentParser.parse_args

        def spy(self: argparse.ArgumentParser, *args: Any, **kwargs: Any) -> Any:
            raise _Capture(self)

        argparse.ArgumentParser.parse_args = spy  # type: ignore[assignment]
        try:
            fn()
        except _Capture as captured:
            return captured.parser
        finally:
            argparse.ArgumentParser.parse_args = orig  # type: ignore[assignment]
        raise AssertionError("parser was not captured")

    def build_main_parser(*, sched_sub: bool, ver_sub: bool) -> argparse.ArgumentParser:
        p = argparse.ArgumentParser(prog="om")
        sub = p.add_subparsers(dest="command", required=True)
        for fn_name in (
            "add_diagnostic_commands", "add_bot_commands", "add_inbound_commands",
            "add_runtime_observability_commands", "add_incident_commands", "add_research_commands",
            "add_operator_commands", "add_channel_commands", "add_holdings_commands",
            "add_account_commands", "add_config_commands", "add_settings_commands",
            "add_secret_commands", "add_candidate_commands", "add_receipt_commands",
            "add_withdrawal_commands", "add_service_update_commands", "add_setup_commands",
            "add_option_performance_commands", "add_portfolio_commands", "add_plugin_commands",
            "add_group_query_bot_commands", "add_daily_brief_commands", "add_report_commands",
            "add_analysis_commands", "add_decision_history_commands", "add_quality_commands",
            "add_run_commands",
        ):
            cli_main._lazy_cli_symbol(fn_name)(sub)
        cli_main._lazy_cli_symbol("add_scheduler_commands")(sub, scheduler_subcommand_mode=sched_sub)
        vp = sub.add_parser("version")
        if ver_sub:
            vs = vp.add_subparsers(dest="version_command", required=True)
            vu = vs.add_parser("update")
            for opt in (
                "--target-version", "--bump", "--remote-name", "--recommendation-digest",
                "--expected-base-version", "--expected-target-version", "--format",
            ):
                vu.add_argument(opt, default=None)
            for flag in ("--allow-downgrade", "--apply", "--confirm"):
                vu.add_argument(flag, action="store_true")
        else:
            vp.add_argument("--remote-name", default="origin")
        cli_main.attach_global_flags_to_parser(p)
        return p

    main_direct = build_main_parser(sched_sub=False, ver_sub=False)
    main_sub = build_main_parser(sched_sub=True, ver_sub=True)
    sym_parser = symbols_mod._parser()
    wheel_parser = capture_parser(lambda: wheel_mod.parse_args(["end"]))
    op_parser = capture_parser(lambda: opt_pos_mod.main(["list"]))
    te_parser = capture_parser(lambda: trade_events_mod.main(["list"]))

    def find_subparser(parser: argparse.ArgumentParser, tokens: list[str]) -> argparse.ArgumentParser | None:
        cur = parser
        for tok in tokens:
            found = None
            for act in cur._actions:
                if isinstance(act, argparse._SubParsersAction) and tok in act.choices:
                    found = act.choices[tok]
                    break
            if found is None:
                return None
            cur = found
        return cur

    def get_parser(tokens: list[str]) -> argparse.ArgumentParser | None:
        if tokens[0] == "symbols":
            return find_subparser(sym_parser, tokens[1:])
        if tokens[0] == "wheel":
            return find_subparser(wheel_parser, tokens[1:])
        if tokens[0] == "option-positions":
            return find_subparser(op_parser, tokens[1:])
        if tokens[0] == "trade-events":
            return find_subparser(te_parser, tokens[1:])
        if tokens in (["scheduler"], ["version"]):
            return find_subparser(main_direct, tokens)
        return find_subparser(main_sub, tokens)

    root = sr.resolve_schema([])
    leaves: list[tuple[list[str], dict[str, Any]]] = []

    def walk(path: list[str]) -> None:
        s = sr.resolve_schema(path)
        if "direct_invocation" in s:
            leaves.append((path, s["direct_invocation"]))
        actions = s.get("actions")
        if isinstance(actions, dict):
            for act in actions:
                walk(path + act.split())
        elif "parameters" in s:
            leaves.append((path, s))

    for res in root["resources"]:
        walk([res])

    assert len(leaves) >= 70
    for path, leaf in leaves:
        parser = get_parser(path)
        assert parser is not None, f"missing real parser for schema leaf {path}"
        opts = {f for a in parser._actions for f in a.option_strings}
        schema_flags = {f for ps in leaf.get("parameters") or [] for f in ps.get("flags") or []}
        gf = leaf.get("global_flags") or []
        if "format" in gf:
            assert "--format" in opts, f"{path} declares global_flags.format without --format in parser"
        if "config" in gf:
            assert opts & {"--config", "--config-path", "--config-yaml"}, (
                f"{path} declares global_flags.config without any config flag in parser"
            )
        for pspec in leaf.get("parameters") or []:
            for flag in pspec.get("flags") or []:
                if flag.startswith("-"):
                    assert flag in opts, f"{path} parameter {pspec.get('name')} flag {flag} missing from parser"
        # Reverse check: every required argparse option & required mutually-exclusive group must be in schema.
        for action in parser._actions:
            if action.required and action.option_strings:
                assert set(action.option_strings) & schema_flags, (
                    f"{path} missing required parser flag {action.option_strings} in schema"
                )
        for grp in getattr(parser, "_mutually_exclusive_groups", []):
            if grp.required:
                for action in grp._group_actions:
                    if action.option_strings:
                        assert set(action.option_strings) & schema_flags, (
                            f"{path} missing required mutually-exclusive flag {action.option_strings} in schema"
                        )

    # Specific Finding 09 factual assertions:
    hc = sr.resolve_schema(["healthcheck"])
    assert "format" not in (hc.get("global_flags") or [])
    db_latest = sr.resolve_schema(["daily-brief", "latest"])
    assert "config" not in (db_latest.get("global_flags") or [])

    sched = sr.resolve_schema(["scheduler"])["direct_invocation"]
    assert sched["side_effects"]["mutating"] is True
    assert sched["side_effects"]["default_write_behavior"] == "read_only_unless_mark_flags"

    for res, act, expected_guards in (
        ("bot", "configure", ["expected_env_sha256"]),
        ("channel", "configure", ["expected_env_sha256"]),
        ("holdings", "configure", ["expected_preview_sha256", "expected_env_sha256"]),
    ):
        cfg_schema = sr.resolve_schema([res, act])
        assert cfg_schema["side_effects"]["optimistic_lock"] == "config_source_sha256"
        for guard in expected_guards:
            assert guard in (cfg_schema["side_effects"].get("additional_guards") or [])

    holdings_cfg = sr.resolve_schema(["holdings", "configure"])
    assert any("portfolio_management" in dep for dep in holdings_cfg["side_effects"]["network_dependencies"])
    assert any("options-monitor.env" in target for target in holdings_cfg["side_effects"]["affects"])
    assert "expected_env_sha256" in {p["name"] for p in holdings_cfg["parameters"]}

    for w_path in (
        ["wheel", "branch", "start"],
        ["wheel", "branch", "end"],
        ["wheel", "intent", "create"],
        ["wheel", "intent", "cancel"],
        ["wheel", "linkage", "confirm"],
        ["wheel", "linkage", "reject"],
    ):
        w_schema = sr.resolve_schema(w_path)
        pnames = {p["name"] for p in w_schema["parameters"]}
        assert {"config_key", "config", "wheel_branch_id", "stock_lot_id"}.issubset(pnames)
        req_groups = w_schema.get("required_one_of") or []
        assert ["--config-key", "--config"] in req_groups
        assert ["--wheel-branch-id", "--stock-lot-id"] in req_groups

    sym_add = sr.resolve_schema(["symbols", "add"])
    sym_add_names = {p["name"] for p in sym_add["parameters"]}
    assert "upsert" not in sym_add_names
    assert "ensure_use" not in sym_add_names
    assert any("--config-yaml" in cmd for cmd in sym_add["side_effects"]["readback_commands"])

    sym_edit = sr.resolve_schema(["symbols", "edit"])
    ensure_use = next(p for p in sym_edit["parameters"] if p["name"] == "ensure_use")
    assert ensure_use["type"] == "array[string]"
    assert any("--config-yaml" in cmd for cmd in sym_edit["side_effects"]["readback_commands"])

    dh_read = sr.resolve_schema(["decision-history", "read"])
    end_date_param = next(p for p in dh_read["parameters"] if p["name"] == "end_date")
    assert end_date_param["required"] is True
    assert ["--config-key", "--config-path"] in (dh_read.get("required_one_of") or [])
    assert all("--end-date" in ex and ("--config-path" in ex or "--config-key" in ex) for ex in dh_read["examples"])
    dh_import = sr.resolve_schema(["decision-history", "import"])
    assert all("--end-date" in cmd and ("--config-path" in cmd or "--config-key" in cmd) for cmd in dh_import["side_effects"]["readback_commands"])

    op_events = sr.resolve_schema(["option-positions", "events"])
    op_ev_names = {p["name"] for p in op_events["parameters"]}
    assert "side" not in op_ev_names
    pos_eff = next(p for p in op_events["parameters"] if p["name"] == "position_effect")
    assert pos_eff["enum"] == ["close"]
    for h_act in ("history", "inspect"):
        h_names = {p["name"] for p in sr.resolve_schema(["option-positions", h_act])["parameters"]}
        assert {"config_key", "config_path"}.issubset(h_names)

    tick_cron = sr.resolve_schema(["run", "tick-cron"])
    assert tick_cron["exit_codes"].get("other_nonzero") == "child_exit_code_passthrough"

    # Directly substitute <placeholders> in schema examples & readback_commands WITHOUT manually adding any extra flags!
    import shlex

    inst = tmp_path / "readback_inst"
    inst.mkdir()
    source = inst / "config.yaml"
    init_yaml_config(
        account_label="lx",
        repo_root=REPO,
        output_config_yaml_path=source,
        runtime_output_dir=inst,
        markets=["us"],
        futu_acc_id="12345",
        futu_host="127.0.0.1",
        futu_port=11111,
        trd_env="REAL",
        us_symbols=["NVDA"],
        symbol_policies={"NVDA": {"strategy": "csp", "csp_max_strike": 100}},
    )
    cfg_us = inst / "config.us.json"
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    SQLiteOptionPositionsRepository(inst / "output_shared" / "state" / "option_positions.sqlite3")
    monkeypatch.setenv("OM_SECRET_BACKEND", "env")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(inst))

    replacements = {
        "<symbol>": "NVDA",
        "<market>": "us",
        "<config_yaml>": str(source),
        "<config_path>": str(cfg_us),
        "<account>": "lx",
        "<start_date>": "2026-07-01",
        "<end_date>": "2026-07-31",
    }

    op_batch = sr.resolve_schema(["option-positions", "attribution-batch"])
    assert op_batch["side_effects"]["mutating"] is True
    assert op_batch["side_effects"]["optimistic_lock"] == "attribution_input_hash"
    assert op_batch.get("required_one_of") == [["--config-key", "--config-path"], ["--batch-json", "--batch-file"]]
    assert root["resources"]["option-positions"]["has_mutating_actions"] is True

    schema_cmds_to_execute = [
        *dh_read["examples"],
        *dh_import["side_effects"]["readback_commands"],
        *sym_add["side_effects"]["readback_commands"],
        *sym_edit["side_effects"]["readback_commands"],
        *sr.resolve_schema(["wheel", "activation", "enable"])["side_effects"]["readback_commands"],
        *sr.resolve_schema(["wheel", "end"])["side_effects"]["readback_commands"],
        *sr.resolve_schema(["wheel", "linkage", "confirm"])["side_effects"]["readback_commands"],
        *op_batch["side_effects"]["readback_commands"],
    ]
    for template in schema_cmds_to_execute:
        cmd_text = template
        for placeholder, value in replacements.items():
            cmd_text = cmd_text.replace(placeholder, value)
        assert "<" not in cmd_text and ">" not in cmd_text, f"unresolved placeholder in {cmd_text!r}"
        tokens = shlex.split(cmd_text)
        assert tokens[0] in {"om", "./om"}
        argv = tokens[1:]
        rc = cli_main.main(argv)
        assert rc == 0, f"schema example/readback failed as written: {cmd_text!r}"
        out = json.loads(capsys.readouterr().out)
        assert isinstance(out, dict) and out.get("ok", True) is True

    # Low-risk Finding 09 disclosure: `--stock-lot-id` on Wheel intent/linkage schemas explicitly states Call-only scope.
    for path_tokens in (
        ["wheel", "intent", "create"],
        ["wheel", "intent", "cancel"],
        ["wheel", "linkage", "confirm"],
        ["wheel", "linkage", "reject"],
    ):
        leaf = sr.resolve_schema(path_tokens)
        stock_param = next(p for p in leaf["parameters"] if p["name"] == "stock_lot_id")
        desc_lower = str(stock_param.get("description") or "").lower()
        assert "call-only" in desc_lower and "--direction call" in desc_lower and "--direction put" in desc_lower


def test_all_43_public_tools_mapped_in_schema_and_internal_tools_excluded() -> None:
    """Verify traceable mapping for all 43 public Stage 1 tools and exclusion of internal tools."""
    from src.application.agent_tool_registry import tool_names
    from src.interfaces.cli import schema_registry as sr

    all_tools = set(tool_names())
    assert {"project_context", "project_files"}.issubset(all_tools)
    public_tools = all_tools - {"project_context", "project_files"}
    assert len(public_tools) == 43

    root = sr.resolve_schema([])
    assert set(root["excluded_internal_tools"]) == {"project_context", "project_files"}

    mapped: dict[str, list[str]] = {}

    def walk(path: list[str]) -> None:
        s = sr.resolve_schema(path)
        if s.get("stage1_tool"):
            mapped.setdefault(str(s["stage1_tool"]), []).append(" ".join(path))
        if "direct_invocation" in s and s["direct_invocation"].get("stage1_tool"):
            mapped.setdefault(str(s["direct_invocation"]["stage1_tool"]), []).append(" ".join(path))
        actions = s.get("actions")
        if isinstance(actions, dict):
            for act in actions:
                walk(path + act.split())

    for res in root["resources"]:
        walk([res])

    # 41 direct stage1_tool mappings + 2 legacy call aliases merged into neutral wheel intent/linkage.
    assert "project_context" not in mapped
    assert "project_files" not in mapped
    merged_aliases = {"wheel_call_intent": "wheel intent", "wheel_call_linkage": "wheel linkage"}
    unmapped = public_tools - set(mapped.keys())
    assert unmapped == set(merged_aliases.keys())
    for alias_target in ("wheel_intent", "wheel_linkage"):
        assert alias_target in mapped
