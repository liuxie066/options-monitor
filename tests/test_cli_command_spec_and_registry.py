"""Contract tests for declarative CLI specs, lazy registry loading, and shortcut parity."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.interfaces.cli import main as cli_main
from src.interfaces.cli import option_performance
from src.interfaces.cli import registry as cli_registry
from src.interfaces.cli.command_spec import compile_group_schema_entry

REPO = Path(__file__).resolve().parents[1]


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(fake_home),
        "OM_PYTHON": sys.executable,
        "OM_SECRET_BACKEND": "env",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": str(REPO),
    }


def _probe_loaded_modules(argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str, set[str]]:
    code = r"""
import io, json, os, sys
argv = json.loads(os.environ["OM_TEST_ARGV"])
out, err = io.StringIO(), io.StringIO()
old_out, old_err = sys.stdout, sys.stderr
sys.stdout, sys.stderr = out, err
try:
    from src.interfaces.cli.main import main
    rc = main(argv)
except SystemExit as exc:
    rc = exc.code if isinstance(exc.code, int) else 2
finally:
    sys.stdout, sys.stderr = old_out, old_err
sys.stdout.write(json.dumps({
    "rc": rc,
    "stdout": out.getvalue(),
    "stderr": err.getvalue(),
    "modules": sorted(sys.modules.keys()),
}))
"""
    probe_env = dict(env)
    probe_env["OM_TEST_ARGV"] = json.dumps(argv)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO),
        env=probe_env,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    return int(data["rc"]), str(data["stdout"]), str(data["stderr"]), set(data["modules"])


def test_offline_schema_and_version_respect_lazy_loading_boundaries(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)

    # Root `--schema` reads lightweight index only: no legacy table, no business executors.
    rc, stdout, _stderr, mods = _probe_loaded_modules(["--schema"], env=env)
    assert rc == 0
    root = json.loads(stdout)
    assert root["resources"]["option-performance"]["has_mutating_actions"] is False
    assert root["resources"]["option-performance"]["actions"] == ["report"]
    for forbidden in (
        "src.interfaces.cli.schema_registry",
        "src.interfaces.cli.option_performance",
        "src.interfaces.cli.symbols",
        "src.interfaces.cli.command_environment",
        "src.application.release_target",
        "src.application.ledger.api",
        "src.application.performance.service",
        "yaml",
    ):
        assert forbidden not in mods, f"unexpected eager import on `--schema`: {forbidden}"

    # Migrated leaf `option-performance report --schema` loads spec only, never executor or legacy table.
    rc, stdout, _stderr, mods = _probe_loaded_modules(["option-performance", "report", "--schema"], env=env)
    assert rc == 0
    perf_schema = json.loads(stdout)
    assert perf_schema["command"] == "om option-performance report"
    for forbidden in (
        "src.interfaces.cli.schema_registry",
        "src.interfaces.cli.option_performance",
        "src.interfaces.cli.specs.symbols",
        "src.interfaces.cli.command_environment",
        "src.application.release_target",
        "src.application.ledger.api",
        "src.application.performance.service",
        "yaml",
    ):
        assert forbidden not in mods, f"unexpected eager import on `option-performance report --schema`: {forbidden}"

    # Migrated leaf `symbols add --schema` loads symbols spec only, never executor or legacy table.
    rc, stdout, _stderr, mods = _probe_loaded_modules(["symbols", "add", "--schema"], env=env)
    assert rc == 0
    sym_schema = json.loads(stdout)
    assert sym_schema["command"] == "om symbols add"
    for forbidden in (
        "src.interfaces.cli.schema_registry",
        "src.interfaces.cli.symbols",
        "src.interfaces.cli.specs.option_performance",
        "src.interfaces.cli.command_environment",
        "src.application.release_target",
        "yaml",
    ):
        assert forbidden not in mods, f"unexpected eager import on `symbols add --schema`: {forbidden}"

    # `--version --json` stays strictly lightweight without release_target or command_environment.
    rc, stdout, _stderr, mods = _probe_loaded_modules(["--version", "--json"], env=env)
    assert rc == 0
    ver = json.loads(stdout)
    assert ver["ok"] is True and ver["data"]["network_checked"] is False
    for forbidden in (
        "src.application.release_target",
        "src.interfaces.cli.command_environment",
        "src.interfaces.cli.schema_registry",
        "src.interfaces.cli.registry",
    ):
        assert forbidden not in mods, f"unexpected eager import on `--version --json`: {forbidden}"


def test_option_performance_display_default_never_leaks_into_parser() -> None:
    schema = cli_registry.resolve_schema(["option-performance", "report"])
    params = {p["name"]: p for p in schema["parameters"]}
    assert params["config_key"]["default"] == "us"
    assert params["config_path"]["flags"] == ["--config-path", "--config"]

    for flag in ("--config-path", "--config"):
        ns = cli_main.parse_args(["option-performance", "report", flag, "/tmp/config.hk.json"])
        assert ns.config_key is None
        assert ns.config_path == "/tmp/config.hk.json"
        assert option_performance._effective_config_key(ns) is None

    default_ns = cli_main.parse_args(["option-performance", "report"])
    assert default_ns.config_key is None
    assert option_performance._effective_config_key(default_ns) == "us"

    rep_ns = cli_main.parse_args(
        ["option-performance", "report", "--group-by", "symbol", "--group-by", "strategy"]
    )
    assert rep_ns.group_by == ["symbol", "strategy"]


def test_shortcut_and_positional_schema_boundaries_in_subprocess_and_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _isolated_env(tmp_path)

    # Real ./om subprocess for `scan-pipeline --schema` preserves argparse stderr missing --config (exit 2).
    proc_scan = subprocess.run(
        [str(REPO / "om"), "scan-pipeline", "--schema"],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert proc_scan.returncode == 2
    assert proc_scan.stdout == ""
    assert "--config" in proc_scan.stderr

    # Imported cli_main.main(["scan-pipeline", "--schema"]) preserves UNKNOWN_COMMAND JSON on stdout (exit 2).
    rc_scan = cli_main.main(["scan-pipeline", "--schema"])
    assert rc_scan == 2
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["ok"] is False
    assert scan_out["error"]["code"] == "UNKNOWN_COMMAND"

    # Extra positional arg and hidden shortcut `--schema` return UNKNOWN_COMMAND (exit 2).
    for argv in (
        ["symbols", "add", "TEST", "--schema"],
        ["group-query-bot", "--schema"],
        ["plugins", "--schema"],
        ["run", "trade-intake", "--schema"],
    ):
        proc = subprocess.run(
            [str(REPO / "om"), *argv],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert proc.returncode == 2
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "UNKNOWN_COMMAND"


def test_migrated_command_index_matches_compiled_public_specs() -> None:
    from src.interfaces.cli import schema_registry

    assert not hasattr(schema_registry, "_build_registry")
    assert not hasattr(schema_registry, "_LEGACY_REGISTRY")
    for name, entry in cli_registry.COMMAND_INDEX.items():
        assert entry.spec_loader, f"COMMAND_INDEX[{name!r}] must declare a declarative spec_loader"
        spec = cli_registry.load_command_spec(name)
        assert spec is not None
        compiled = compile_group_schema_entry(spec)
        assert compiled["kind"] == entry.kind
        if entry.kind == "single_command":
            assert entry.actions == ()
            assert entry.has_direct_invocation is True
            assert entry.has_mutating_actions is bool(compiled["detail"]["side_effects"]["mutating"])
        elif entry.kind == "hybrid":
            assert list(compiled["actions"].keys()) == list(entry.actions)
            assert entry.has_direct_invocation is True
            mut = bool(compiled["direct_invocation"]["side_effects"]["mutating"]) or any(
                bool(a["side_effects"]["mutating"]) for a in compiled["actions"].values()
            )
            assert entry.has_mutating_actions is mut
        else:
            assert list(compiled["actions"].keys()) == list(entry.actions)
            assert entry.has_direct_invocation is False
            mut = any(bool(a["side_effects"]["mutating"]) for a in compiled["actions"].values())
            assert entry.has_mutating_actions is mut


def test_option_positions_and_wheel_schema_stay_isolated_from_executors(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)
    for argv, expected_cmd in (
        (["option-positions", "attribution-batch", "--schema"], "om option-positions attribution-batch"),
        (["wheel", "intent", "create", "--schema"], "om wheel intent create"),
    ):
        rc, stdout, _stderr, mods = _probe_loaded_modules(argv, env=env)
        assert rc == 0
        payload = json.loads(stdout)
        assert payload["command"] == expected_cmd
        for forbidden in (
            "src.interfaces.cli.option_positions",
            "src.interfaces.cli.option_positions_query",
            "src.interfaces.cli.option_positions_write",
            "src.interfaces.cli.option_positions_lifecycle",
            "src.interfaces.cli.option_positions_maintenance",
            "src.interfaces.cli.wheel",
            "src.interfaces.cli.trade_events",
            "src.application.ledger.api",
            "domain.domain.trade_contract_identity",
            "yaml",
        ):
            assert forbidden not in mods, f"unexpected eager import on {argv}: {forbidden}"


def test_feature_and_config_boolean_parsing_preserves_baseline_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.interfaces.cli import feature_ops
    from src.interfaces.cli.specs.accounts_config import parse_cli_bool

    assert feature_ops.parse_enabled is parse_cli_bool

    # Feature configure switches preserve strict no-strip boolean parsing across all 4 commands.
    for argv in (
        ["bot", "configure", "--enabled", " false "],
        ["channel", "configure", "--notify-enabled", " true "],
        ["holdings", "configure", "--enabled", " true "],
        ["close-advice", "configure", "--enabled", " false "],
    ):
        with pytest.raises(SystemExit) as exc:
            cli_main.parse_args(argv)
        assert exc.value.code == 2
        assert "expected true/false" in capsys.readouterr().err

    # Valid case-insensitive feature booleans still parse cleanly.
    assert cli_main.parse_args(["bot", "configure", "--enabled", "True"]).enabled is True
    assert cli_main.parse_args(["channel", "configure", "--notify-enabled", "FALSE"]).notify_enabled is False

    # Config subcommands keep whitespace stripping and exact baseline error message.
    assert cli_main.parse_args(["config", "holdings", "set", "--enabled", " true "]).enabled is True
    with pytest.raises(SystemExit) as exc:
        cli_main.parse_args(["config", "holdings", "set", "--enabled", "nonsense"])
    assert exc.value.code == 2
    err_text = capsys.readouterr().err
    assert "expected boolean: true/false" in err_text
    assert "nonsense" not in err_text


def test_option_positions_facade_preserves_legacy_business_symbol_imports() -> None:
    from src.application.ledger import api as ledger_api
    from src.application.positions import workflows as pos_workflows
    from src.interfaces.cli import option_positions

    assert option_positions.list_position_rows is ledger_api.list_position_rows
    assert option_positions.inspect_ledger_stores is ledger_api.inspect_ledger_stores
    assert option_positions.execute_manual_open is pos_workflows.execute_manual_open
    assert option_positions.execute_manual_close is pos_workflows.execute_manual_close
    assert option_positions.execute_manual_adjust is pos_workflows.execute_manual_adjust


def test_option_performance_enums_share_single_contract_source() -> None:
    from domain.domain import performance_query_enums as shared_enums
    from domain.domain.performance import opening_cohort
    from src.application.performance import query_contracts
    from src.interfaces.cli.specs import option_performance as perf_spec

    assert perf_spec.PERFORMANCE_PERIODS is shared_enums.PERFORMANCE_PERIODS
    assert perf_spec.PERFORMANCE_PERIODS is query_contracts.PERFORMANCE_PERIODS
    assert perf_spec.COHORT_V5_CONTRACT_VERSIONS is shared_enums.COHORT_V5_CONTRACT_VERSIONS
    assert perf_spec.COHORT_V5_CONTRACT_VERSIONS is query_contracts.COHORT_V5_CONTRACT_VERSIONS
    assert perf_spec.COHORT_LEG_TYPES is shared_enums.COHORT_LEG_TYPES
    assert perf_spec.COHORT_LEG_TYPES is opening_cohort.COHORT_LEG_TYPES
    assert perf_spec.COHORT_STRATEGIES is shared_enums.COHORT_STRATEGIES
    assert perf_spec.COHORT_STRATEGIES is opening_cohort.COHORT_STRATEGIES
    assert perf_spec.EVALUATION_VIEWS is shared_enums.EVALUATION_VIEWS
    assert perf_spec.EVALUATION_VIEWS is query_contracts.EVALUATION_VIEWS
    assert perf_spec.EVALUATION_STRATEGIES is shared_enums.EVALUATION_STRATEGIES
    assert perf_spec.EVALUATION_STRATEGIES is query_contracts.EVALUATION_STRATEGIES


def test_leaf_schema_isolation_avoids_unrelated_spec_modules(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)

    rc, stdout, _stderr, mods = _probe_loaded_modules(["scan", "--schema"], env=env)
    assert rc == 0
    assert json.loads(stdout)["command"] == "om scan"
    assert "src.interfaces.cli.specs.operator" in mods
    assert "src.interfaces.cli.specs.accounts_config" not in mods
    assert "src.interfaces.cli.specs.ops_hidden" not in mods

    rc, stdout, _stderr, mods = _probe_loaded_modules(["bot", "--schema"], env=env)
    assert rc == 0
    assert json.loads(stdout)["resource"] == "bot"
    assert "src.interfaces.cli.specs.accounts_config" in mods
    assert "src.interfaces.cli.specs.ops_hidden" not in mods


def test_standalone_parsers_preserve_default_prog_prefix(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.interfaces.cli import option_positions, trade_events, wheel

    monkeypatch.setattr(sys, "argv", ["main.py"])
    for mod, argv, expected_prefix in (
        (option_positions, ["history", "--json"], "usage: main.py history"),
        (wheel, ["end", "--json"], "usage: main.py end"),
        (trade_events, ["show", "--json"], "usage: main.py show"),
    ):
        rc = mod.main(argv)
        assert rc == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["error"]["code"] == "INPUT_ERROR"
        assert expected_prefix in payload["error"]["message"]


@pytest.mark.parametrize(
    ("subcmd", "extra_required"),
    [
        (["branch", "start"], []),
        (["branch", "end"], []),
        (
            ["intent", "create"],
            [
                "--run-id", "run1",
                "--final-candidate-id", "cand1",
                "--expected-snapshot-hash", "snap1",
                "--expires-at-ms", "1700000000000",
            ],
        ),
        (["intent", "cancel"], ["--intent-id", "int1", "--reason", "cancel"]),
        (
            ["linkage", "confirm"],
            [
                "--option-record-id", "opt1",
                "--linkage-candidate-id", "lc1",
                "--expected-input-hash", "h1",
            ],
        ),
        (
            ["linkage", "reject"],
            [
                "--option-record-id", "opt1",
                "--linkage-candidate-id", "lc1",
                "--expected-input-hash", "h1",
                "--reason", "mismatch",
            ],
        ),
    ],
)
def test_wheel_mutex_error_priority_matches_baseline(
    subcmd: list[str],
    extra_required: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.interfaces.cli import wheel

    called = False

    def _forbid_execute(_args):
        nonlocal called
        called = True
        raise AssertionError("wheel.execute must not be called on parse error")

    monkeypatch.setattr(wheel, "execute", _forbid_execute)
    base_args = [
        *subcmd,
        "--account", "lx",
        "--expected-batch-generation-hash", "gen1",
        "--request-id", "req1",
        "--actor", "op1",
        *extra_required,
    ]

    # Missing BOTH identity and config -> identity group reported FIRST.
    rc = cli_main.main(["--no-local-env-file", "wheel", *base_args, "--json"])
    assert rc == 2
    err_both = json.loads(capsys.readouterr().out)
    assert err_both["error"]["code"] == "INPUT_ERROR"
    assert "--wheel-branch-id" in err_both["error"]["message"]
    assert "--stock-lot-id" in err_both["error"]["message"]
    assert not called

    # Missing ONLY config -> config group reported.
    rc = cli_main.main(["--no-local-env-file", "wheel", *base_args, "--wheel-branch-id", "wb1", "--json"])
    assert rc == 2
    err_cfg = json.loads(capsys.readouterr().out)
    assert err_cfg["error"]["code"] == "INPUT_ERROR"
    assert "--config-key" in err_cfg["error"]["message"]
    assert not called

    # Same-group mutex conflict -> rejected before execution.
    rc = cli_main.main(
        ["--no-local-env-file", "wheel", *base_args, "--wheel-branch-id", "wb1", "--stock-lot-id", "sl1", "--config-key", "us", "--json"]
    )
    assert rc == 2
    err_conflict = json.loads(capsys.readouterr().out)
    assert err_conflict["error"]["code"] == "INPUT_ERROR"
    assert "not allowed with" in err_conflict["error"]["message"]
    assert not called


def test_hidden_actions_are_strictly_parser_only_and_excluded_from_public_schema() -> None:
    from importlib import import_module

    from src.interfaces.cli.command_spec import (
        ActionSpec,
        OutputFormatSpec,
        SideEffectsSpec,
        compile_action_schema,
    )

    # Guard: constructing a hidden ActionSpec with public schema output_format/side_effects is rejected.
    with pytest.raises(ValueError, match="hidden parser-only action"):
        ActionSpec(name="h", command="om h", description="d", public=False, side_effects=SideEffectsSpec())
    with pytest.raises(ValueError, match="hidden parser-only action"):
        ActionSpec(name="h", command="om h", description="d", public=False, output_format=OutputFormatSpec())

    groups = [cli_registry.load_command_spec(name) for name in cli_registry.COMMAND_INDEX]
    for loader in cli_main._HIDDEN_SPEC_LOADERS.values():
        mod_name, attr_name = loader.split(":", 1)
        groups.append(getattr(import_module(mod_name), attr_name)())
    groups.append(import_module("src.interfaces.cli.specs.trade_events").get_spec())

    hidden_count = 0
    for group in groups:
        assert group is not None
        for act in group.actions:
            if act.public:
                continue
            hidden_count += 1
            assert act.output_format is None, f"hidden {group.name} {act.name} must not declare output_format"
            assert act.side_effects is None, f"hidden {group.name} {act.name} must not declare side_effects"
            with pytest.raises(ValueError, match="hidden parser-only action"):
                compile_action_schema(act)
            with pytest.raises(cli_registry.AgentToolError) as exc:
                cli_registry.resolve_schema([group.name, *act.name.split()])
            assert exc.value.code == "UNKNOWN_COMMAND"

    assert hidden_count == 133

    # Public --schema must still omit all hidden actions across option-positions, wheel, option-performance, and trade-events.
    public_op = cli_registry.resolve_schema(["option-positions"])
    assert "add" not in public_op["actions"]
    assert "void-event" not in public_op["actions"]
    public_wheel = cli_registry.resolve_schema(["wheel"])
    assert "recover" not in public_wheel["actions"]
    assert "activation rebind-policy" not in public_wheel["actions"]
    public_perf = cli_registry.resolve_schema(["option-performance"])
    assert set(public_perf["actions"].keys()) == {"report"}
    with pytest.raises(cli_registry.AgentToolError) as exc:
        cli_registry.resolve_schema(["trade-events"])
    assert exc.value.code == "UNKNOWN_COMMAND"


def test_positional_requiredness_shared_account_write_params_and_undeclared_mutex_group() -> None:
    import argparse
    from importlib import import_module

    from src.interfaces.cli.command_spec import ParamSpec, _add_parameters_to_parser
    from src.interfaces.cli.specs import accounts_config as ac_spec

    # 1. Every required positional ParamSpec across all 44 command groups explicitly sets required=True.
    groups = [cli_registry.load_command_spec(name) for name in cli_registry.COMMAND_INDEX]
    for loader in cli_main._HIDDEN_SPEC_LOADERS.values():
        mod_name, attr_name = loader.split(":", 1)
        groups.append(getattr(import_module(mod_name), attr_name)())
    groups.append(import_module("src.interfaces.cli.specs.trade_events").get_spec())

    for group in groups:
        assert group is not None
        actions = list(group.actions)
        if group.direct_invocation is not None:
            actions.append(group.direct_invocation)
        for act in actions:
            for p in act.parameters:
                if p.is_positional and p.nargs not in ("?", "*"):
                    assert p.required is True, f"positional {group.name} {act.name} {p.name} missing required=True"

    # 2. accounts add/edit/remove share _account_config_path_param() and _account_common_write_params().
    expected_common = ac_spec._account_common_write_params()
    expected_cfg = ac_spec._account_config_path_param()
    acct_actions = {a.name: a for a in ac_spec.get_accounts_spec().actions}
    for name in ("add", "edit", "remove"):
        params = acct_actions[name].parameters
        assert expected_cfg in params
        for wp in expected_common:
            assert wp in params

    # 3. _add_parameters_to_parser handles an undeclared mutex_group cleanly without raising KeyError.
    parser = argparse.ArgumentParser()
    _add_parameters_to_parser(
        parser,
        (
            ParamSpec("a", ("--a",), "boolean", action="store_true", mutex_group="implicit_grp"),
            ParamSpec("b", ("--b",), "boolean", action="store_true", mutex_group="implicit_grp"),
        ),
        mutex_groups=(),
    )
    assert parser.parse_args(["--a"]).a is True
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--a", "--b"])
    assert exc.value.code == 2


def test_shared_domain_enums_and_defaults_avoid_spec_duplication(tmp_path: Path) -> None:
    from domain.domain import incidents as incidents_domain
    from domain.domain import portfolio_assignment_scenario
    from domain.domain import portfolio_query_enums
    from src.application import portfolio_greeks_stress
    from src.application.channels.wechat_clawbot import ilink_client
    from src.infrastructure.secret_store import factory as secret_factory
    from src.infrastructure.secret_store import systemd_credentials
    from src.interfaces.cli.specs import accounts_config as ac_spec
    from src.interfaces.cli.specs import incidents as inc_spec
    from src.interfaces.cli.specs import ops_hidden
    from src.interfaces.cli.specs import strategy_query as sq_spec

    assert sq_spec.ASSIGNMENT_SCENARIOS is portfolio_query_enums.ASSIGNMENT_SCENARIOS
    assert sq_spec.ASSIGNMENT_SCENARIOS is portfolio_assignment_scenario.ASSIGNMENT_SCENARIOS
    assert sq_spec.GREEKS_STRESS_SOURCE_MODES is portfolio_query_enums.PORTFOLIO_GREEKS_SOURCE_MODES
    assert sq_spec.GREEKS_STRESS_SOURCE_MODES is portfolio_greeks_stress.SOURCE_MODES
    assert inc_spec.DEFAULT_INCIDENTS_LIMIT == incidents_domain.DEFAULT_INCIDENTS_LIMIT
    assert inc_spec.MAX_INCIDENTS_LIMIT == incidents_domain.MAX_INCIDENTS_LIMIT
    channel_spec = ac_spec.get_channel_spec()
    connect_base_url = next(
        p
        for act in channel_spec.actions
        if act.name == "wechat-clawbot connect"
        for p in act.parameters
        if p.name == "base_url"
    )
    assert connect_base_url.default is ilink_client.DEFAULT_ILINK_BASE_URL

    secrets_spec = ops_hidden.get_secrets_spec()
    status_params = {p.name: p for p in next(a for a in secrets_spec.actions if a.name == "status").parameters}
    assert status_params["backend"].enum == secret_factory.SUPPORTED_SECRET_BACKENDS
    assert status_params["store_root"].default == str(systemd_credentials.DEFAULT_ENCRYPTED_STORE)

    # Offline schema queries for portfolio and incidents must still stay isolated from heavy executors.
    env = _isolated_env(tmp_path)
    for argv in (["portfolio", "--schema"], ["incidents", "list", "--schema"]):
        rc, stdout, _stderr, mods = _probe_loaded_modules(argv, env=env)
        assert rc == 0
        assert json.loads(stdout)["schema_version"] == "1.0"
        for forbidden in (
            "src.application.portfolio_greeks_stress",
            "src.application.ledger.api",
            "src.interfaces.cli.portfolio_ops",
            "src.interfaces.cli.incident_ops",
            "yaml",
        ):
            assert forbidden not in mods, f"unexpected eager import on {argv}: {forbidden}"


def test_parse_enabled_keyword_signature_preserves_legacy_value_parameter() -> None:
    import argparse

    from src.interfaces.cli import feature_ops

    assert feature_ops.parse_enabled(value="true") is True
    assert feature_ops.parse_enabled(value="FALSE") is False
    with pytest.raises(argparse.ArgumentTypeError, match="expected true/false"):
        feature_ops.parse_enabled(value=" true ")


def test_ledger_write_flags_derive_from_single_shared_factory() -> None:
    import argparse

    from src.interfaces.cli import ledger_write_safety
    from src.interfaces.cli.specs._write_flags import ledger_write_flag_params
    from src.interfaces.cli.specs.option_performance import get_spec as get_perf_spec
    from src.interfaces.cli.specs.option_positions import get_spec as get_op_spec
    from src.interfaces.cli.specs.trade_events import get_spec as get_te_spec
    from src.interfaces.cli.specs.wheel import get_spec as get_wheel_spec

    expected_high = {p.name for p in ledger_write_flag_params(high_risk=True)}
    expected_low = {p.name for p in ledger_write_flag_params(high_risk=False)}
    assert expected_high == {"apply", "confirm", "yes", "dry_run"}
    assert expected_low == {"apply", "dry_run"}

    parser = argparse.ArgumentParser()
    ledger_write_safety.add_write_flags(parser, high_risk=True)
    ns = parser.parse_args([])
    assert {k for k in vars(ns)} == expected_high

    perf_correct = next(a for a in get_perf_spec().actions if a.name == "cash-conversion correct")
    op_void = next(a for a in get_op_spec().actions if a.name == "void-event")
    te_void = next(a for a in get_te_spec().actions if a.name == "void")
    wheel_end = next(a for a in get_wheel_spec().actions if a.name == "end")
    for act in (perf_correct, op_void, te_void):
        assert expected_high.issubset({p.name for p in act.parameters})
    assert expected_low.issubset({p.name for p in wheel_end.parameters})


def test_parse_only_help_and_invalid_args_do_not_import_business_executors(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)

    # `--help` on a subcommand builds only lightweight specs without importing executor modules.
    rc, stdout, _stderr, mods = _probe_loaded_modules(
        ["--no-local-env-file", "portfolio", "context", "--help"],
        env=env,
    )
    assert rc == 0
    assert "usage: om portfolio context" in stdout
    for forbidden in (
        "src.interfaces.cli.portfolio_ops",
        "src.application.portfolio_greeks_stress",
        "src.application.portfolio_context_query",
        "src.interfaces.cli.operator_ops",
        "yaml",
    ):
        assert forbidden not in mods, f"unexpected executor import on portfolio --help: {forbidden}"

    # Invalid arguments in JSON mode fail during parse_args without loading executor modules.
    rc, stdout, _stderr, mods = _probe_loaded_modules(
        ["--no-local-env-file", "scan", "--nonexistent-flag", "--json"],
        env=env,
    )
    assert rc == 2
    payload = json.loads(stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INPUT_ERROR"
    for forbidden in (
        "src.interfaces.cli.operator_ops",
        "src.application.scan_pipeline",
        "src.application.notification_pipeline",
        "src.interfaces.cli.portfolio_ops",
        "yaml",
    ):
        assert forbidden not in mods, f"unexpected executor import on scan parse error: {forbidden}"

    # `om help all` compiles all subparsers from specs without importing business executors.
    rc, stdout, _stderr, mods = _probe_loaded_modules(["--no-local-env-file", "help", "all"], env=env)
    assert rc == 0
    assert "usage: om" in stdout
    for forbidden in (
        "src.interfaces.cli.portfolio_ops",
        "src.interfaces.cli.operator_ops",
        "src.interfaces.cli.service_ops",
        "src.interfaces.cli.report_ops",
        "src.interfaces.cli.option_positions",
        "src.interfaces.cli.wheel",
        "src.interfaces.cli.trade_events",
        "src.interfaces.cli.version_ops",
        "src.infrastructure.secret_store",
        "src.infrastructure.secret_store.factory",
        "src.infrastructure.secret_store.macos_keychain",
        "src.infrastructure.secret_store.systemd_credentials",
    ):
        assert forbidden not in mods, f"unexpected executor import on `om help all`: {forbidden}"

    # service / secrets parse errors and help also avoid loading concrete secret_store backends.
    for argv, expected_rc in (
        (["--no-local-env-file", "service", "--help"], 0),
        (["--no-local-env-file", "secrets", "--help"], 0),
        (["--no-local-env-file", "service", "backup-rotation-preview", "--json"], 2),
    ):
        rc, _stdout, _stderr, mods = _probe_loaded_modules(argv, env=env)
        assert rc == expected_rc
        for forbidden in (
            "src.infrastructure.secret_store",
            "src.infrastructure.secret_store.factory",
            "src.infrastructure.secret_store.macos_keychain",
            "src.infrastructure.secret_store.systemd_credentials",
        ):
            assert forbidden not in mods, f"unexpected secret_store backend import on {argv}: {forbidden}"


def test_direct_delegate_commands_do_not_import_business_executors_on_help_or_parse_error(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)

    cases = (
        (
            ["--no-local-env-file", "wheel", "intent", "create", "--help"],
            0,
            ("src.application.wheel.workflows", "src.application.trades.attribution", "src.application.ledger.api"),
        ),
        (
            ["--no-local-env-file", "wheel", "bogus", "--json"],
            2,
            ("src.application.wheel.workflows", "src.application.trades.attribution", "src.application.ledger.api"),
        ),
        (
            ["--no-local-env-file", "trade-events", "--help"],
            0,
            ("src.application.trades.review", "src.infrastructure.futu_history_deals", "src.application.ledger.api"),
        ),
        (
            ["--no-local-env-file", "trade-events", "bogus", "--json"],
            2,
            ("src.application.trades.review", "src.infrastructure.futu_history_deals", "src.application.ledger.api"),
        ),
        (
            ["--no-local-env-file", "option-positions", "list", "--help"],
            0,
            ("src.application.ledger.api", "src.application.positions.workflows", "src.application.trades.review"),
        ),
        (
            ["--no-local-env-file", "option-positions", "bogus", "--json"],
            2,
            ("src.application.ledger.api", "src.application.positions.workflows", "src.application.trades.review"),
        ),
    )
    for argv, expected_rc, forbidden_mods in cases:
        rc, stdout, _stderr, mods = _probe_loaded_modules(argv, env=env)
        assert rc == expected_rc, f"{argv} returned {rc} != {expected_rc}"
        if expected_rc == 2:
            assert json.loads(stdout)["error"]["code"] == "INPUT_ERROR"
        for forbidden in forbidden_mods:
            assert forbidden not in mods, f"unexpected eager import on {argv}: {forbidden}"


def test_legacy_named_exports_and_single_source_version_regex() -> None:
    from domain.domain import performance_query_enums as perf_enums
    from domain.domain import version_format
    from src.application import agent_tool_contracts, release_target, runtime_paths
    from src.interfaces.cli import cli_runtime, ledger_write_safety, option_performance, registry, schema_registry, wheel

    # Single-source VERSION_RE shared by release_target, cli_runtime, registry, and schema_registry.
    assert release_target.VERSION_RE is version_format.VERSION_RE
    assert cli_runtime.VERSION_RE is version_format.VERSION_RE
    assert registry._LOCAL_VERSION_RE is version_format.VERSION_RE
    assert schema_registry.VERSION_RE is version_format.VERSION_RE

    # Legacy named exports preserved on option_performance, wheel, and schema_registry.
    assert option_performance.PERFORMANCE_PERIODS is perf_enums.PERFORMANCE_PERIODS
    assert option_performance.COHORT_V5_CONTRACT_VERSIONS is perf_enums.COHORT_V5_CONTRACT_VERSIONS
    assert option_performance.COHORT_LEG_TYPES is perf_enums.COHORT_LEG_TYPES
    assert option_performance.COHORT_STRATEGIES is perf_enums.COHORT_STRATEGIES
    assert option_performance.EVALUATION_VIEWS is perf_enums.EVALUATION_VIEWS
    assert option_performance.EVALUATION_STRATEGIES is perf_enums.EVALUATION_STRATEGIES
    assert option_performance.add_write_flags is ledger_write_safety.add_write_flags
    assert wheel.add_write_flags is ledger_write_safety.add_write_flags
    assert schema_registry.AgentToolError is agent_tool_contracts.AgentToolError
    assert schema_registry.repo_base is runtime_paths.repo_base
    assert schema_registry.emit_error_json is cli_runtime.emit_error_json
    assert schema_registry.emit_json is cli_runtime.emit_json
    assert schema_registry.extract_command_tokens is cli_runtime.extract_command_tokens


@pytest.mark.parametrize(
    ("subcmd", "expected_required_flags"),
    [
        (["activation", "status"], {"--account", "--market"}),
        (
            ["activation", "enable"],
            {"--account", "--expected-current-generation", "--request-id", "--actor", "--market"},
        ),
        (
            ["activation", "disable"],
            {"--account", "--expected-current-generation", "--request-id", "--actor", "--market"},
        ),
        (
            ["activation", "rebind-policy"],
            {"--account", "--request-id", "--actor", "--market"},
        ),
        (["activation", "accept-policy"], {"--actor", "--market"}),
        (
            ["intent", "create"],
            {
                "--account",
                "--expected-batch-generation-hash",
                "--request-id",
                "--actor",
                "--run-id",
                "--final-candidate-id",
                "--expected-snapshot-hash",
                "--expires-at-ms",
            },
        ),
        (
            ["intent", "cancel"],
            {
                "--account",
                "--expected-batch-generation-hash",
                "--request-id",
                "--actor",
                "--intent-id",
                "--reason",
            },
        ),
        (
            ["linkage", "confirm"],
            {
                "--account",
                "--expected-batch-generation-hash",
                "--request-id",
                "--actor",
                "--option-record-id/--call-record-id",
                "--linkage-candidate-id",
                "--expected-input-hash",
            },
        ),
        (
            ["linkage", "reject"],
            {
                "--account",
                "--expected-batch-generation-hash",
                "--request-id",
                "--actor",
                "--option-record-id/--call-record-id",
                "--linkage-candidate-id",
                "--expected-input-hash",
                "--reason",
            },
        ),
    ],
)
def test_wheel_multi_missing_required_errors_semantic_and_no_duplicate_hash(
    subcmd: list[str],
    expected_required_flags: set[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from src.interfaces.cli import wheel

    called = False

    def _forbid_execute(_args):
        nonlocal called
        called = True
        raise AssertionError("wheel.execute must not be called on parse error")

    monkeypatch.setattr(wheel, "execute", _forbid_execute)
    rc = cli_main.main(["--no-local-env-file", "wheel", *subcmd, "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INPUT_ERROR"
    error_line = payload["error"]["message"].splitlines()[-1]
    marker = ": error: the following arguments are required: "
    assert marker in error_line
    reported_flags = [tok.strip() for tok in error_line.split(marker, 1)[1].split(",")]
    assert set(reported_flags) == expected_required_flags
    assert len(reported_flags) == len(expected_required_flags)
    assert "--expected-batch-generation-hash/--expected-batch-generation-hash" not in payload["error"]["message"]
    assert not called

    # Public --schema keeps its exact contract (--market before --account on activation status,
    # single --expected-batch-generation-hash flag on intent/linkage actions).
    status_schema = cli_registry.resolve_schema(["wheel", "activation", "status"])
    param_names = [p["name"] for p in status_schema["parameters"]]
    assert param_names[:2] == ["market", "account"]
    if subcmd[0] in {"intent", "linkage"}:
        act_schema = cli_registry.resolve_schema(["wheel", *subcmd])
        batch_hash = next(p for p in act_schema["parameters"] if p["name"] == "expected_batch_generation_hash")
        assert batch_hash["flags"] == ["--expected-batch-generation-hash"]


def test_parse_error_semantics_narrow_screen_and_help_reuse(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import re
    import subprocess
    import sys
    from pathlib import Path

    # 1. Invalid action reports exact choice set; public --schema action order stays intact.
    rc = cli_main.main(["--no-local-env-file", "symbols", "bad", "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INPUT_ERROR"
    m = re.search(r"choose from ([^)]+)\)", payload["error"]["message"])
    assert m is not None
    assert {item.strip().strip("'") for item in m.group(1).split(",")} == {
        "list",
        "resolve",
        "show",
        "add",
        "edit",
        "rm",
    }
    symbols_schema = cli_registry.resolve_schema(["symbols"])
    assert list(symbols_schema["actions"].keys()) == ["list", "resolve", "show", "add", "edit", "rm"]

    # 2. Invalid --format enum reports exact choice set; public --schema enum stays ["text", "json"].
    with pytest.raises(SystemExit) as exc_info:
        cli_main.main(["--no-local-env-file", "bot", "timeline", "--format", "bad"])
    assert exc_info.value.code == 2
    stderr_msg = capsys.readouterr().err
    m_fmt = re.search(r"choose from ([^)]+)\)", stderr_msg)
    assert m_fmt is not None
    assert {item.strip().strip("'") for item in m_fmt.group(1).split(",")} == {"text", "json"}
    bot_timeline_schema = cli_registry.resolve_schema(["bot", "timeline"])
    fmt_param = next(p for p in bot_timeline_schema["parameters"] if p["name"] == "format")
    assert fmt_param["enum"] == ["text", "json"]

    # 3. Missing required flag works consistently across wide and narrow terminal widths.
    for cols in ("200", "60"):
        monkeypatch.setenv("COLUMNS", cols)
        rc = cli_main.main(["--no-local-env-file", "option-positions", "history", "--json"])
        assert rc == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "INPUT_ERROR"
        assert payload["error"]["message"].splitlines()[-1].endswith(
            ": error: the following arguments are required: --record-id"
        )

    # 4. Mutex priority preserved on wheel branch start (identity group checked before config group).
    rc = cli_main.main(
        [
            "--no-local-env-file",
            "wheel",
            "branch",
            "start",
            "--account",
            "lx",
            "--expected-batch-generation-hash",
            "h",
            "--request-id",
            "r",
            "--actor",
            "a",
            "--json",
        ]
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "INPUT_ERROR"
    assert "one of the arguments --wheel-branch-id --stock-lot-id is required" in payload["error"]["message"]

    # 5. Human --help reuses accurate description while keeping argparse.SUPPRESS hidden flags hidden.
    with pytest.raises(SystemExit) as help_exc:
        cli_main.main(["--no-local-env-file", "sell-put-cash", "--help"])
    assert help_exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "--broker" in help_out and "--market" in help_out

    with pytest.raises(SystemExit) as acc_help_exc:
        cli_main.main(["--no-local-env-file", "accounts", "add", "--help"])
    assert acc_help_exc.value.code == 0
    assert "--account-type" not in capsys.readouterr().out

    # 6. Real ./om subprocess entrypoint verifies single --expected-batch-generation-hash without duplication.
    repo_root = Path(__file__).resolve().parents[1]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/var/empty",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OM_PYTHON": sys.executable,
    }
    proc = subprocess.run(
        ["./om", "--no-local-env-file", "wheel", "intent", "create", "--json"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    real_payload = json.loads(proc.stdout)
    assert real_payload["ok"] is False
    assert real_payload["error"]["code"] == "INPUT_ERROR"
    assert "--expected-batch-generation-hash/--expected-batch-generation-hash" not in real_payload["error"]["message"]
    assert "--expected-batch-generation-hash" in real_payload["error"]["message"].splitlines()[-1]


def test_config_bool_parser_single_source_semantics_and_cold_load() -> None:
    import argparse
    import inspect
    import subprocess
    import sys

    from src.interfaces.cli import config_ops
    from src.interfaces.cli.specs import accounts_config

    # Single implementation reused via legacy alias, distinct from strict parse_cli_bool.
    assert config_ops._parse_bool_value is accounts_config.parse_config_bool
    assert accounts_config.parse_config_bool is not accounts_config.parse_cli_bool
    assert list(inspect.signature(config_ops._parse_bool_value).parameters) == ["raw"]

    # Whitespace and case handling preserved for config bool parser.
    for raw, expected in [
        (" true ", True),
        ("\tTrUe\n", True),
        (" 1 ", True),
        (" YES ", True),
        (" y ", True),
        (" ON ", True),
        (" false ", False),
        (" FaLsE ", False),
        (" 0 ", False),
        (" No ", False),
        (" n ", False),
        (" OFF ", False),
    ]:
        assert config_ops._parse_bool_value(raw) is expected

    # Verbatim error text preserved; parse_cli_bool keeps strict no-whitespace semantics.
    with pytest.raises(argparse.ArgumentTypeError, match="^expected boolean: true/false$"):
        config_ops._parse_bool_value("maybe")
    with pytest.raises(argparse.ArgumentTypeError, match="^expected boolean: true/false$"):
        config_ops._parse_bool_value("   ")
    with pytest.raises(argparse.ArgumentTypeError, match="^expected true/false$"):
        accounts_config.parse_cli_bool(" true ")

    # Cold-loading specs.accounts_config must not pull in config_ops executor.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from src.interfaces.cli.specs import accounts_config; "
                "accounts_config.get_config_spec(); "
                "assert 'src.interfaces.cli.config_ops' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
