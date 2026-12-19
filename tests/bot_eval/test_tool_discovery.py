"""Legacy evaluation fixtures cannot trigger discovery or fabricate an answer."""
import pytest

from src.application.bot import tools
from src.application.bot.contracts import ExecutionContract
from src.application.bot.host import run_contract


@pytest.mark.parametrize("fixture_id", [
    "opening_candidate_snapshot_diagnostics_model_ready",
    "close_advice_notification_diagnostics_model_ready",
    "current_option_exposure_model_ready",
    "zzznonesuchunmatchable",
])
@pytest.mark.parametrize("mode", ["index", "full"])
def test_legacy_eval_never_loads_fixtures_or_calls_a_model(monkeypatch, fixture_id, mode):
    def forbidden(*args, **kwargs):
        pytest.fail("legacy execution")

    monkeypatch.setattr(tools, "call_read_tool", forbidden)
    request = ExecutionContract("test", "test", "om_chat", "eval", {"fixture_id": fixture_id},
                                {"read_only": True}, {})
    result = run_contract(request, process_environ={"OM_BOT_TOOL_DISCOVERY": mode},
                          model_request=forbidden, fixture_observations_loader=forbidden)
    assert not result.ok and result.error["code"] == "LEGACY_MODEL_PATH_DISABLED"
    assert not result.events and fixture_id not in result.user_response
