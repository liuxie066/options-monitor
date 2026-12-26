"""Offline verification of repository root SKILL.md against the real native `./om` CLI."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

from src.application.secret_store.registry import CREDENTIAL_SPECS
from src.interfaces.cli import cli_runtime
from src.interfaces.cli import main as cli_main
from src.interfaces.cli import option_positions
from src.interfaces.cli import schema_registry
from src.interfaces.cli import wheel
from src.interfaces.cli.symbols import _parser as symbols_parser

ROOT = Path(__file__).resolve().parents[1]
SKILL_MD = ROOT / "SKILL.md"


@pytest.fixture
def cli_env(tmp_path):
    for name in ("home", "runtime", "tmp", "guard"):
        (tmp_path / name).mkdir()
    empty = tmp_path / "empty.env"
    empty.write_text("")
    (tmp_path / "guard" / "sitecustomize.py").write_text(
        "import sys\n"
        "def offline(event, args):\n"
        "    if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'socket.sendto'):\n"
        "        raise RuntimeError('offline test')\n"
        "sys.addaudithook(offline)\n"
    )
    return {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "OM_RUNTIME_ROOT": str(tmp_path / "runtime"),
        "OM_ENV_FILE": str(empty),
        "OM_PYTHON": sys.executable,
        "OM_SECRET_BACKEND": "env",
        "PYTHONPATH": f"{tmp_path / 'guard'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "en_US.UTF-8",
    }


def run_om(env: dict[str, str], *args: str) -> tuple[int, dict]:
    result = subprocess.run(
        [str(ROOT / "om"), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return result.returncode, json.loads(result.stdout)


def _iter_fenced_blocks(text: str, *, languages: frozenset[str] = frozenset({"bash", "sh"})) -> list[str]:
    """Line-by-line fenced block parser so non-shell blocks (e.g. ```json) never break extraction."""
    blocks: list[str] = []
    in_fence = False
    active_lang = ""
    buf: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not in_fence:
            if stripped.startswith("```"):
                in_fence = True
                active_lang = stripped[3:].strip().lower()
                buf = []
        else:
            if stripped == "```":
                if active_lang in languages:
                    blocks.append("\n".join(buf))
                in_fence = False
                active_lang = ""
                buf = []
            else:
                buf.append(raw_line)
    return blocks


def _build_option_positions_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="om option-positions")
    parser.add_argument("--data-config", default=None)
    parser.add_argument("--runtime-root", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    option_positions._register_basic_ledger_parsers(sub)
    option_positions._register_projection_parsers(sub)
    option_positions._register_lifecycle_parsers(sub)
    option_positions._register_store_maintenance_parsers(sub)
    option_positions._register_combo_parsers(sub)
    option_positions._register_auto_close_parser(sub)
    cli_runtime.attach_global_flags_to_parser(parser)
    return parser


def _extract_skill_commands(text: str) -> tuple[list[list[str]], list[str]]:
    """Return (concrete_om_argvs, template_snippets) from ALL fenced bash blocks and inline backticks."""
    concrete: list[list[str]] = []
    templates: list[str] = []

    def _consume_command_line(line: str) -> None:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            return
        # Handle ssh remote command strings containing `./om ...`.
        if stripped.startswith("ssh "):
            tokens = shlex.split(stripped)
            for tok in tokens:
                if "./om " in tok:
                    for part in re.split(r"\s*&&\s*|\s*;\s*", tok):
                        part = part.strip()
                        if part.startswith(("./om ", "om ")):
                            _consume_command_line(part)
            return
        # Strip leading VAR=VALUE env assignments and shell redirections / trailing `|| ...`.
        stripped = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+", "", stripped)
        cleaned = re.split(r"\s+(?:\|\||&&|2>|>\s)", stripped, maxsplit=1)[0].strip()
        if not re.match(r"^(?:\./)?om(?:\s|$)", cleaned):
            return
        if any(marker in cleaned for marker in ("<resource>", "<action>", "<cmd>", "[action]", "[flags]", "...", "<trade|monitor|scheduled>")):
            templates.append(cleaned)
            return
        argv = shlex.split(cleaned)[1:]
        concrete.append(argv)

    # 1. All fenced bash blocks (joining backslash line continuations).
    for block in _iter_fenced_blocks(text, languages=frozenset({"bash", "sh"})):
        joined = re.sub(r"\\\n\s*", " ", block)
        for line in joined.splitlines():
            _consume_command_line(line)

    # 2. All inline backtick commands starting with `./om ` or `om `.
    for snippet in re.findall(r"`([^`\n]+)`", text):
        candidate = snippet.strip()
        if re.match(r"^(?:\./)?om\s+", candidate):
            _consume_command_line(candidate)

    return concrete, templates


def _substitute_placeholders(argv: list[str]) -> list[str]:
    replacements = {
        "<version>": "4.6.113",
        "<before_sha256>": "a" * 64,
        "<expected-hash>": "a" * 64,
        "<hash>": "a" * 64,
        "<operation-id>": "op-1",
        "<id>": "op-1",
        "<logical_name>": "feishu.bot.app_secret",
        "<run-id>": "synthetic",
        "<current-symlink>": "/opt/options-monitor/current",
        "<runtime-root>": "/var/lib/options-monitor",
        "<config_yaml>": "/var/lib/options-monitor/config.yaml",
        "<config.yaml>": "/var/lib/options-monitor/config.yaml",
        "<market>": "us",
        "<symbol>": "NVDA",
        "<label>": "lx",
        "<account>": "lx",
        "<stock-lot-id>": "lot-1",
        "<unix-ms>": "1787200000000",
    }
    return [replacements.get(tok, tok) for tok in argv]


def _parse_concrete_cli_argv(
    raw_argv: list[str],
    *,
    root_schema: dict,
    sym_parser: argparse.ArgumentParser,
    op_parser: argparse.ArgumentParser,
    require_schema_action: bool = True,
) -> str:
    """Validate one concrete CLI invocation against real parsers & static secret registry (zero side effects)."""
    argv = _substitute_placeholders(raw_argv)
    ctx = cli_runtime.parse_cli_invocation(argv)
    cli_runtime.validate_output_format_flags(ctx)

    # Way 1: Root offline flags (--version / --schema).
    if ctx.version_flag:
        return "version"
    if ctx.schema_mode:
        tokens = cli_runtime.extract_command_tokens(argv)
        resolved = schema_registry.resolve_schema(tokens, repo_root=ROOT)
        assert resolved["cli"] == "om"
        return "schema"

    stripped = cli_runtime.strip_leading_global_flags(argv)
    # Way 2: Special help dispatch (main.py exact branches).
    if stripped in (["help"], ["help", "all"], ["--help"], ["-h"]):
        return "help"

    assert stripped, f"unexpected empty command after stripping flags: {argv}"
    head = stripped[0]
    assert head != "tools", f"retired `./om tools` command must not appear: {argv}"

    # Way 3: Standalone sub-CLIs & schema-registered resources.
    if head == "symbols":
        sym_parser.parse_args(stripped[1:])
        assert schema_registry.resolve_schema(stripped[:2], repo_root=ROOT)["resource"] == "symbols"
        return "schema_resource"
    if head == "option-positions":
        op_parser.parse_args(stripped[1:])
        return "schema_resource"
    if head == "wheel":
        wheel.parse_args(stripped[1:])
        return "schema_resource"

    ns = cli_main.parse_args(stripped)
    assert ns.command == head

    # Static validation of secret logical names (never calls real credential backends).
    if head == "secrets" and getattr(ns, "store_action", None) in {"set", "get", "delete", "unset"}:
        logical_name = getattr(ns, "logical_name", None)
        assert logical_name in CREDENTIAL_SPECS, f"unregistered secret logical name: {logical_name!r} in {argv}"

    if head in root_schema["resources"]:
        resource_entry = root_schema["resources"][head]
        if resource_entry["kind"] == "resource_group":
            assert len(stripped) >= 2
            if require_schema_action:
                assert schema_registry.resolve_schema(stripped[:2], repo_root=ROOT)["resource"] == head
        else:
            assert schema_registry.resolve_schema([head], repo_root=ROOT)["resource"] == head
        return "schema_resource"

    # Way 4: Operational subcommands outside schema (update, service, secrets, setup, plugins, etc.).
    return "ops_subcommand"


def test_skill_md_all_fenced_and_inline_commands_follow_real_cli_dispatch() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    concrete, templates = _extract_skill_commands(text)
    assert concrete, "SKILL.md must contain concrete ./om commands"
    assert templates, "SKILL.md must document generic ./om <resource> ... discovery templates"

    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    assert root_schema["legacy_compat_entries"] == []
    assert set(root_schema["excluded_internal_tools"]) == {"project_context", "project_files"}

    # All 29 schema resources must appear in SKILL.md.
    for resource in root_schema["resources"]:
        assert f"`{resource}`" in text, f"SKILL.md missing schema resource: {resource}"

    # Way 5: Negative retirement & scope guards.
    for argv in concrete:
        stripped = cli_runtime.strip_leading_global_flags(argv)
        assert stripped[:1] != ["tools"], f"SKILL.md must not include retired `./om tools` command: {argv}"
        assert stripped[:2] != ["service", "upgrade"], f"SKILL.md must not include nonexistent `service upgrade`: {argv}"
        if "--run-selector" in argv or "--notification-date" in argv:
            assert stripped[:2] == ["candidates", "filter-explain"], (
                f"--run-selector/--notification-date only belongs to candidates filter-explain: {argv}"
            )
    for block in _iter_fenced_blocks(text, languages=frozenset({"bash", "sh"})):
        assert "om-agent" not in block, f"retired om-agent found in executable bash block:\n{block}"
        assert "om tools" not in block, f"retired om tools found in executable bash block:\n{block}"

    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    seen_ways: set[str] = set()
    for raw_argv in concrete:
        seen_ways.add(_parse_concrete_cli_argv(raw_argv, root_schema=root_schema, sym_parser=sym_p, op_parser=op_p))

    assert {"version", "schema", "schema_resource", "ops_subcommand"} <= seen_ways

    # Negative parser checks: missing required operational args and invalid subcommands must fail.
    with pytest.raises(SystemExit):
        cli_main.parse_args(["service", "status"])
    with pytest.raises(SystemExit):
        cli_main.parse_args(["service", "upgrade"])
    with pytest.raises(SystemExit):
        cli_main.parse_args(["secrets", "set"])
    with pytest.raises(SystemExit):
        cli_main.parse_args(["status", "--config-key", "us", "--account", "lx", "--view", "wheel_activation", "--json"])
    with pytest.raises(SystemExit):
        op_p.parse_args(["assigned-stock", "--config-key", "us", "--account", "lx", "--no-refresh-quotes", "--json"])
    assert "feishu_app_secret" not in CREDENTIAL_SPECS
    assert {"feishu.bot.app_secret", "feishu.holdings.app_secret"} <= set(CREDENTIAL_SPECS)


def test_migrated_docs_examples_sell_put_cash_schema_and_active_links() -> None:
    """Offline check: migrated doc examples parse cleanly, sell-put-cash matches schema, active docs have no dead links."""
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    # 1. Verify sell-put-cash schema classification matches doc side-effect wording.
    spc_schema = schema_registry.resolve_schema(["sell-put-cash"], repo_root=ROOT)
    assert spc_schema["side_effects"]["mode"] == "read_with_local_cache"
    assert "read_with_local_cache" in SKILL_MD.read_text(encoding="utf-8")
    agent_integration = (ROOT / "docs" / "AGENT_INTEGRATION.md").read_text(encoding="utf-8")
    tool_reference = (ROOT / "docs" / "TOOL_REFERENCE.md").read_text(encoding="utf-8")
    assert "read_with_local_cache" in agent_integration
    assert "不会为了查询而写本地 cache" not in agent_integration
    assert "read_with_local_cache" in tool_reference

    # 2. Validate every fenced bash example in migrated guide docs via real parsers & static secret registry.
    for rel in ("docs/AGENT_INTEGRATION.md", "docs/ASSIGNED_STOCK_RETURN_DESIGN.md"):
        doc_text = (ROOT / rel).read_text(encoding="utf-8")
        for block in _iter_fenced_blocks(doc_text, languages=frozenset({"bash", "sh"})):
            joined = re.sub(r"\\\n\s*", " ", block)
            for line in joined.splitlines():
                stripped = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+", "", line.strip())
                if not stripped or stripped.startswith("#") or not re.match(r"^(?:\./)?om\s+", stripped):
                    continue
                argv = shlex.split(stripped)[1:]
                _parse_concrete_cli_argv(
                    argv,
                    root_schema=root_schema,
                    sym_parser=sym_p,
                    op_parser=op_p,
                    require_schema_action=False,
                )

    # Also validate concrete accounts add inline example in AGENT_INTEGRATION.md.
    accounts_line = next(
        line for line in agent_integration.splitlines() if "./om accounts add " in line
    )
    accounts_cmd = re.search(r"`([^`]+)`", accounts_line)
    assert accounts_cmd is not None
    _parse_concrete_cli_argv(shlex.split(accounts_cmd.group(1))[1:], root_schema=root_schema, sym_parser=sym_p, op_parser=op_p)

    # 3. Verify withdrawals docs document real flags (not nonexistent --expected-preview-sha256).
    for rel in ("docs/TOOL_REFERENCE.md", "docs/WITHDRAWAL_RESERVES.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "--expected-preview-sha256" not in text, f"{rel} references nonexistent --expected-preview-sha256"
        assert "--expected-hash" in text and "--operation-id" in text

    # 4. Active operational/distributed docs must not point positively to retired om-agent / Tool Gateway.
    pm_readme = (ROOT / "plugins" / "portfolio-management" / "README.md").read_text(encoding="utf-8")
    assert "om-agent spec" not in pm_readme
    assert "om --schema" in pm_readme
    qm_operator = (ROOT / "docs" / "quality-monitoring" / "om-operator.md").read_text(encoding="utf-8")
    assert "Tool Gateway" not in qm_operator
    qm_readme = (ROOT / "docs" / "quality-monitoring" / "README.md").read_text(encoding="utf-8")
    assert "Tool Gateway" not in qm_readme
    assert "直接 Tool Gateway" not in tool_reference
    prod_arch = (ROOT / "docs" / "PRODUCT_ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "CLI / Tool Gateway / Inbound" not in prod_arch
    assert "\n- Tool Gateway tools\n" not in prod_arch
    bot_design_line5 = (ROOT / "docs" / "BOT_DESIGN.md").read_text(encoding="utf-8").splitlines()[4]
    from src.application.agent_tool_registry import pure_read_tool_names, tool_names

    assert "Tool Gateway 共" not in bot_design_line5
    assert "外部 CLI Tool Gateway" in bot_design_line5 and "已退役" in bot_design_line5
    assert "src/application/agent_tool_registry.py" in bot_design_line5
    assert f"共 {len(tool_names())} 个内部工具、{len(pure_read_tool_names())} 个纯读工具" in bot_design_line5


@pytest.mark.parametrize("mode", ["success", "missing_config", "transport", "pollution"])
def test_documented_ssh_executes_only_bound_cli(tmp_path, cli_env, mode):
    from test_agent_plugin_smoke import _write_manage_symbols_generation

    _, config = _write_manage_symbols_generation(tmp_path)
    text = SKILL_MD.read_text(encoding="utf-8")
    script = text.split("<!-- agent-ssh-example:start -->")[1].split("```bash\n")[1].split("```")[0]
    command = (
        "cd /opt/options-monitor && "
        "./om --no-local-env-file --runtime-root /var/lib/options-monitor "
        "config validate --config-path /var/lib/options-monitor/config.us.json --json"
    )
    target_cfg = config if mode != "missing_config" else tmp_path / "absent.json"
    mapped = (
        command.replace("/opt/options-monitor", shlex.quote(str(ROOT)))
        .replace("/var/lib/options-monitor/config.us.json", shlex.quote(str(target_cfg)))
        .replace("/var/lib/options-monitor", shlex.quote(cli_env["OM_RUNTIME_ROOT"]))
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake = fake_bin / "ssh"
    fake.write_text(
        f"#!{sys.executable}\nimport sys, subprocess\n"
        f"assert sys.argv[1:] == {['-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', 'om-authorized-target', command]!r}\n"
        "with open('calls', 'a') as f: f.write('ssh\\n')\n"
        f"mode = {mode!r}\n"
        "print('synthetic transport stderr', file=sys.stderr)\n"
        "if mode == 'transport': sys.exit(255)\n"
        f"env = {cli_env!r}\n"
        f"r = subprocess.run(['/bin/bash', '-c', {mapped!r}], env=env, capture_output=True, text=True, timeout=30)\n"
        "if mode == 'pollution': print('banner')\n"
        "sys.stdout.write(r.stdout)\nsys.stderr.write(r.stderr)\nsys.exit(r.returncode)\n"
    )
    fake.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=tmp_path,
        env={**cli_env, "PATH": str(fake_bin)},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text() == "ssh\n"
    assert "synthetic transport stderr" in (tmp_path / "response.stderr").read_text()
    rc = int((tmp_path / "response.exit").read_text())
    stdout = (tmp_path / "response.json").read_text()
    if mode in ("transport", "pollution"):
        assert rc == (255 if mode == "transport" else 0)
        with pytest.raises(json.JSONDecodeError):
            json.loads(stdout)
    else:
        envelope = json.loads(stdout)
        assert rc == (0 if mode == "success" else 2)
        assert envelope["ok"] is (mode == "success")
        if mode == "missing_config":
            assert envelope["error"]["code"] == "CONFIG_ERROR"
        else:
            assert envelope["market"] == "us"
            assert Path(envelope["config_path"]).resolve() == config.resolve()
            assert envelope["freshness"]["ok"] is True
            assert envelope["schedule_contract"]["ok"] is True


def _seal_wheel_call_explanation_fixture(base: Path, *, old: bool = False, scenario: str | None = None, coverage_shares: int = 100, settlement_pending: bool = False):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import AS_OF, _call_row, _converter, _read_model, _seal_dependencies
    from src.application.candidate_snapshot_manifest import publish_candidate_snapshot_manifest
    from src.application.strategy_scan_status import publish_strategy_scan_status, publish_strategy_scan_status_index
    from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot
    from src.application.wheel.capacity import finalize_wheel_capacity
    from src.application.wheel.scanning import run_wheel_call_scan

    model = _read_model()
    model["batches"].append({**model["batches"][0], "stock_lot_id": "skip", "wheel_branch_id": "skip", "monitoring_gate": "disabled"})
    rows = [
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.3, contract_symbol="accepted")),
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.4, contract_symbol="stage2")),
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.3, contract_symbol="stage1", bid=0.4, ask=0.5, mid=0.45)),
        phase2_opening_row(_call_row(option_type="call", contract_symbol="missing-rv", term_matched_rv_status="missing")),
    ]
    if scenario == "all_skipped":
        for branch in model["batches"]:
            branch["monitoring_gate"] = "disabled"
    elif scenario == "no_candidate":
        rows = [rows[2]]
    elif scenario == "diagnostic":
        rows = [rows[3]]
    config = {"overrides": {"NVDA": {"call": {"min_volume": 0}}}}
    fees = {"exchange_rate_converter": _converter(), "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10}}
    scan = run_wheel_call_scan(model, config, {"frames": {"NVDA": pd.DataFrame(rows)}}, {}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
    coverage_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": coverage_shares,
        "shares_locked": 0,
        "shares_reserved": 0,
        "capacity_identity_hash": "c" * 64,
    }
    if settlement_pending:
        coverage_fact.update({
            "status": "unavailable",
            "reason": "option_close_settlement_pending",
            "settlement_observation_eligible": True,
        })
    finalized = finalize_wheel_capacity(
        account="lx", wheel_read_model=model, wheel_scan=scan, opening_call_candidates=[], coverage_facts=[coverage_fact],
    )
    account_dir = base / "output_runs" / "synthetic" / "accounts" / "lx"
    scopes = finalized["scope_results"]
    for scope in scopes:
        publish_strategy_scan_status(
            report_dir=account_dir, run_id="synthetic", account="lx", market="US",
            symbol=scope["symbol"], strategy_family="wheel", direction="call",
            status=scope["status"], candidate_count=scope["candidate_count"], reason=scope.get("reason_code"),
        )
    expected = [{
        "market": "US", "symbol": "NVDA", "strategy_family": "wheel", "direction": "call",
        "strategy_mode": "wheel", "candidate_owner": "wheel", "account_config_sha256": "a" * 64,
    }]
    publish_strategy_scan_status_index(
        report_dir=account_dir, run_id="synthetic", account="lx",
        account_config_sha256="a" * 64, expected=expected, run_mode={"scan_mode": "standard", "executable": True},
    )
    if old:
        for batch in finalized["batches"]:
            batch.pop("effective_policy", None)
            batch.pop("policy_rejections", None)
    snapshot = seal_wheel_candidate_snapshot(
        base=base, run_id="synthetic", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(), scope_results=scopes,
        batches=finalized["batches"], capacity_allocations=finalized["allocations"],
        run_mode={"scan_mode": "standard", "executable": True}, sealed_at=AS_OF,
    )
    publish_candidate_snapshot_manifest(base=base, run_id="synthetic", account="lx", strategy_policy_sha256="b" * 64)
    return snapshot


@pytest.mark.parametrize(
    "scenario,old,shares,pending,rule,contracts",
    [
        (None, False, 100, False, "candidate_accepted", 1),
        ("all_skipped", False, 100, False, "wheel_disabled", 0),
        ("diagnostic", False, 100, False, "data_unavailable", 0),
        ("no_candidate", False, 100, False, "no_candidate", 0),
        ("no_candidate", True, 100, False, "no_candidate", 0),
        (None, False, 0, False, "share_capacity_insufficient", 0),
        (None, False, 100, True, "option_close_settlement_pending", 0),
    ],
)
def test_real_cli_wheel_branch_evidence(tmp_path, cli_env, scenario, old, shares, pending, rule, contracts):
    _seal_wheel_call_explanation_fixture(
        tmp_path, scenario=scenario, old=old, coverage_shares=shares, settlement_pending=pending
    )
    rc, envelope = run_om(
        cli_env,
        "--no-local-env-file",
        "--runtime-root",
        str(tmp_path),
        "candidates",
        "filter-explain",
        "--account",
        "lx",
        "--run-id",
        "synthetic",
        "--symbol",
        "NVDA",
        "--function",
        "wheel_call",
        "--limit",
        "40",
        "--json",
    )
    assert rc == 0 and envelope["ok"], envelope
    data = envelope["data"]
    assert data["account"] == data["scope"]["account"] == "lx"
    assert data["source_run_id"] == data["scope"]["run_id"] == "synthetic"
    assert data["symbol"] == data["scope"]["symbol"] == "NVDA"
    assert data["scope"]["function"] == "wheel_call"
    assert data["pagination"]["has_more"] is False
    assert len(data["functions"]) == 1
    assert data["functions"][0]["function"] == "wheel_call"
    events = data["functions"][0]["events"]
    assert {e["wheel_branch_id"] for e in events} == {"skip", "stock-1"}
    assert all((e["account"], e["run_id"]) == ("lx", "synthetic") for e in events)
    for branch, expected, grant in [("skip", "wheel_disabled", 0), ("stock-1", rule, contracts)]:
        matches = [e for e in events if e["wheel_branch_id"] == branch and e["rule"] == expected]
        assert len(matches) == 1
        assert matches[0]["reason_code"] == expected
        assert matches[0]["metric_value"]["granted_contracts"] == grant
        assert matches[0]["metric_value"]["has_final_candidate"] is (grant > 0)
    stock = [e for e in events if e["wheel_branch_id"] == "stock-1"]
    assert data["evidence_status"] == ("unavailable" if old else "available")
    assert data["conclusion_status"] == ("indeterminate" if old else "supported")
    if scenario == "no_candidate":
        rejected = [e for e in stock if e["rule"] == "return_annualized"]
        if old:
            assert not rejected and data["candidate_evidence_available"] is False
        else:
            assert len(rejected) == 1 and rejected[0]["is_rejection"] is True
            assert rejected[0]["metric_value"] < rejected[0]["threshold"]
    if scenario == "diagnostic":
        assert any(e.get("diagnostic", {}).get("reason_code") == "term_matched_rv_unavailable" for e in stock)
    if pending:
        assert next(e for e in stock if e["rule"] == rule)["metric_value"]["candidate_count"] == 1


def test_real_cli_symbols_preview_source_hash_guards_apply_and_readback(tmp_path, cli_env):
    from test_agent_plugin_smoke import _write_manage_symbols_generation

    source, config = _write_manage_symbols_generation(tmp_path)
    before_source = source.read_bytes()
    before_config = config.read_bytes()
    base_args = [
        "--no-local-env-file",
        "symbols",
        "add",
        "TSLA",
        "--config-yaml",
        str(source),
        "--strategy",
        "csp",
        "--csp-min-strike",
        "100",
        "--csp-max-strike",
        "120",
        "--sell-put-min-dte",
        "20",
        "--sell-put-max-dte",
        "45",
        "--json",
    ]
    # 1. Default preview returns native_json (top-level source_revision.before_sha256) and mutates neither file.
    rc, preview = run_om(cli_env, *base_args)
    assert rc == 0, preview
    assert "data" not in preview, "symbols add --json must return native_json, not om_envelope"
    assert preview["dry_run"] is True and preview["write_applied"] is False
    sha = preview["source_revision"]["before_sha256"]
    assert len(sha) == 64
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 2. Missing --expected-source-sha256 is rejected without mutating either file.
    rc, missing_lock = run_om(cli_env, *base_args, "--apply")
    assert rc == 2 and missing_lock["ok"] is False
    assert missing_lock["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 3. Stale --expected-source-sha256 is rejected without mutating either file.
    rc, stale_lock = run_om(cli_env, *base_args, "--apply", "--expected-source-sha256", "0" * 64)
    assert rc == 2 and stale_lock["ok"] is False
    assert stale_lock["error"]["code"] == "STALE_PREVIEW"
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 4. Exact --expected-source-sha256 applies (native_json) and updates BOTH config.yaml and config.us.json.
    rc, applied = run_om(cli_env, *base_args, "--apply", "--expected-source-sha256", sha)
    assert rc == 0, applied
    assert "data" not in applied
    assert applied["dry_run"] is False and applied["write_applied"] is True
    assert source.read_bytes() != before_source
    assert config.read_bytes() != before_config

    # 5. Readback via native `symbols list` (native_json) and `symbols show` (om_envelope) verifies exact CSP bounds.
    rc, listed = run_om(cli_env, "--no-local-env-file", "symbols", "list", "--config-yaml", str(source), "--market", "us", "--json")
    assert rc == 0, listed
    assert "data" not in listed, "symbols list --json must return native_json"
    assert sorted(r["symbol"] if isinstance(r, dict) else r for r in listed["symbols"]) == ["NVDA", "TSLA"]

    rc, shown = run_om(cli_env, "--no-local-env-file", "symbols", "show", "TSLA", "--config-yaml", str(source), "--json")
    assert rc == 0, shown
    assert shown["ok"] is True
    show_data = shown["data"]
    assert show_data["found"] is True
    assert show_data["canonical_symbol"] == "TSLA"
    sell_put = show_data["strategies"]["sell_put"]
    assert sell_put["enabled"] is True
    assert sell_put["min_strike"] == 100.0
    assert sell_put["max_strike"] == 120.0
    assert sell_put["min_dte"] == 20
    assert sell_put["max_dte"] == 45
