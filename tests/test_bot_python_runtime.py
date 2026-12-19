"""Shared transport, historical data integrity and closed legacy execution."""
import json
import time
from dataclasses import replace

import pytest

from src.application import query_cursor
from src.application.bot.contracts import AppResult, BotRequest, BotScope
from src.application.bot import tools
from tests.bot_test_support import run_contract
from src.application.bot.host_store import BotHostStore
from src.application.bot.model_config import ModelSettings
from src.application.bot.runtime import RunStopped
from src.application.bot.service import prepare_contract

MODEL = ModelSettings.from_config({'provider': 'deepseek', 'model': 'test-model', 'context_window_tokens': 64000, 'max_output_tokens': 2048})
TOOL = {'name': 'read', 'description': 'read', 'input_schema': {'type': 'object'}}


def answer(text='答案', reason='stop'):
    return {'message': {'role': 'assistant', 'content': text}, 'finish_reason': reason}


def call(name='read', args=None, id='call1'):
    return {'message': {'role': 'assistant', 'content': '', 'tool_calls': [{'id': id, 'function': {'name': name, 'arguments': json.dumps(args or {})}}]}, 'finish_reason': 'tool_calls'}


def script(replies, captured):
    def request(**kw):
        captured.append(kw)
        return replies.pop(0)
    return request


def _channel_contract(question, *, request_id, sender='alice', conversation='one'):
    return prepare_contract(BotRequest(
        request_id=request_id, source_entry='test', user_message=question,
        execution_environment='channel', explicit_scope=BotScope(config_key='us'),
        trusted_tool_scope={'authenticated_channel': 'test', 'authenticated_sender_id': sender,
                            'authenticated_conversation_id': conversation}))


@pytest.mark.parametrize("name", ["shell", "trade_execute", "find_tools", "get_tool_schema"])
def test_retired_or_unknown_tool_never_executes(monkeypatch, name):
    from src.application.bot import tools

    monkeypatch.setattr(tools, "execute_tool", lambda *a, **kw: pytest.fail("unexpected execution"))
    response = tools.call_read_tool(name, {}, allowed_tools=tools.available_read_tools())
    assert not response["ok"] and response["error"]["code"] == "POLICY_ERROR"


def contract(question):
    return prepare_contract(BotRequest(request_id='req-test', source_entry='local', user_message=question, explicit_scope=BotScope()))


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


def _read(name, args, **fixed):
    payload, error = tools.build_tool_payload(name, args, fixed_input=fixed)
    assert error is None, error
    result = tools.call_read_tool(name, payload, allowed_tools=(name,))
    assert result["ok"], result
    return tools.model_observation(name, result)


def test_project_source_through_public_tool_owner(tmp_path, monkeypatch):
    from src.application.agent_tools import project
    (tmp_path / "README.md").write_text("Covered call requires owned shares.")
    monkeypatch.setattr(project, "repo_base", lambda: tmp_path)
    monkeypatch.setattr(query_cursor, "_key", lambda: "isolated-test-key")
    observation = _read("project_files", {"action": "read", "relative_name": "README.md",
                                          "start_line": 1, "max_lines": 1})
    assert "Covered call requires owned shares." in json.dumps(observation)
    assert "tool_directory" not in tools.available_read_tools()


@pytest.mark.parametrize('api', ['openai-completions','openai-responses'])
def test_provider_wire_format_and_fractional_timeout(monkeypatch, api):
    from src.application.bot.runtime import request_model
    from src.infrastructure import openai_chat_completions, openai_responses
    seen=[]
    def post(url, payload, **kwargs):
        seen.append((url,payload,kwargs))
        if api=='openai-completions':
            return {'choices':[{'message':{'role':'assistant','content':'ok'},'finish_reason':'stop'}]}
        return {'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'ok'}]}]}
    monkeypatch.setattr(openai_chat_completions,'_post_json',post)
    monkeypatch.setattr(openai_responses,'_post_json',post)
    settings=replace(MODEL,api_kind=api)
    messages=[{'role':'system','content':'rules'}, {'role':'user','content':'question'}, call()['message'],
              {'role':'tool','tool_call_id':'call1','content':'evidence'}]
    status, = tools.tool_descriptions(("runtime_status",))
    result = request_model(settings=settings, api_key="test", messages=messages,
                           tools=[TOOL, status], timeout=.25, require_tool=True)
    assert len(seen) == 1
    schemas = [item.get("function", item) for item in seen[0][1]["tools"]]
    assert [item["name"] for item in schemas] == ["read", "runtime_status"]
    assert schemas[1]["parameters"] == status["input_schema"]
    assert result['message']['content']=='ok'
    assert seen[0][1]['tool_choice']=='required'
    assert seen[0][2]['timeout']==.25
    if api=='openai-responses':
        assert seen[0][1]['input'][-2]['type']=='function_call'
        assert seen[0][1]['input'][-1]['call_id']=='call1'
        assert seen[0][1]['store'] is False
    else:
        assert seen[0][1]['messages'][-1]['tool_call_id']=='call1'


def test_history_memory_cross_session_sender_isolation(tmp_path):
    from tests.test_bot_long_term_memory import act, run, setup, scope_from_contract

    host, memory = setup(tmp_path)
    act(memory, scope_from_contract(run(host)))
    same = scope_from_contract(run(host, "r2"))
    stranger = scope_from_contract(run(host, "r3", sender="bob"))
    assert memory.recall(same)["items"][0]["content"] == "我喜欢简短回答"
    assert memory.recall(stranger)["items"] == []


def test_recorded_filter_reason_through_reader(tmp_path, example_config_path, monkeypatch):
    from tests.candidate_evidence_helpers import seal_opening_candidate_fixture
    monkeypatch.setenv('OM_RUNTIME_ROOT', str(tmp_path))
    monkeypatch.setattr(query_cursor, '_key', lambda: 'isolated-filter-cursor')
    seal_opening_candidate_fixture(tmp_path, run_id='test-run', rejected_rows=[
        {'symbol':'NVDA','contract_symbol':'NVDA-test','rule':'risk_spread'}])
    observation = _read("candidate_filter_explain", {"symbol": "NVDA", "account": "lx",
                        "run_id": "test-run", "limit": 1}, config_path=str(example_config_path))
    assert observation['ok'], observation
    assert observation['data']['account']=='lx'
    assert 'risk_spread' in json.dumps(observation)


def test_actual_error_writer_to_safe_observation(tmp_path, example_config_path, monkeypatch):
    from tests.test_runtime_scoped_diagnostics import build_runtime_diagnostic_fixture
    fixture=build_runtime_diagnostic_fixture(tmp_path/'runtime')
    monkeypatch.setenv('OM_RUNTIME_ROOT',str(fixture['root']))
    monkeypatch.setattr(query_cursor,'_key',lambda:'isolated-error-cursor')
    observation = _read("runtime_logs", {"account": "lx", "run_id": fixture["run_id"]},
                        config_path=str(example_config_path))
    assert observation['ok'], observation
    assert 'account_config_hash_mismatch' in json.dumps(observation)
    assert 'private stderr' not in json.dumps(observation)


def test_wrong_sender_session_never_invokes_model(tmp_path):
    from src.application.bot.session import session_key_for_contract
    c=_channel_contract('question', request_id='identity', conversation='chat')
    other=replace(c,input={**c.input,'authenticated_sender_id':'bob'})
    result=run_contract(c,model_settings=MODEL,host_store=BotHostStore(tmp_path/'host.db'),
        session_key=session_key_for_contract(other),model_request=lambda **kw:pytest.fail('wrong identity reached model'))
    assert not result.ok


def test_replaced_run_lease_cannot_write_memory(tmp_path):
    from tests.test_bot_long_term_memory import act, run, setup, scope_from_contract

    host, memory = setup(tmp_path)
    scope = scope_from_contract(run(host))
    with host._connect() as conn:
        conn.execute("UPDATE bot_runs SET lease_id='replacement' WHERE run_id='r1'")
    with pytest.raises(ValueError, match="MEMORY_LEASE_LOST"):
        act(memory, scope)
    assert not memory.recall(scope)["items"]


def test_native_observation_can_back_explicit_experience(tmp_path):
    from src.application.bot.memory_worker import verified_sources_from_run
    from tests.test_bot_long_term_memory import run, setup, scope_from_contract

    host, memory = setup(tmp_path)
    quote = "请记住这次 lx 的错误原因"
    scope = scope_from_contract(run(host, text=quote), ["lx"])
    record = dict(host.run_record("r1"))
    record["events_json"] = json.dumps([{
        "type": "tool_result", "timestamp": record["started_at"],
        "payload": {"ref": "read1", "ok": True, "tool_name": "runtime_logs",
                    "tool_input": {"account": "lx"}, "data": {"coverage": {"status": "complete"},
                    "reason": "account_config_hash_mismatch"}},
    }])
    sources = verified_sources_from_run(record, scope=scope)
    assert set(sources) == {"evidence:r1:read1"}
    memory.act(run_id="r1", scope=scope, action="remember", lease_id="leaser1",
               deadline_monotonic=time.monotonic() + 5, verified_sources=sources,
               arguments={"idempotency_key": "exp", "expected_revision": 0, "expected_epoch": 0,
                          "kind": "experience", "account_scope": "lx", "content": "account_config_hash_mismatch",
                          "source_refs": list(sources), "source_quote": quote})
    assert memory.recall(scope)["items"][0]["content"] == "account_config_hash_mismatch"


@pytest.mark.parametrize('reason', ['max_output_tokens','content_filter'])
def test_responses_continues_only_output_limit(monkeypatch,reason):
    from src.application.bot.runtime import request_model
    monkeypatch.setattr('src.application.bot.runtime.create_response',lambda **kw:{
        'status':'incomplete','incomplete_details':{'reason':reason},'output':[]})
    settings=replace(MODEL,api_kind='openai-responses')
    kwargs=dict(settings=settings,api_key='',messages=[{'role':'user','content':'question'}],tools=[],timeout=1)
    if reason=='max_output_tokens':
        assert request_model(**kwargs)['finish_reason']=='length'
    else:
        with pytest.raises(RunStopped,match='incomplete_response'):
            request_model(**kwargs)


def test_source_lines_are_numbered_without_mutating_original():
    from src.application.bot.tools import model_observation
    source={'ok':True,'data':{'action':'read','config_revision':'a'*64,'source_hash':'b'*64,
        'source':{'content_hash':'c'*64},'body_range':{'start_line':661,'start_char':0},
        'text':'def policy():\n    return True\n'}}
    result=model_observation('project_files',source)
    assert result['data']['text']=='661|def policy():\n662|    return True\n663|'
    assert not {'config_revision','source_hash'} & result['data'].keys()
    assert 'content_hash' not in result['data']['source']
    assert source['data']['text']=='def policy():\n    return True\n'


def test_opening_policy_fits_one_host_observation():
    import inspect
    from domain.domain.engine.candidate_engine import (
        _project_opening_policy_conditions,
        evaluate_opening_candidate_policy,
    )
    from src.application.bot.tools import call_read_tool, conservative_json_tokens, model_observation

    search_resp = call_read_tool(
        'project_files',
        {
            'action': 'search',
            'resource': 'project',
            'relative_name': 'domain/domain/engine/candidate_engine.py',
            'query': 'def evaluate_opening_candidate_policy',
        },
        allowed_tools=('project_files',),
    )
    assert search_resp['ok'], search_resp
    context_start_line = search_resp['data']['entries'][0]['context_start_line']
    payload = {
        'action': 'read',
        'resource': 'project',
        'relative_name': 'domain/domain/engine/candidate_engine.py',
        'start_line': context_start_line,
        'max_lines': 300,
    }
    response = call_read_tool('project_files', payload, allowed_tools=('project_files',))
    observation = model_observation('project_files', response)
    assert observation['ok'], observation
    text = observation['data']['text']
    assert 'known earnings event falls within six calendar days' in text
    assert 'def _project_opening_policy_conditions' in text
    policy_lines, policy_start = inspect.getsourcelines(evaluate_opening_candidate_policy)
    cond_lines, cond_start = inspect.getsourcelines(_project_opening_policy_conditions)
    body_range = observation['data']['body_range']
    last_included_line = body_range['end_line'] - (1 if body_range['end_char'] == 0 else 0)
    cond_end_line = cond_start + len(cond_lines) - 1
    assert last_included_line >= policy_start + len(policy_lines) - 1
    assert last_included_line >= cond_end_line
    assert f"{cond_end_line}|{cond_lines[-1].rstrip()}" in text
    assert conservative_json_tokens(observation) <= 8000
