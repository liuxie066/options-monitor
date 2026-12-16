from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json

from jsonschema import Draft202012Validator
import pytest

from src.application.agent_tool_registry import AGENT_TOOL_REGISTRY, get_tool_definition
from src.application.bot import tools
from src.application.bot.contracts import ExecutionContract
from src.application.bot.scene import build_scene_manifest


def _serialized_bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _without_descriptions(value):
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: (
            {name: _without_descriptions(schema) for name, schema in child.items()}
            if key in {"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"}
            else deepcopy(child)
            if key in {"default", "enum", "const", "examples"}
            else _without_descriptions(child)
        )
        for key, child in value.items() if key != "description"
    }


def _constraint_fingerprint(descriptions) -> str:
    stable = [
        {"name": item["name"], "input_schema": _without_descriptions(item["input_schema"]),
         **({"default_input": item["default_input"]} if "default_input" in item else {})}
        for item in descriptions
    ]
    return hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_catalog_and_scene_preserve_all_baseline_input_constraints() -> None:
    # Captured from 6d2b673ce before compression, including position_advice_read.
    # Only schema description annotations are excluded; names, defaults and
    # every validation keyword remain.
    catalog = tools.tool_descriptions(list(AGENT_TOOL_REGISTRY))
    # Independent additive-change proof: removing only the four new cohort
    # selectors exactly reproduces every prior tool constraint/default.
    baseline = deepcopy(catalog)
    performance_schema = next(item["input_schema"] for item in baseline if item["name"] == "option_performance_report")
    properties = performance_schema["properties"]
    assert _without_descriptions(properties.pop("basis")) == {
        "type": "string", "enum": ["terminated", "cashflow", "opening_cohort", "evaluation"],
    }
    # Strip exactly the additive evaluation contract before checking the old
    # catalog. Include all original filters, limits, types and defaults.
    assert properties["eval_view"]["enum"].pop() == "capital"
    assert properties["eval_view"]["enum"][1:3] == ["behavior", "collateral"]
    del properties["eval_view"]["enum"][1:3]
    assert properties["eval_strategy"]["enum"][2:4] == ["long_call", "long_put"]
    del properties["eval_strategy"]["enum"][2:4]
    evaluation = {
        "eval_view": {"type": "string", "enum": ["overview", "strategy", "symbol", "cycle", "trade", "gaps", "account"]},
        "eval_strategy": {"type": "string", "enum": ["csp", "cc", "csp_lc", "cc_lp", "unattributed", "other"]},
        "eval_symbol": {"type": "string", "minLength": 1, "maxLength": 128},
        "window_kind": {"type": "string", "enum": ["statement", "observation"]},
        "start_at_ms": {"type": "integer", "minimum": 1},
        "end_at_ms": {"type": "integer", "minimum": 1},
    }
    for name, expected in evaluation.items():
        assert _without_descriptions(properties.pop(name)) == expected
    assert properties["period"]["enum"][4:] == [
        "day", "week", "quarter", "rolling30", "rolling90", "rolling1y", "inception"]
    del properties["period"]["enum"][4:]
    assert _constraint_fingerprint(baseline) == "7af33ee533c388856dd2802406732ffa8f22859dd3abaceaa01b17fcd36dad18"
    positions_schema = next(item["input_schema"] for item in baseline if item["name"] == "option_positions_read")
    additions = {
        "assignment_year": {"type": "integer", "minimum": 1, "maximum": 9999},
        "assignment_month": {"type": "string", "pattern": r"^\d{4}-(0[1-9]|1[0-2])$"},
        "assignment_start_date": {"type": "string", "format": "date"},
        "assignment_end_date": {"type": "string", "format": "date"},
    }
    for name, expected in additions.items():
        assert _without_descriptions(positions_schema["properties"].pop(name)) == expected
    assert _constraint_fingerprint(baseline) == "333bf9569474e4cc0dc722790fc14bd6be009b40d7e6bb97dd2e760ed4ae1178"
    contract = ExecutionContract("test", "test", "om_chat", "eval", {"user_message": "status"}, {}, {})
    descriptions = build_scene_manifest(contract, "test").tool_descriptions
    wire = [{key: item[key] for key in ("name", "description", "input_schema")} for item in descriptions]
    # Expanded names retain canonical schemas and the existing positions projection.
    canonical = [{key: item[key] for key in ("name", "description", "input_schema")}
                 for item in tools.tool_descriptions(build_scene_manifest(contract, "test").allowed_tools)]
    assert [item for item in wire if item["name"] != "option_positions_read"] == [
        item for item in canonical if item["name"] != "option_positions_read"]
    positions = next(item for item in wire if item["name"] == "option_positions_read")
    assert positions["input_schema"]["properties"]["action"]["enum"] == ["events", "assigned-stock"]
    assert set(additions) <= set(positions["input_schema"]["properties"])


def test_catalog_and_actual_scene_stay_within_measured_definition_budgets() -> None:
    catalog = tools.tool_descriptions(list(AGENT_TOOL_REGISTRY))
    assert len(catalog) == len(tools.available_read_tools())
    assert {item["name"] for item in catalog} == set(tools.available_read_tools())
    # Catalog compression baseline 6d2b673ce: 81,360 bytes.
    assert _serialized_bytes(catalog) < 50_000
    contract = ExecutionContract("test", "test", "om_chat", "eval", {"user_message": "status"}, {}, {})
    manifest = build_scene_manifest(contract, "test")
    wire = [{key: item[key] for key in ("name", "description", "input_schema")} for item in manifest.tool_descriptions]
    # Approved 29-tool full catalog: about 38.9 KB on the model wire.
    assert len(wire) == 29
    assert _serialized_bytes(wire) < 40_000


@pytest.mark.parametrize("name", tools.available_read_tools())
def test_compact_catalog_keeps_purpose_constraints_and_valid_visible_example(name: str) -> None:
    definition = get_tool_definition(name)
    original_manifest = definition.to_manifest()
    description = tools.tool_descriptions((name,))[0]
    schema = description["input_schema"]

    assert definition.description in description["description"]
    assert schema == tools._bot_input_schema(definition)
    Draft202012Validator.check_schema(schema)
    assert "read_only" not in description["capabilities"]
    assert description["capabilities"] == [item for item in definition.capabilities if item != "read_only"]
    assert len(description["examples"]) <= 1
    for example in description["examples"]:
        assert set(example) == {"input"}
        assert set(example["input"]) <= set(schema["properties"])
        assert set(example["input"]) != {"config_key"}
        Draft202012Validator(schema).validate({**description["default_input"], **example["input"]})
    # The operator/execution owner must retain its complete metadata.
    assert definition.to_manifest() == original_manifest


def test_catalog_drops_duplicate_result_paths_but_preserves_full_owner_contract(monkeypatch) -> None:
    original = get_tool_definition("project_files")
    contract = {
        "schema_version": "test.v1",
        "source_label": "test source",
        "primary_rows": "rows",
        "fact_fields": ["rows[].id", "rows[].price", "coverage.complete"],
        "model_value_fields": ["rows", "coverage"],
        "pagination": {"mode": "keyset"},
        "missing_data_fields": ["rows[].price"],
    }
    definition = replace(original, output_contract=deepcopy(contract), output_contract_resolver=None)
    monkeypatch.setattr(tools, "get_tool_definition", lambda name: definition)

    item = tools.tool_descriptions((original.name,))[0]

    assert item["output_contract"] == {
        "schema_version": "test.v1",
        "primary_rows": "rows",
        "fact_fields": ["rows", "coverage"],
    }
    assert "Returns primary collection `rows`." in item["description"]
    assert "Source: test source." in item["description"]
    assert "rows[].price" not in item["description"]
    assert definition.resolve_output_contract({}) == contract
    item["output_contract"]["fact_fields"].append("mutated")
    assert definition.resolve_output_contract({}) == contract


def test_catalog_resolves_contract_with_static_payload_before_compressing() -> None:
    item = tools.tool_descriptions(
        ("option_positions_read",), static_payloads={"option_positions_read": {"action": "events"}}
    )[0]
    assert item["output_contract"]["schema_version"] == "option_positions_read.events_output.v1"
    assert item["output_contract"]["primary_rows"] == "rows"
    assert "next_cursor" in item["output_contract"]["fact_fields"]
    assert get_tool_definition("option_positions_read").resolve_output_contract({"action": "events"})["pagination"] == {
        "mode": "keyset",
        "cursor_ttl_seconds": 1800,
        "snapshot_boundary": "ingest_seq",
        "order": ["trade_time_ms DESC", "event_id DESC"],
    }


def test_catalog_example_omits_operator_paths_and_wrapper_metadata(monkeypatch) -> None:
    original = get_tool_definition("project_files")
    definition = replace(
        original,
        examples=(
            {"input": {"config_key": "us", "runtime_root": "/operator/root"}},
            {"title": "Search", "input": {"action": "search", "query": "wheel", "runtime_root": "/operator/root"}},
            {"input": {"action": "read", "relative_name": "AGENTS.md"}},
        ),
    )
    monkeypatch.setattr(tools, "get_tool_definition", lambda name: definition)

    item = tools.tool_descriptions((original.name,))[0]

    assert item["examples"] == [{"input": {"action": "search", "query": "wheel"}}]
    assert definition.examples[1]["input"]["runtime_root"] == "/operator/root"
