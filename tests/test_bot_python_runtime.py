"""Shared model transport and BotHostStore atomic commit/cancel guarantees."""
import json
from dataclasses import replace

import pytest

from src.application.bot.contracts import AppResult, ExecutionContract, new_id
from src.application.bot.host_store import BotHostStore
from src.application.bot.model_config import ModelSettings
from src.application.bot.runtime import RunStopped, request_model

MODEL = ModelSettings.from_config(
    {"provider": "deepseek", "model": "test-model", "context_window_tokens": 64000, "max_output_tokens": 2048}
)
TOOL = {"name": "read", "description": "read", "input_schema": {"type": "object"}}


def call(name="read", args=None, id="call1"):
    return {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": id, "function": {"name": name, "arguments": json.dumps(args or {})}}],
        },
        "finish_reason": "tool_calls",
    }


def contract(question: str) -> ExecutionContract:
    return ExecutionContract(
        contract_id=new_id("contract"),
        request_id="req-test",
        scene_name="om_chat",
        execution_environment="local",
        input={"user_message": question},
        policy={"read_only": True},
        decision_trace={},
    )


@pytest.mark.parametrize("fail_reply", [False, True])
def test_history_and_answer_commit_atomically(tmp_path, fail_reply):
    store = BotHostStore(tmp_path / "host.db")
    store.start_run("run", contract=contract("question"), session_key="session")
    assert store.claim_admission_decision("run", "commit") == "commit"
    result = AppResult(status="answered", run_id="run", user_response="answer")
    messages = [{"role": "user", "content": "question"}, {"role": "assistant", "content": "answer"}]

    def fail(_result):
        raise ValueError("cannot prepare reply")

    if fail_reply:
        with pytest.raises(ValueError, match="cannot prepare reply"):
            store.finish_run(result, chat_messages=messages, reply_builder=fail)
        assert store.chat_messages("session") == []
        assert store.run_record("run")["response_json"] is None
    else:
        store.finish_run(result, chat_messages=messages)
        assert store.chat_messages("session") == messages
        assert json.loads(store.run_record("run")["response_json"])["user_response"] == "answer"
    assert store.chat_messages("other-user") == []


def test_cancel_prevents_late_answer_commit(tmp_path):
    store = BotHostStore(tmp_path / "host.db")
    store.start_run("run", contract=contract("question"), session_key="cancel")
    assert store.request_cancel("run")
    assert store.claim_admission_decision("run", "commit") == "cancel"
    with pytest.raises(ValueError, match="no committed admission"):
        store.finish_run(AppResult(status="answered", run_id="run", user_response="late"))
    assert not store.chat_messages("cancel") and store.run_record("run")["response_json"] is None


@pytest.mark.parametrize("api", ["openai-completions", "openai-responses"])
def test_provider_wire_format_and_fractional_timeout(monkeypatch, api):
    from src.infrastructure import openai_chat_completions, openai_responses

    seen = []

    def post(url, payload, **kwargs):
        seen.append((url, payload, kwargs))
        if api == "openai-completions":
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}

    monkeypatch.setattr(openai_chat_completions, "_post_json", post)
    monkeypatch.setattr(openai_responses, "_post_json", post)
    settings = replace(MODEL, api_kind=api)
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "question"},
        call()["message"],
        {"role": "tool", "tool_call_id": "call1", "content": "evidence"},
    ]
    status_tool = {
        "name": "runtime_status",
        "description": "runtime status",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    result = request_model(
        settings=settings,
        api_key="test",
        messages=messages,
        tools=[TOOL, status_tool],
        timeout=0.25,
        require_tool=True,
    )
    assert len(seen) == 1
    schemas = [item.get("function", item) for item in seen[0][1]["tools"]]
    assert [item["name"] for item in schemas] == ["read", "runtime_status"]
    assert schemas[1]["parameters"] == status_tool["input_schema"]
    assert result["message"]["content"] == "ok"
    assert seen[0][1]["tool_choice"] == "required"
    assert seen[0][2]["timeout"] == 0.25
    if api == "openai-responses":
        assert seen[0][1]["input"][-2]["type"] == "function_call"
        assert seen[0][1]["input"][-1]["call_id"] == "call1"
        assert seen[0][1]["store"] is False
    else:
        assert seen[0][1]["messages"][-1]["tool_call_id"] == "call1"


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter"])
def test_responses_continues_only_output_limit(monkeypatch, reason):
    monkeypatch.setattr(
        "src.application.bot.runtime.create_response",
        lambda **kw: {"status": "incomplete", "incomplete_details": {"reason": reason}, "output": []},
    )
    settings = replace(MODEL, api_kind="openai-responses")
    kwargs = dict(settings=settings, api_key="", messages=[{"role": "user", "content": "question"}], tools=[], timeout=1)
    if reason == "max_output_tokens":
        assert request_model(**kwargs)["finish_reason"] == "length"
    else:
        with pytest.raises(RunStopped, match="incomplete_response"):
            request_model(**kwargs)
