"""Project capability integration through the existing gateway and Bot boundary."""
import json
import time

import pytest

from src.application.agent_tool_registry import pure_read_toolsets
from src.application.agent_tools import project
from src.application.bot import tools
from src.application.tool_execution import execute_tool


def test_project_context_discovery_and_no_config(tmp_path, monkeypatch, example_config_path):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    response = execute_tool("project_context", {"config_key": "us"})
    assert response["ok"]
    scope = response["data"]["scope"]
    assert scope["config_status"] == "current"
    assert scope["accounts"] == json.loads(example_config_path.read_text())["accounts"]
    assert scope["market"] == "us"
    assert str(example_config_path.parent) not in json.dumps(response["data"])
    assert {"project_files", "project_context"} <= set(pure_read_toolsets()["project"])
    missing = execute_tool("project_context", {"config_path": str(tmp_path / "missing.json")})
    assert missing["ok"]
    assert missing["data"]["scope"]["config_status"] == "config_missing"
    assert missing["data"]["scope"]["accounts"] == []


def test_stale_configuration_is_not_account_authority(tmp_path, example_config_path):
    raw = json.loads(example_config_path.read_text())
    next(item for item in raw["_generated"]["sources"] if item.get("loaded"))["sha256"] = "0" * 64
    stale = tmp_path / "stale/config.us.json"
    stale.parent.mkdir()
    stale.write_text(json.dumps(raw))
    response = execute_tool("project_context", {"config_path": str(stale)})
    assert response["data"]["scope"]["config_status"] == "config_stale"
    run = execute_tool("project_files", {"resource": "run", "config_path": str(stale)})
    assert not run["ok"]
    assert run["error"]["code"] == "CONFIG_ERROR"


@pytest.mark.parametrize("tool", ["candidate_filter_explain", "candidate_rank_explain", "option_performance_report", "project_files"])
def test_common_account_scope_before_execution(tool, example_config_path):
    config = json.loads(example_config_path.read_text())
    account = config["accounts"][0]
    payload, error = tools.build_tool_payload(tool, {"account": account}, fixed_input={"config_path": str(example_config_path)})
    assert error is None
    assert payload["account"] == account
    rejected, error = tools.build_tool_payload(tool, {"account": "not-configured"}, fixed_input={"config_path": str(example_config_path)})
    assert rejected is None and "configured scope" in error
    missing, error = tools.build_tool_payload(tool, {"account": account}, fixed_input={"config_path": str(example_config_path.parent / "missing.json")})
    assert missing is None and "配置" in error


def test_hash_restoration_is_restricted_to_typed_project_hash_locations():
    raw_hash = "1234567890123456" * 4
    original = {"tool_name": "project_files", "ok": True,
                "source": {"revision": "token=DO_NOT_EXPOSE", "content_hash": raw_hash + "/private/secret"},
                "value": {"arbitrary": {"revision": raw_hash}, "text": raw_hash},
                "result_contract": {"pagination": {"mode": "none"}}}
    safe = tools.redact_model_observation(original)
    assert "DO_NOT_EXPOSE" not in str(safe)
    assert "/private/secret" not in str(safe)
    assert raw_hash not in str(safe)
    for changes in ({"tool_name": "receipt_read"}, {"ok": False}):
        safe = tools.redact_model_observation({**original, **changes, "source": {"revision": raw_hash}})
        assert safe["source"]["revision"] != raw_hash


@pytest.mark.parametrize("source", ["argument", "repo_default", "env:OM_RUNTIME_ROOT"])
def test_only_closed_context_source_enum_is_preserved(source):
    raw = {"ok": True, "tool_name": "project_context", "source": {"runtime_root_source": source},
        "value": {"source": {"runtime_root_source": source}, "text": "env:OM_RUNTIME_ROOT"}}
    projected = tools.redact_model_observation(raw)
    assert projected["source"]["runtime_root_source"] == source
    assert projected["value"]["source"]["runtime_root_source"] == source
    assert projected["value"]["text"] == "env:***REDACTED_ID***"


@pytest.mark.parametrize("source", ["env:OM_RUNTIME_ROOT_EXTRA", "env:om_private_id", "/private/runtime token=secret-value"])
def test_unknown_context_source_remains_redacted(source):
    from src.application.research.redaction import redact_value
    raw = {"ok": True, "tool_name": "project_context", "source": {"runtime_root_source": source},
        "value": {"source": {"runtime_root_source": source}}}
    assert tools.redact_model_observation(raw) == redact_value(raw)
    assert tools.redact_model_observation(raw)["source"]["runtime_root_source"] != source
    for mutation in ({"ok": False}, {"tool_name": "project_files"}):
        wrong_owner = {**raw, **mutation, "source": {"runtime_root_source": "env:OM_RUNTIME_ROOT"}}
        assert tools.redact_model_observation(wrong_owner) == redact_value(wrong_owner)


def test_model_cursor_preservation_keeps_body_redaction_and_audit_hashes():
    import hashlib
    from copy import deepcopy

    cursor = "opaque-page.om_cursor_fixture"
    response = {"ok": True, "data": {
        "basis": "evaluation", "rows": [{"kind": "allocation", "note": "provider om_body_fixture"}],
        "next_cursor": cursor, "pagination": {"next_cursor": cursor},
    }}
    original = deepcopy(response)
    observed = tools.model_observation("option_performance_report", response)
    assert observed["ok"]
    assert observed["data"]["rows"][0]["note"] == "provider ***REDACTED_ID***"
    audit = tools.audit_tool_event_payload(response)
    expected_hash = {"sha256": hashlib.sha256(cursor.encode("utf-8")).hexdigest()}
    assert audit["data"]["next_cursor"] == expected_hash
    assert audit["data"]["pagination"]["next_cursor"] == expected_hash
    assert audit["data"]["rows"][0]["note"] == "provider ***REDACTED_ID***"
    assert response == original
    assert (observed["data"]["next_cursor"], observed["data"]["pagination"]["next_cursor"]) == (cursor, cursor)


@pytest.mark.parametrize("action", ["list", "search"])
@pytest.mark.parametrize("controls", [{"max_lines": 40}, {"start_line": 2}])
def test_line_controls_error_is_actionable_through_gateway_and_host(tmp_path, monkeypatch, action, controls):

    (tmp_path / "README.md").write_text("intro\nneedle implementation rule\n")
    monkeypatch.setattr(project, "repo_base", lambda: tmp_path)
    payload = {"action": action, **controls}
    if action == "search":
        payload["query"] = "needle"
    response = execute_tool("project_files", payload)
    assert response["ok"] is False
    assert response["error"]["code"] == "INPUT_ERROR"
    assert response["error"]["message"] == "line_controls_require_read"
    hint = "start_line/max_lines 仅用于 action=read；list/search 请移除这两个参数后重试。"
    assert response["error"]["hint"] == hint
    definition = next(tool for tool in project.TOOLS if tool.name == "project_files")
    for key in controls:
        assert "action=read only" in tools._bot_input_schema(definition)["properties"][key]["description"]

    observed = tools.model_observation("project_files", response)
    assert not observed["ok"] and observed["error"]["message"] == "line_controls_require_read"
    assert observed["error"]["hint"] == hint


@pytest.mark.parametrize("status", ["incomplete", "covered"])
def test_candidate_rank_summary_keeps_own_date_and_partial_ranking_without_grid(tmp_path, status):
    from tests.candidate_evidence_helpers import seal_opening_candidate_fixture
    from tests.test_daily_decision_brief_service import _partial_range_provenance

    provenance = _partial_range_provenance(status=status)
    seal_opening_candidate_fixture(tmp_path, run_id="run-ranges", accepted_rows=[{
        "symbol": "NVDA", "contract_symbol": "NVDA_OBSERVED", "expiration": "2026-08-21",
        "strike": 100.0, **provenance,
    }])
    result = execute_tool("candidate_rank_explain", {
        "runtime_root": str(tmp_path), "account": "lx", "run_id": "run-ranges", "mode": "put", "top_n": 1,
    })
    assert result["ok"], result
    data = result["data"]
    assert len(data["ranked"]) == len(data["ranked_summary"]) == 1
    detail = data["ranked"][0]
    assert detail["required_data_coverage"] == provenance["required_data_coverage"]
    assert data["groups"][0]["ranked"][0]["required_data_coverage"] == provenance["required_data_coverage"]
    for projection in (detail, data["ranked_summary"][0], data["ranking_summary"][0]):
        assert projection["expiration"] == "2026-08-21"
        for key in ("required_data_expiration_status", "ranking_complete", "ranking_scope", "partial_candidate_policy"):
            assert projection[key] == provenance[key]
    assert detail["rank"] == 1
    assert detail["contract_symbol"] == "NVDA_OBSERVED"
    assert "required_data_coverage" not in data["ranked_summary"][0]
    assert "required_data_coverage" not in data["ranking_summary"][0]
    assert data["coverage"]["status"] == "complete"
