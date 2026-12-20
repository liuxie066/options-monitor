"""Project capability integration through the existing agent tool gateway."""
import json

import pytest

from src.application.agent_tool_registry import pure_read_toolsets
from src.application.agent_tools import project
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


@pytest.mark.parametrize("action", ["list", "search"])
@pytest.mark.parametrize("controls", [{"max_lines": 40}, {"start_line": 2}])
def test_line_controls_error_is_actionable_through_gateway(tmp_path, monkeypatch, action, controls):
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
