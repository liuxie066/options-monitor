from __future__ import annotations

import ast
import pytest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_bsm_lite_not_imported_by_pricing_or_ledger_owners() -> None:
    """bsm_lite is strictly for stress/diagnostic reference, never market pricing or ledger accounting."""
    forbidden_files = [
        ROOT / "domain/domain/engine/candidate_engine.py",
        ROOT / "domain/domain/engine/combo_yield.py",
        ROOT / "domain/domain/engine/cc_lp.py",
        ROOT / "domain/domain/fee_calc.py",
    ]
    forbidden_files.extend(sorted((ROOT / "domain/domain/ledger").rglob("*.py")))
    forbidden_files.extend(sorted((ROOT / "src/application/ledger").rglob("*.py")))
    offenders: list[str] = []
    for path in forbidden_files:
        if not path.is_file():
            continue
        for mod in _imported_modules_with_from_names(path):
            if "bsm_lite" in mod:
                offenders.append(f"{path.relative_to(ROOT)}:{mod}")
    assert offenders == []


def test_config_section_normalization_is_not_borrowed_from_runtime_loader() -> None:
    for path in (
        "src/application/layered_config.py",
        "src/application/agent_tool_config.py",
        "src/application/cash_headroom_query.py",
    ):
        assert "src.application.config_loader.normalize_portfolio_broker_config" not in (
            _imported_modules_with_from_names(ROOT / path)
        )
    assert "src.application.config_loader" not in _imported_modules(
        ROOT / "src/application/config_sections.py"
    )


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module:
                modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    return modules


def _imported_modules_with_from_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module:
                modules.append(module)
                modules.extend(f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    return modules


def _private_production_attribute_accesses(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    production_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            production_aliases.update(
                alias.asname or alias.name.split(".", 1)[0]
                for alias in node.names
                if alias.name.startswith(("src.", "domain."))
            )
        elif isinstance(node, ast.ImportFrom) and str(node.module or "").startswith(
            ("src.", "domain.")
        ):
            production_aliases.update(alias.asname or alias.name for alias in node.names)
    return sorted(
        f"{node.lineno}:{node.value.id}.{node.attr}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr.startswith("_")
        and isinstance(node.value, ast.Name)
        and node.value.id in production_aliases
    )


def test_service_deploy_integration_tests_use_public_production_entries() -> None:
    path = ROOT / "tests" / "integration" / "test_service_deploy_integration.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders = sorted(
        f"{node.lineno}:{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and str(node.module or "").startswith(("src.", "domain."))
        for alias in node.names
        if alias.name.startswith("_")
    )

    assert offenders == []
    assert _private_production_attribute_accesses(path) == []


def test_private_production_attribute_guard_tracks_module_aliases(tmp_path: Path) -> None:
    path = tmp_path / "test_private_entry.py"
    path.write_text(
        "from src.application import service_upgrade\n"
        "import src.application.service_cleanup as cleanup\n"
        "service_upgrade._private()\n"
        "cleanup._delete_path\n",
        encoding="utf-8",
    )

    assert _private_production_attribute_accesses(path) == [
        "3:service_upgrade._private",
        "4:cleanup._delete_path",
    ]


def test_futu_sdk_imports_stay_in_canonical_infrastructure_adapters() -> None:
    allowed = {
        Path("src/infrastructure/futu_gateway.py"),
        Path("src/infrastructure/futu_trade_push.py"),
        Path("src/infrastructure/opend_watchdog.py"),
    }
    offenders: list[str] = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports_futu = any(
            module == "futu" or module.startswith("futu.")
            for module in _imported_modules(path)
        ) or any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "importlib"
            and node.func.attr == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "futu"
            for node in ast.walk(tree)
        )
        if imports_futu and path.relative_to(ROOT) not in allowed:
            offenders.append(str(path.relative_to(ROOT)))

    assert offenders == []


def test_infrastructure_quality_does_not_import_application() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{module}"
        for path in sorted((ROOT / "src" / "infrastructure" / "quality").rglob("*.py"))
        for module in _imported_modules(path)
        if module.startswith("src.application")
    ]

    assert offenders == []


def test_position_lot_does_not_read_compatibility_fee_field() -> None:
    assert "event.fees" not in (ROOT / "domain" / "domain" / "ledger" / "lots.py").read_text(
        encoding="utf-8"
    )


def test_executed_fee_readers_do_not_import_fee_formulas() -> None:
    readers = (
        ROOT / "domain" / "domain" / "assigned_stock.py",
        ROOT / "domain" / "domain" / "ledger" / "lots.py",
        ROOT / "domain" / "domain" / "ledger" / "projection.py",
        ROOT / "domain" / "domain" / "performance" / "weighted_reducer.py",
        ROOT / "src" / "application" / "cash_conversion.py",
        *sorted(
            (ROOT / "src" / "application" / "ledger").glob(
                "current_decision*.py"
            )
        ),
    )
    offenders = [
        str(path.relative_to(ROOT))
        for path in readers
        if any(
            module == "domain.domain.fee_calc"
            for module in _imported_modules(path)
        )
    ]

    assert offenders == []


def test_runtime_config_generation_excludes_bot_control_plane() -> None:
    from src.application.config_yaml import PASSTHROUGH_KEYS, resolve_yaml_runtime_config

    assert "assistant" not in PASSTHROUGH_KEYS
    assert "inbound" not in PASSTHROUGH_KEYS
    assert "trade_intake" not in PASSTHROUGH_KEYS

    cfg, _meta = resolve_yaml_runtime_config(
        repo_root=ROOT,
        market="us",
        config_path=ROOT / "configs" / "examples" / "config.yaml.example",
    )

    assert "assistant" not in cfg
    assert "inbound" not in cfg


def test_bot_config_rejects_business_runtime_shape() -> None:
    from src.application.config_validator import validate_bot_config

    with pytest.raises(SystemExit) as exc:
        validate_bot_config(
            {
                "accounts": ["lx"],
                "portfolio": {"broker": "富途"},
                "symbols": [{"symbol": "NVDA"}],
                "bot": {'enabled': True},
            }
        )

    assert "use config.bot.json, not config.<market>.json" in str(exc.value)


def test_bot_runtime_does_not_import_old_bot_or_shell_tool_gateway() -> None:
    bot_root = ROOT / "src" / "application" / "bot"
    assert bot_root.exists()

    import_offenders: list[str] = []
    shell_offenders: list[str] = []
    for path in sorted(bot_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module.startswith("src.application.assistant") or module.startswith("scripts"):
                    import_offenders.append(f"{path.relative_to(ROOT)}:{module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("src.application.assistant") or alias.name.startswith("scripts"):
                        import_offenders.append(f"{path.relative_to(ROOT)}:{alias.name}")
        if not path.is_relative_to(bot_root / "control") and ("./om-agent" in text or "subprocess" in text or "os.system" in text):
            shell_offenders.append(str(path.relative_to(ROOT)))

    assert import_offenders == []
    assert shell_offenders == []


def test_public_tool_gateway_does_not_import_or_expose_bot_runtime() -> None:
    import json

    checked_python_files = [
        ROOT / "src" / "interfaces" / "agent" / "cli.py",
        ROOT / "src" / "application" / "agent_tool_registry.py",
        ROOT / "src" / "application" / "tool_execution.py",
    ]
    import_offenders: list[str] = []
    reference_offenders: list[str] = []

    for path in checked_python_files:
        imports = _imported_modules(path)
        for module in imports:
            if module.startswith("src.application.bot"):
                import_offenders.append(f"{path.relative_to(ROOT)}:{module}")
        text = path.read_text(encoding="utf-8")
        if "src.application.bot" in text or "BotRequest" in text or "ExecutionContract" in text:
            reference_offenders.append(str(path.relative_to(ROOT)))

    om_agent_text = (ROOT / "om-agent").read_text(encoding="utf-8")
    assert "bot" not in om_agent_text.lower()
    assert import_offenders == []
    assert reference_offenders == []

    from src.application.tool_execution import build_tool_manifest

    manifest = build_tool_manifest()
    manifest_text = json.dumps(manifest, ensure_ascii=False)
    for forbidden in (
        "BotRequest",
        "bot.run",
        "bot_run",
        "SceneManifest",
        "ExecutionContract",
        "SceneDefinition",
        "SceneCatalog",
        "scene_name",
        "answer guard",
        "answer_guard",
    ):
        assert forbidden not in manifest_text
    assert manifest["launcher"]["command"] == [
        "./om-agent",
        "run",
        "--tool",
        "<tool-name>",
        "--input-json",
        "<json>",
    ]


def test_bot_cli_entry_wires_service_to_host_without_agent_internals() -> None:
    cli_text = (ROOT / "src" / "interfaces" / "cli" / "bot_ops.py").read_text(encoding="utf-8")
    tree = ast.parse(cli_text)
    forbidden_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in {
                "src.application.bot.agent",
                "src.application.bot.engine",
                "src.application.bot.model_client",
                "src.application.bot.model_decider",
                "src.application.bot.result_projection",
                "src.application.bot.scene",
                "src.application.bot.tools",
            }:
                forbidden_modules.append(module)

    assert forbidden_modules == []
    assert "from src.application.bot.local_harness import run_local_request" in cli_text
    assert "from src.application.bot.service import prepare_contract" not in cli_text
    assert "from src.application.bot.host import run_contract" not in cli_text
    assert "BotRequest(" in cli_text
    assert "ExecutionContract" not in cli_text
    assert "return run_local_request(" in cli_text
    assert "model_turn_json=model_turn_json" in cli_text
    assert "model_config_json" not in cli_text.split("BotRequest(", 1)[1].split(")", 1)[0]
    assert "bot_config_path" not in cli_text.split("BotRequest(", 1)[1].split(")", 1)[0]
    assert "model_turn_json" not in cli_text.split("BotRequest(", 1)[1].split(")", 1)[0]
    assert "use_default_bot_config" not in cli_text
    assert "build_action_model" not in cli_text
    assert "ModelActionDecider" not in cli_text
    assert "run_engine(" not in cli_text
    assert 'run.add_argument("--scene"' not in cli_text
    assert 'run.add_argument("--model-action-json-file"' not in cli_text
    assert 'eval_cmd.add_argument("--scene", required=True)' not in cli_text
    assert '"--model-turn-json-file"' in cli_text
    assert 'default="分析 2026-06 的期权操作有没有不合理，需要优化的地方"' not in cli_text


def test_bot_local_harness_is_phase1_composition_only() -> None:
    harness_path = ROOT / "src" / "application" / "bot" / "local_harness.py"
    harness_text = harness_path.read_text(encoding="utf-8")
    imports = set(_imported_modules(harness_path))

    assert "src.application.bot.service" in imports
    assert "src.application.bot.host" in imports
    assert "src.application.bot.model_config" in imports
    assert "src.application.bot.model_client" not in imports
    assert "src.application.bot.conversation_memory" not in imports
    assert "src.application.bot.model_decider" not in imports
    assert "src.application.bot.scene" not in imports
    assert "src.application.bot.tools" not in imports
    assert "src.application.bot.engine" not in imports
    assert "src.application.agent_tool_registry" not in imports
    assert "src.application.tool_execution" not in imports
    assert "monthly_option_review" not in harness_text
    assert "operations_diagnostics" not in harness_text
    assert "candidate_filter_diagnostics" not in harness_text
    assert "analysis_query" not in harness_text
    assert "ModelSettings" in harness_text
    assert "def _resolve_model(" in harness_text


def test_bot_has_no_retired_python_agent_runtime() -> None:
    bot_root = ROOT / "src" / "application" / "bot"
    retired_modules = {
        "src.application.bot.agent",
        "src.application.bot.conversation_memory",
        "src.application.bot.engine",
        "src.application.bot.model_client",
    }
    assert not any((bot_root / f"{name.rsplit('.', 1)[-1]}.py").exists() for name in retired_modules)

    offenders: list[str] = []
    for path in sorted(bot_root.glob("*.py")):
        relative = str(path.relative_to(ROOT))
        for module in _imported_modules(path):
            if module in retired_modules:
                offenders.append(f"{relative}:import:{module}")
        for line in path.read_text(encoding="utf-8").splitlines():
            if "run_engine(" in line or "build_model_runner(" in line:
                offenders.append(f"{relative}:call:{line.strip()}")
            if "OM_" in line and ("ENGINE" in line or "LEGACY" in line):
                offenders.append(f"{relative}:runtime-selector:{line.strip()}")

    assert offenders == []


def test_bot_internal_layers_do_not_reverse_dayu_dependencies() -> None:
    bot_root = ROOT / "src" / "application" / "bot"
    forbidden_by_file = {
        "agent.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.engine",
            "src.application.bot.tools",
            "src.application.bot.scene",
            "src.application.bot.result_projection",
            "src.application.bot.result_admission",
            "src.application.bot.event_store",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
        "engine.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.model_decider",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
        "model_decider.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.engine",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
        "model_client.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.engine",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
            "src.application.bot.control",
        },
        "result_projection.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.engine",
            "src.application.bot.agent",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
        "result_admission.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.engine",
            "src.application.bot.agent",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
        "event_store.py": {
            "src.application.bot.host",
            "src.application.bot.service",
            "src.application.bot.scene",
            "src.application.bot.tools",
            "src.application.bot.engine",
            "src.application.bot.agent",
            "src.application.agent_tool_registry",
            "src.application.tool_execution",
        },
    }

    offenders: list[str] = []
    for filename, forbidden_modules in forbidden_by_file.items():
        path = bot_root / filename
        if not path.exists():
            continue
        imports = _imported_modules_with_from_names(path)
        for module in imports:
            for forbidden in forbidden_modules:
                if module == forbidden or module.startswith(f"{forbidden}."):
                    offenders.append(f"{filename}:{module}")

    assert offenders == []


def test_bot_keeps_generic_answer_quality_model_turn_fixtures() -> None:
    fixture_root = ROOT / "tests" / "fixtures" / "bot"

    for name in (
        "opening_candidate_snapshot_diagnostics_model_turns.json",
        "close_advice_notification_diagnostics_model_turns.json",
        "june_income_attribution_model_turns.json",
        "current_option_exposure_model_turns.json",
    ):
        assert (fixture_root / name).is_file(), name


def test_tool_contracts_do_not_carry_planner_routing_metadata() -> None:
    from dataclasses import fields

    from src.application.agent_tools.base import AgentTool
    from src.application.bot.control.tool_bindings import BotToolBinding

    binding_fields = {field.name for field in fields(BotToolBinding)}
    tool_fields = {field.name for field in fields(AgentTool)}
    assert "description" not in binding_fields
    assert "input_schema" not in binding_fields
    assert "output_contract" not in binding_fields
    for field_name in ("planner_notes", "planner_semantics", "planner_semantics_resolver", "bot_notes"):
        assert field_name not in binding_fields
        assert field_name not in tool_fields


def test_retired_ai_advice_handoff_fields_are_absent_from_runtime_contracts() -> None:
    from dataclasses import fields
    from inspect import signature

    from src.application.daily_decision_brief_service import (
        assemble_daily_decision_brief,
        assemble_daily_decision_briefs,
    )
    from src.application.tick_account_execution import TickAccountExecutionOutcome
    from src.application.tick_notification_flow import TickNotificationRequest

    retired_brief_parameters = {
        "prepared_portfolio_distribution",
        "portfolio_distribution_unavailable_reason",
        "prepared_option_positions_context",
        "option_positions_unavailable_reason",
    }
    retired_tick_fields = {
        "opening_candidate_snapshot_by_account",
        "opening_candidate_snapshot_unavailable_by_account",
        "prepared_portfolio_distribution_by_account",
        "prepared_portfolio_distribution_artifact_path_by_account",
        "prepared_portfolio_distribution_artifact_sha256_by_account",
        "prepared_portfolio_distribution_status_by_account",
        "prepared_option_positions_context_by_account",
        "prepared_option_positions_context_unavailable_by_account",
        "prepared_option_positions_context_manifest_by_account",
        "prepared_option_positions_context_manifest_sha256_by_account",
    }

    for assembler in (
        assemble_daily_decision_brief,
        assemble_daily_decision_briefs,
    ):
        assert retired_brief_parameters.isdisjoint(signature(assembler).parameters)
    assert retired_tick_fields.isdisjoint(
        field.name for field in fields(TickNotificationRequest)
    )
    assert retired_tick_fields.isdisjoint(
        field.name for field in fields(TickAccountExecutionOutcome)
    )


def test_bot_tool_names_are_registry_or_inbound_surfaces() -> None:
    from src.application.agent_tool_registry import tool_names
    from src.application.bot.control.capability_catalog import command_specs

    registry_names = set(tool_names())
    inbound_operation_surfaces = {
        "inbound.manual_trade",
        "inbound.model",
        "inbound.monitor_run",
        "inbound.pending",
        "inbound.attribution",
        "inbound.symbols",
        "inbound.upgrade",
    }
    unknown = sorted(
        {
            str(spec.tool_name)
            for spec in command_specs()
            if spec.tool_name is not None
            and str(spec.tool_name) not in registry_names
            and str(spec.tool_name) not in inbound_operation_surfaces
        }
    )

    assert unknown == []


def _assert_feishu_transport_policy_boundary(source: str) -> None:
    policy = "src.application.bot.control.policy"
    reply_api = {"ReplyAuthorizationError", "check_reply_authorization", "reply_authorization_predicate",
                 "require_inbound_channel"}
    forbidden = {"check_sender_allowed", "enforce_sender_allowed", "_parse_allowed_entries"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(alias.name != policy and not alias.name.startswith(policy + ".") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules = {node.module or ""}
            if node.level:
                # Resolve this transport's src.application.inbound package only.
                assert node.level <= 3
                modules.add(".".join("src.application.inbound".split(".")[:4 - node.level]
                                     + ([node.module] if node.module else [])))
            if policy in modules:
                assert node.level == 0
                assert all(alias.name in reply_api and alias.asname is None for alias in node.names)
            else:
                assert all(not module.startswith(policy + ".") for module in modules)
                assert all(f"{module}.{alias.name}" != policy for module in modules for alias in node.names)
        elif isinstance(node, ast.alias):
            assert node.name.split(".")[-1] not in forbidden and node.asname not in forbidden
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in forbidden


@pytest.mark.parametrize("source", [
    "import src.application.bot.control.policy",
    "import src.application.bot.control.policy as policy",
    "from src.application.bot.control import policy",
    "from src.application.bot.control import policy as p",
    "from src.application.bot.control.policy import check_reply_authorization as authorize",
    "from src.application.bot.control.policy import check_reply_authorization as check_reply_authorization",
    "from src.application.bot.control.policy import *",
    "from src.application.bot.control.policy import check_sender_allowed",
    "from src.application.bot.control.policy import enforce_sender_allowed",
    "from src.application.bot.control.policy import _parse_allowed_entries",
    "from .src.application.bot.control.policy import check_reply_authorization",
    "from ..bot.control import policy",
    "from ..bot.control import policy as p",
    "from ..bot.control.policy import check_reply_authorization",
    "from ..bot.control.policy import check_reply_authorization as authorize",
    "from ...application.bot.control import policy",
    "from src.application.bot.control.policy.other import check_reply_authorization",
    "from other import check_sender_allowed",
    "from other import decision as enforce_sender_allowed",
    "def check_sender_allowed(): pass",
    "async def enforce_sender_allowed(): pass",
    "def _parse_allowed_entries(): pass",
    "policy._parse_allowed_entries('sender')",
    "check_sender_allowed(sender_id='sender')",
    "enforce_sender_allowed(sender_id='sender')",
])
def test_feishu_transport_policy_guard_rejects_bypasses(source: str) -> None:
    with pytest.raises(AssertionError):
        _assert_feishu_transport_policy_boundary(source)


def test_feishu_transport_policy_guard_accepts_canonical_reply_delegation() -> None:
    _assert_feishu_transport_policy_boundary(
        "from src.application.bot.control.policy import (ReplyAuthorizationError, "
        "check_reply_authorization, reply_authorization_predicate)\n"
        "check_reply_authorization(record, channel='feishu')"
    )


def test_feishu_ws_transport_does_not_own_allowlist_policy() -> None:
    ws_path = ROOT / "src" / "application" / "inbound" / "feishu_ws.py"
    adapter_path = ROOT / "src" / "application" / "inbound" / "feishu.py"
    ws_text = ws_path.read_text(encoding="utf-8")
    adapter_text = adapter_path.read_text(encoding="utf-8")
    ws_imports = set(_imported_modules_with_from_names(ws_path))
    adapter_imports = set(_imported_modules_with_from_names(adapter_path))

    assert "_parse_allowed_entries" not in ws_text
    assert "_parse_allowed_entries" not in adapter_text
    assert "OM_FEISHU_BOT_ALLOWED_OPEN_IDS" not in adapter_text
    assert "OM_FEISHU_BOT_USER_OPEN_ID" not in adapter_text

    _assert_feishu_transport_policy_boundary(ws_text)
    assert {name.removeprefix("src.application.bot.control.policy.") for name in ws_imports
            if name.startswith("src.application.bot.control.policy.")} == {
        "ReplyAuthorizationError", "check_reply_authorization", "reply_authorization_predicate",
        "require_inbound_channel",
    }
    assert "src.application.bot.control.policy.check_sender_allowed" in adapter_imports
    assert "check_sender_allowed(" in adapter_text
