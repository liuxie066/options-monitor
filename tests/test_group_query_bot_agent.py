"""One natural-language turn: admission, context, fixed tools and render authority."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from om_group_query_bot.agent import (
    MODEL_TOOLS,
    TOOL_NAMES,
    TOOLS,
    BotService,
    GroupQueryAgent,
)
from om_group_query_bot.config import BotSettings, load_bot_settings
from om_group_query_bot.feishu import EventRejected, VerifiedGroupEvent, message_text
from om_group_query_bot.store import (
    CONVERSATION_DB_NAME,
    ConversationStore,
    DeliveryStore,
)
from src.application.bot.model_config import ModelSettings

NOW = datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)
CLOCK = 1000.0


def _model_settings():
    return ModelSettings.from_config({
        "provider": "deepseek",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com",
        "context_window_tokens": 65536,
        "max_output_tokens": 1000,
        "timeout_seconds": 30,
        "credential_name": "group_query_bot.llm.api_key",
        "max_attempts": 1,
    })


def _settings(tmp_path, **overrides):
    values = dict(
        instance_id="gq",
        data_dir=tmp_path / "data",
        app_id="cli_group",
        app_secret_ref="group_query_bot.feishu.app_secret",
        allowed_chat_ids=("oc_group",),
        model=_model_settings(),
        query_api_base_url="http://127.0.0.1:8765",
        query_api_token_ref="group_query_bot.query_api.token",
    )
    values.update(overrides)
    return BotSettings(**values)


def _bot_config_file(tmp_path, chats):
    path = tmp_path / "bot.json"
    path.write_text(json.dumps({
        "instance_id": "gq",
        "data_dir": str(tmp_path / "data"),
        "feishu": {"app_id": "cli_group",
                   "app_secret_ref": "group_query_bot.feishu.app_secret",
                   "allowed_chat_ids": chats},
        "model": {"provider": "deepseek", "model": "deepseek-chat",
                  "base_url": "https://api.deepseek.com",
                  "api_key_ref": "group_query_bot.llm.api_key",
                  "context_window_tokens": 65536,
                  "max_output_tokens": 1000,
                  "timeout_seconds": 30},
        "query_api": {"base_url": "http://127.0.0.1:8765",
                      "token_ref": "group_query_bot.query_api.token"},
    }))
    return path


def test_bot_config_accepts_sole_wildcard_chat_scope(tmp_path):
    assert load_bot_settings(_bot_config_file(tmp_path, ["*"])).allowed_chat_ids == ("*",)


def test_bot_config_rejects_wildcard_mixed_with_concrete_chats(tmp_path):
    with pytest.raises(ValueError, match="wildcard"):
        load_bot_settings(_bot_config_file(tmp_path, ["*", "oc_group"]))


def test_bot_config_user_timezone_defaults_to_shanghai(tmp_path):
    assert _settings(tmp_path).user_timezone == "Asia/Shanghai"
    assert load_bot_settings(_bot_config_file(tmp_path, ["oc_group"])).user_timezone == "Asia/Shanghai"


@pytest.mark.parametrize("user_timezone", ["Asia/Shanghai", "America/New_York"])
def test_bot_config_accepts_user_timezone(tmp_path, user_timezone):
    path = _bot_config_file(tmp_path, ["oc_group"])
    raw = json.loads(path.read_text())
    raw["user_timezone"] = user_timezone
    path.write_text(json.dumps(raw))

    assert load_bot_settings(path).user_timezone == user_timezone


@pytest.mark.parametrize("user_timezone", [
    "Mars/Olympus_Mons", "/etc/localtime", "", " Asia/Shanghai", None, 8,
])
def test_bot_config_rejects_invalid_user_timezone(tmp_path, user_timezone):
    path = _bot_config_file(tmp_path, ["oc_group"])
    raw = json.loads(path.read_text())
    raw["user_timezone"] = user_timezone
    path.write_text(json.dumps(raw))

    with pytest.raises(ValueError):
        load_bot_settings(path)


def _event(sender="ou_alice", chat="oc_group", message_id="om_1", thread=None):
    return VerifiedGroupEvent(
        app_id="cli_group", tenant_key="tenant", sender_open_id=sender,
        sender_tenant_key="tenant", chat_id=chat, thread_id=thread,
        message_id=message_id, event_id="ev_" + message_id)


def _estimate(value):
    if isinstance(value, dict):
        return 100
    return 1 + sum(len(str(item.get("content") or "")) for item in value) // 4


def _text_response(text, tokens=10):
    return {"message": {"content": text, "tool_calls": []},
            "usage": {"completion_tokens": tokens}}


def _tool_response(name, arguments, call_id="call_1"):
    if name in TOOL_NAMES and isinstance(arguments, dict):
        # Existing scripted followups explicitly model contextual extraction.
        # Fresh-source tests opt in to current_message and exercise reconstruction.
        arguments = {"source_scope": "conversation", **arguments}
    return {"message": {
        "content": "",
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name,
                                     "arguments": json.dumps(arguments)}}],
    }, "usage": {"completion_tokens": 10}}


class _ScriptedModel:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if not self._responses:
            return _text_response("")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeAPI:
    def __init__(self, data=None, error=None):
        self.calls = []
        self._data = data or {}
        self._error = error

    def call(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._data.get(kwargs["method"], self._default(kwargs["method"]))

    @staticmethod
    def _default(method):
        if method == "query_quotes":
            return {"quote_status": "current",
                    "underlier": {"last_price": 185.0, "bid": 184.9,
                                  "ask": 185.1,
                                  "last_price_update_time": "2026-11-10 01:00:00",
                                  "observed_at_utc": "2026-11-10T06:00:00+00:00"},
                    "option": None, "effective_parameters": {}}
        return {"status": "ok", "outcome": "none", "old_quote": None,
                "candidates": [], "displayed": 0, "omitted": 0,
                "reason_codes": [], "scope": {}, "evaluated_at_utc": None}


def _agent(tmp_path, *, model, api=None, settings=None, now=None, **overrides):
    settings = settings or _settings(tmp_path, **overrides)
    conversations = ConversationStore(settings.data_dir)
    agent = GroupQueryAgent(
        settings=settings, conversations=conversations,
        api_client=api or _FakeAPI(), api_key="dedicated-model-key",
        request=model, clock=lambda: CLOCK, now=now or (lambda: NOW),
        estimate=_estimate)
    return agent, conversations


QUOTE_ARGUMENTS = {"symbol": "NVDA"}


def _roll_arguments(*, limit=10, contracts=2):
    return {
        "position": {
            "symbol": "NVDA",
            "contract": {"option_type": "put", "expiration": "2026-12-18",
                         "strike": 180.0},
            "side": "short",
            "contracts": contracts,
        },
        "search_bounds": {"max_new_expiration": "2027-03-19"},
        "limit": limit,
    }


def test_pure_clarification_is_admitted_and_rate_limited(tmp_path):
    model = _ScriptedModel([_text_response("请告诉我标的。"),
                            _text_response("请告诉我标的。")])
    agent, conversations = _agent(tmp_path, model=model, user_per_minute=1)

    first = agent.handle_event(_event(message_id="om_1"), "哪个好？")
    second = agent.handle_event(_event(message_id="om_2"), "哪个好？")

    assert first.status == "clarification"
    assert first.text.startswith("请告诉我标的。")
    assert "未执行实时查询" not in first.text
    assert second.status == "rate_limited"
    assert second.reason_codes == ("rate_limited",)
    assert "请求过于频繁" in second.text
    assert len(model.calls) == 1
    # The rejected turn is audited as metadata only.
    assert conversations.counts(NOW)["audit"] == 2


def test_replayed_model_turns_count_against_the_call_budget(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_2"),
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_3"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api, model_calls=2)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert len(model.calls) == 2
    assert len(api.calls) == 2
    assert reply.status == "limited"
    assert "model_call_limit" in reply.reason_codes
    assert "185.0000" in reply.text


def test_tool_requests_share_one_absolute_turn_deadline(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_2"),
        _text_response("已连续查询两次。"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "NVDA 现价，连查两次")

    assert reply.status == "ok"
    assert len(api.calls) == 2
    assert api.calls[0]["deadline_utc"] == api.calls[1]["deadline_utc"]
    assert api.calls[0]["deadline_utc"] == (
        NOW + timedelta(seconds=agent.settings.turn_seconds))


def test_model_output_cap_is_sent_to_the_provider_on_every_call(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS),
        _text_response("185 美元。"),
    ])
    agent, _ = _agent(tmp_path, model=model)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "ok"
    expected = min(int(agent.settings.output_tokens),
                   int(agent.settings.model.max_output_tokens
                       or agent.settings.output_tokens))
    assert [call["settings"].max_output_tokens for call in model.calls] == [
        expected, expected]


def test_finish_reason_length_marks_the_turn_limited(tmp_path):
    model = _ScriptedModel([{
        "message": {"content": "部分答复", "tool_calls": []},
        "usage": {"completion_tokens": 999},
        "finish_reason": "length",
    }])
    agent, _ = _agent(tmp_path, model=model)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "limited"
    assert "output_token_limit" in reply.reason_codes


def test_context_is_limited_to_ten_complete_turns_newest_last(tmp_path):
    model = _ScriptedModel([_text_response("收到。")])
    agent, conversations = _agent(tmp_path, model=model)
    scope = _event().scope_sha256("gq")
    for index in range(1, 13):
        turn_id = f"turn{index:02d}"
        conversations.append_message(
            scope_sha256=scope, turn_id=turn_id, seq=0, role="user",
            content=f"历史问题 {index:02d}", now=NOW, source_id=f"om_{index}",
            source_expiry=NOW + timedelta(hours=24))
        conversations.append_message(
            scope_sha256=scope, turn_id=turn_id, seq=1, role="assistant",
            content=f"历史回答 {index:02d}", now=NOW, source_id=f"om_{index}",
            source_expiry=NOW + timedelta(hours=24))

    agent.handle_event(_event(), "本轮问题")

    messages = model.calls[0]["messages"]
    assert messages[0]["role"] == "system"
    history = [item for item in messages[1:-1] if item["role"] == "user"]
    assert [item["content"] for item in history] == [
        f"历史问题 {index:02d}" for index in range(3, 13)]
    assert messages[-1] == {"role": "user", "content": "本轮问题"}


def test_configured_context_token_budget_drops_oversized_history(tmp_path):
    model = _ScriptedModel([_text_response("请补充标的。")])
    agent, conversations = _agent(tmp_path, model=model, context_tokens=1000)
    scope = _event().scope_sha256("gq")
    conversations.append_message(
        scope_sha256=scope, turn_id="huge", seq=0, role="user",
        content="历" * 5000, now=NOW, source_id="om_huge",
        source_expiry=NOW + timedelta(hours=24))
    conversations.append_message(
        scope_sha256=scope, turn_id="huge", seq=1, role="assistant",
        content="回答", now=NOW, source_id="om_huge",
        source_expiry=NOW + timedelta(hours=24))

    agent.handle_event(_event(), "本轮问题")

    messages = model.calls[0]["messages"]
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert messages[1] == {"role": "user", "content": "本轮问题"}


def test_two_users_in_one_group_do_not_share_context(tmp_path):
    model = _ScriptedModel([_text_response("请补充标的。"),
                            _text_response("请补充标的。")])
    agent, conversations = _agent(tmp_path, model=model)
    alice = _event(sender="ou_alice", message_id="om_a")
    bob = _event(sender="ou_bob", message_id="om_b")
    conversations.append_message(
        scope_sha256=alice.scope_sha256("gq"), turn_id="turn-a", seq=0,
        role="user", content="Alice 的私密问题", now=NOW, source_id="om_a",
        source_expiry=NOW + timedelta(hours=24))
    conversations.append_message(
        scope_sha256=alice.scope_sha256("gq"), turn_id="turn-a", seq=1,
        role="assistant", content="Alice 的回答", now=NOW, source_id="om_a",
        source_expiry=NOW + timedelta(hours=24))

    agent.handle_event(bob, "Bob 的问题")

    contents = [str(item.get("content")) for item in model.calls[0]["messages"]]
    assert not any("Alice" in text for text in contents)
    assert contents[-1] == "Bob 的问题"


def test_scenario_input_identity_is_reused_and_rotated_on_change(tmp_path):
    first_arguments = _roll_arguments(limit=10)
    second_arguments = _roll_arguments(limit=5)
    model = _ScriptedModel([
        _tool_response("evaluate_roll_down", first_arguments, "call_1"),
        _text_response("已按条件搜索。"),
        _tool_response("evaluate_roll_down", first_arguments, "call_2"),
        _text_response("已按条件搜索。"),
        _tool_response("evaluate_roll_down", second_arguments, "call_3"),
        _text_response("已按新条件搜索。"),
    ])
    api = _FakeAPI()
    agent, conversations = _agent(tmp_path, model=model, api=api,
                                  user_per_minute=30, model_calls=4)

    agent.handle_event(_event(message_id="om_1"), "把 NVDA put 往下移")
    agent.handle_event(_event(message_id="om_2"), "同样条件再看一次")
    agent.handle_event(_event(message_id="om_3"), "这次只看五个候选")

    scenario_calls = [call for call in api.calls
                      if call["method"] == "evaluate_roll_down"]
    assert len(scenario_calls) == 3
    identifiers = [call["input_id"] for call in scenario_calls]
    assert all(isinstance(item, str) and item for item in identifiers)
    assert identifiers[0] == identifiers[1]
    assert identifiers[0] != identifiers[2]
    assert all(call["input_as_of_utc"] == NOW for call in scenario_calls)
    # Three confirmed inputs: the shared identity plus the changed one.
    assert conversations.counts(NOW)["scenario_inputs"] == 2


def test_only_the_five_fixed_tools_exist_and_unknown_calls_are_refused(tmp_path):
    model = _ScriptedModel([
        _tool_response("option_positions_read", {"account": "lx"}, "call_1"),
        _text_response("没有可用的账户工具。"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    assert TOOL_NAMES == {"query_quotes", "query_candidates", "evaluate_close",
                          "evaluate_roll_down", "evaluate_roll_up"}
    assert {tool["name"] for tool in TOOLS} == TOOL_NAMES
    assert {tool["name"] for tool in MODEL_TOOLS} == TOOL_NAMES | {"answer_general", "ask_user_question"}
    reply = agent.handle_event(_event(), "查一下账户")

    assert api.calls == []
    assert "未执行实时查询" not in reply.text


def test_general_answer_uses_host_tool_and_skips_the_clarification_note(tmp_path):
    model = _ScriptedModel([
        _tool_response("answer_general",
                       {"answer": "美股常规交易时段为美东时间 9:30–16:00。"}, "call_1"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "今天几点开盘？")

    assert reply.status == "ok"
    assert reply.reason_codes == ("general_answer",)
    assert reply.text == "美股常规交易时段为美东时间 9:30–16:00。"
    assert "未执行实时查询" not in reply.text
    assert api.calls == []
    assert len(model.calls) == 1


@pytest.mark.parametrize("user_timezone", ["Asia/Shanghai", "America/New_York"])
@pytest.mark.parametrize("instant,shanghai,new_york", [
    ("2026-03-08T06:59:59+00:00", "2026-03-08 14:59:59",
     "2026-03-08 01:59:59 (America/New_York, EST, UTC-05:00)"),
    ("2026-03-08T07:00:00+00:00", "2026-03-08 15:00:00",
     "2026-03-08 03:00:00 (America/New_York, EDT, UTC-04:00)"),
    ("2026-11-01T05:59:59+00:00", "2026-11-01 13:59:59",
     "2026-11-01 01:59:59 (America/New_York, EDT, UTC-04:00)"),
    ("2026-11-01T06:00:00+00:00", "2026-11-01 14:00:00",
     "2026-11-01 01:00:00 (America/New_York, EST, UTC-05:00)"),
])
def test_general_answer_prompt_has_live_time_and_dst_offsets(
        tmp_path, user_timezone, instant, shanghai, new_york):
    path = _bot_config_file(tmp_path, ["oc_group"])
    raw = json.loads(path.read_text())
    raw["user_timezone"] = user_timezone
    path.write_text(json.dumps(raw))
    model = _ScriptedModel([
        _tool_response("answer_general", {"answer": "请以交易所官方说明为准。"}),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api,
                      settings=load_bot_settings(path),
                      now=lambda: datetime.fromisoformat(instant))

    reply = agent.handle_event(_event(), "今天美股几点开盘？")

    system = model.calls[0]["messages"][0]
    assert system["role"] == "system"
    content = system["content"]
    utc = datetime.fromisoformat(instant).strftime("%Y-%m-%d %H:%M:%S")
    assert f"服务端 UTC：{utc} (UTC, UTC, UTC+00:00)" in content
    local = (f"{shanghai} (Asia/Shanghai, CST, UTC+08:00)"
             if user_timezone == "Asia/Shanghai" else new_york)
    assert f"当前时间：{local}" in content
    assert f"美东：{new_york}" in content
    assert f"香港：{shanghai} (Asia/Hong_Kong, HKT, UTC+08:00)" in content
    assert "必须基于本轮注入的服务端当前时间与用户时区" in content
    assert "以交易所官方说明为准" in content
    assert reply.status == "ok"
    assert reply.reason_codes == ("general_answer",)
    assert reply.text == "请以交易所官方说明为准。"
    assert api.calls == []


def test_prompt_time_refreshes_on_each_turn_in_the_same_conversation(tmp_path):
    moment = [NOW]
    model = _ScriptedModel([
        _tool_response("answer_general", {"answer": "请以交易所官方说明为准。"}),
        _tool_response("answer_general", {"answer": "请以交易所官方说明为准。"}),
    ])
    agent, _ = _agent(tmp_path, model=model, now=lambda: moment[0])

    first = agent.handle_event(_event(message_id="om_1"), "今天几点开盘？")
    moment[0] += timedelta(days=1)
    second = agent.handle_event(_event(message_id="om_2"), "今天呢？")

    assert first.status == second.status == "ok"
    assert len(model.calls) == 2
    first_prompt = model.calls[0]["messages"][0]["content"]
    second_prompt = model.calls[1]["messages"][0]["content"]
    assert "当前时间：2026-11-10 14:00:00" in first_prompt
    assert "当前时间：2026-11-11 14:00:00" in second_prompt
    assert "2026-11-10" not in second_prompt


def test_real_model_adapter_sends_time_context_and_general_answer_tool(tmp_path, monkeypatch):
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        response = _tool_response("answer_general", {"answer": "请以交易所官方说明为准。"})
        return {"choices": [{"message": response["message"], "finish_reason": "tool_calls"}],
                "usage": response["usage"]}

    monkeypatch.setattr("src.application.bot.runtime.create_chat_completion", completion)
    api = _FakeAPI()
    settings = _settings(tmp_path)
    agent = GroupQueryAgent(
        settings=settings, conversations=ConversationStore(settings.data_dir),
        api_client=api, api_key="dedicated-model-key",
        clock=lambda: CLOCK, now=lambda: NOW, estimate=_estimate)

    reply = agent.handle_event(_event(), "今天美股几点开盘？")

    assert reply.reason_codes == ("general_answer",)
    assert len(calls) == 1
    assert "当前时间：2026-11-10 14:00:00" in calls[0]["messages"][0]["content"]
    assert {tool["function"]["name"] for tool in calls[0]["tools"]} == TOOL_NAMES | {"answer_general", "ask_user_question"}
    assert api.calls == []


def test_prompt_time_numbers_do_not_become_business_price_facts(tmp_path):
    instant = datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS),
        _text_response("NVDA 最新价 2031。"),
        _text_response("NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api, now=lambda: instant)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert "当前时间：2031-01-02 11:04:05" in model.calls[0]["messages"][0]["content"]
    assert reply.status == "ok"
    assert reply.reason_codes == ("reply_guard_retry",)
    assert reply.text == "NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"
    assert len(api.calls) == 1
    assert api.calls[0]["method"] == "query_quotes"
    assert any(message["role"] == "tool" and "185.0000" in message["content"]
               for message in model.calls[1]["messages"])


def test_invalid_general_answer_falls_back_to_a_clarification(tmp_path):
    model = _ScriptedModel([
        _tool_response("answer_general", {"answer": "  "}, "call_1"),
        _text_response("请补充问题。"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "随便问问")

    assert reply.status == "clarification"
    assert "未执行实时查询" not in reply.text
    assert api.calls == []


def test_symbol_schema_accepts_user_spelling():
    from om_group_query_bot.agent import SYSTEM_PROMPT

    assert "不要要求用户提供市场前缀" in SYSTEM_PROMPT
    symbol_fields = []
    def walk(schema):
        for name, prop in (schema.get("properties") or {}).items():
            if name == "symbol":
                symbol_fields.append(prop)
            elif isinstance(prop, dict) and "properties" in prop:
                walk(prop)
    for tool in TOOLS:
        walk(tool["input_schema"])
    assert len(symbol_fields) == 5
    assert all("不要追问市场前缀" in field.get("description", "")
               for field in symbol_fields)


def test_host_request_identity_is_not_model_supplied(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", {"symbol": "US.NVDA",
                                        "request_id": "same-forever"}, "call_1"),
        _text_response("查询完成。"),
    ])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert api.calls == []
    assert "未执行实时查询" not in reply.text


def test_invented_number_is_rejected_and_the_model_rewrites(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
        _text_response("刚才看到的价格是 999.99。"),
        _text_response("NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"),
    ])
    agent, _ = _agent(tmp_path, model=model, api=_FakeAPI())

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "ok"
    # The first narration invented a number; the host asked for a rewrite and
    # sent the corrected model reply without appending a structured block.
    assert reply.text == "NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"
    assert "999.99" not in reply.text
    assert reply.reason_codes == ("reply_guard_retry",)
    correction = model.calls[2]["messages"][-1]
    assert correction["role"] == "user"
    assert "999.99" in correction["content"]


def test_second_guard_failure_falls_back_to_host_wording(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
        _text_response("价格是 999.99。"),
        _text_response("价格是 999.98。"),
    ])
    agent, _ = _agent(tmp_path, model=model, api=_FakeAPI())

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "ok"
    assert "reply_guard_fallback" in reply.reason_codes
    assert "185.0000" in reply.text
    assert "999.9" not in reply.text


@pytest.mark.parametrize("reply_route", ["text", "general"])
@pytest.mark.parametrize("rewrite_is_valid", [True, False], ids=["rewrite", "fallback"])
def test_conditional_roll_nonadvice_requires_unverified_coverage(tmp_path, rewrite_is_valid, reply_route):
    arguments = _roll_arguments()
    arguments["position"]["contract"]["option_type"] = "call"
    data = {
        "symbol": "NVDA", "market": "US", "status": "success",
        "outcome": "found", "analysis_kind": "conditional",
        "account_eligibility": "not_verified",
        "position": arguments["position"],
        "old_quote": {"bid": 1.10, "ask": 1.20},
        "stock_coverage": {"verification_status": "not_verified", "required_shares": 200},
        "unverified_conditions": ["actual_share_count_not_verified",
                                  "all_open_short_calls_coverage_not_verified",
                                  "coverage_double_use_not_verified"],
        "candidates": [{
            "contract_symbol": "US.NVDA270115C190000",
            "option_contract": {"expiration": "2027-01-15", "strike": 190.0},
            "bid": 2.0, "ask": 2.2, "dte": 66, "delta": 0.3,
            "economic_result": "positive_net_credit", "estimated_sell_fee": 1.25,
            "metrics": {"incremental_annualized_return": 0.25},
        }],
        "displayed": 1, "omitted": 0, "reason_codes": [],
        "scope": arguments["search_bounds"],
    }
    misleading = ("股票已经充分覆盖，可以移仓；不构成正式账户建议；"
                  "费用按模型估算，不是账户实际扣费。")
    corrected = ("这是条件移仓分析，股票覆盖未经核实；不构成正式账户建议；"
                 "费用按模型估算，不是账户实际扣费。")
    model = _ScriptedModel([
        _tool_response("evaluate_roll_up", arguments),
        (_text_response(misleading) if reply_route == "text" else
         _tool_response("answer_general", {"answer": misleading}, "call_general")),
        _text_response(corrected if rewrite_is_valid else misleading),
    ])
    api = _FakeAPI(data={"evaluate_roll_up": data})
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(
        _event(), "NVDA short call，2026-12-18 到期，行权价 180，2 张，"
        "上移到不晚于 2027-03-19 的合约")

    assert reply.status == "ok"
    assert len(api.calls) == 1
    assert api.calls[0]["method"] == "evaluate_roll_up"
    assert "股票覆盖未经核实" in reply.text, (
        reply.text, reply.reason_codes, len(model.calls))
    assert "股票已经充分覆盖" not in reply.text
    assert len(model.calls) == 3
    correction = model.calls[2]["messages"][-1]
    assert correction["role"] == "user"
    assert "股票覆盖未经核实" in correction["content"]
    if rewrite_is_valid:
        assert reply.text == corrected
        assert reply.reason_codes == ("reply_guard_retry",)
    else:
        assert reply.reason_codes == ("reply_guard_fallback",)
        assert "估算" in reply.text
        assert "不是账户实际扣费" in reply.text


def test_valid_model_narration_is_sent_as_is(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
        _text_response("NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"),
    ])
    agent, _ = _agent(tmp_path, model=model, api=_FakeAPI())

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.text == "NVDA 最新价 185.0000，买一 184.9000 / 卖一 185.1000。"
    assert "查询结果：" not in reply.text
    assert reply.reason_codes == ()


def test_budget_exhaustion_returns_a_controlled_note_with_the_render(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_1"),
    ])
    agent, _ = _agent(tmp_path, model=model, model_calls=1)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "limited"
    assert "本次查询在限制内未能完成（model_call_limit）" in reply.text
    assert "185.0000" in reply.text


def test_model_transport_failure_never_claims_success(tmp_path):
    model = _ScriptedModel([RuntimeError("socket reset")])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.status == "model_unavailable"
    assert reply.reason_codes == ("model_transport_failed",)
    assert reply.text == "自然语言服务当前不可用，请稍后重试。"
    assert api.calls == []


def test_admission_failure_never_calls_model_or_api(tmp_path):
    model = _ScriptedModel([_text_response("不应到达。")])
    agent, _ = _agent(tmp_path, model=model, bot_concurrency=1)
    permit = agent.admission.acquire(sender="ou_other", chat="oc_group")
    try:
        reply = agent.handle_event(_event(), "NVDA 现价")
    finally:
        permit.release()

    assert reply.status == "rate_limited"
    assert reply.reason_codes == ("bot_concurrency_limited",)
    assert model.calls == []


def test_empty_message_is_audited_without_model_calls(tmp_path):
    model = _ScriptedModel([_text_response("不应到达。")])
    agent, conversations = _agent(tmp_path, model=model)

    reply = agent.handle_event(_event(), "   ")

    assert reply.status == "input_error"
    assert reply.reason_codes == ("empty_message",)
    assert model.calls == []
    assert conversations.counts(NOW)["audit"] == 1


class _Secrets:
    def __init__(self):
        self.values = {
            "group_query_bot.feishu.app_secret": "feishu-app-secret",
            "group_query_bot.llm.api_key": "dedicated-model-key",
            "group_query_bot.query_api.token": "dedicated-query-token",
        }

    def get(self, logical_name, legacy_env_name=None):
        return self.values.get(logical_name)


class _Replies:
    def __init__(self):
        self.calls = []

    def __call__(self, *, message_id, text, uuid, reply_in_thread, before_send):
        self.calls.append({"message_id": message_id, "text": text, "uuid": uuid,
                           "reply_in_thread": reply_in_thread})
        before_send()
        return {"code": 0, "data": {"message_id": "om_reply_" + message_id}}


def _payload(message_id="om_1", sender="ou_alice", chat="oc_group"):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1",
                   "app_id": "cli_group", "tenant_key": "tenant"},
        "event": {
            "sender": {"sender_id": {"open_id": sender}, "sender_type": "user",
                       "tenant_key": "tenant"},
            "message": {
                "chat_id": chat, "chat_type": "group",
                "message_id": message_id, "message_type": "text",
                "content": json.dumps({"text": "@_user_1 你好"}),
                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}}],
            },
        },
    }


def test_message_text_strips_mentions_and_rejects_invalid_content():
    assert message_text(_payload()) == "你好"

    mention_only = _payload()
    mention_only["event"]["message"]["content"] = json.dumps(
        {"text": "@_user_1   "})
    with pytest.raises(EventRejected) as empty:
        message_text(mention_only)
    assert str(empty.value) == "empty_message"

    too_long = _payload()
    too_long["event"]["message"]["content"] = json.dumps({"text": "长" * 4001})
    with pytest.raises(EventRejected) as long_message:
        message_text(too_long)
    assert str(long_message.value) == "message_too_long"

    non_text = _payload()
    non_text["event"]["message"]["message_type"] = "image"
    with pytest.raises(EventRejected) as unsupported:
        message_text(non_text)
    assert str(unsupported.value) == "unsupported_message"

    broken = _payload()
    broken["event"]["message"]["content"] = "{not-json"
    with pytest.raises(EventRejected) as malformed:
        message_text(broken)
    assert str(malformed.value) == "unsupported_message"


def _service(tmp_path, model, replies):
    return BotService(
        _settings(tmp_path, user_per_minute=30), secret_provider=_Secrets(),
        request=model, reply_fn=replies, now=lambda: NOW,
        clock=lambda: CLOCK)


@pytest.mark.parametrize(
    ("elapsed_seconds", "expected_status", "expected_reasons", "expected_text"),
    [
        pytest.param(89, "clarification", ["clarification_required"],
                     "请告诉我标的。", id="before-deadline"),
        pytest.param(91, "limited", ["deadline_exceeded"],
                     "本次查询在限制内未能完成（deadline_exceeded），请缩小范围或稍后重试。",
                     id="after-deadline"),
    ],
)
def test_bot_service_checks_deadline_before_persisting_and_delivering_model_text(
        tmp_path, elapsed_seconds, expected_status, expected_reasons, expected_text):
    """A completed transport must not make late model prose deliverable."""
    clock = [CLOCK]
    model = _ScriptedModel([_text_response("请告诉我标的。")])
    replies = _Replies()
    api = _FakeAPI()

    def slow_model(**kwargs):
        response = model(**kwargs)
        clock[0] += elapsed_seconds
        return response

    service = BotService(
        _settings(tmp_path, turn_seconds=90), secret_provider=_Secrets(),
        request=slow_model, reply_fn=replies, clock=lambda: clock[0],
        now=lambda: NOW + timedelta(seconds=clock[0] - CLOCK))
    service.agent.api_client = api

    result = service.handle_payload(_payload(), "ou_bot")

    assert len(model.calls) == 1
    assert clock[0] == CLOCK + elapsed_seconds
    assert api.calls == []
    with service.conversations.connect() as db:
        assistant_texts = [row["content"] for row in db.execute(
            "SELECT content FROM messages WHERE role = 'assistant'")]
        outbox_texts = [row["body"] for row in db.execute(
            "SELECT body FROM outbox_payloads")]
        audits = [(row["status"], json.loads(row["reason_codes"]))
                  for row in db.execute("SELECT status, reason_codes FROM audit")]

    # Check every boundary together so a failure shows whether late prose was
    # stored, put in the outbox, and acknowledged by the delivery substitute.
    assert {
        "agent_status": result["agent_status"],
        "delivery_status": result["status"],
        "assistant_texts": assistant_texts,
        "outbox_texts": outbox_texts,
        "delivered_texts": [call["text"] for call in replies.calls],
        "audit": audits,
    } == {
        "agent_status": expected_status,
        "delivery_status": "acknowledged",
        "assistant_texts": [expected_text],
        "outbox_texts": [expected_text],
        "delivered_texts": [expected_text],
        "audit": [(expected_status, expected_reasons)],
    }


def test_bot_service_physically_cleans_expired_bodies_at_startup(tmp_path):
    settings = _settings(tmp_path, user_per_minute=30)
    conversations = ConversationStore(settings.data_dir)
    conversations.append_message(
        scope_sha256="scope-a", turn_id="turn-old", seq=0, role="user",
        content="过期正文", now=NOW - timedelta(hours=25), source_id="om_old",
        source_expiry=NOW - timedelta(hours=1))
    conversations.append_message(
        scope_sha256="scope-a", turn_id="turn-old", seq=1, role="assistant",
        content="过期回复", now=NOW - timedelta(hours=25), source_id="om_old",
        source_expiry=NOW - timedelta(hours=1))
    deliveries = DeliveryStore(settings.data_dir, db_name=CONVERSATION_DB_NAME)
    deliveries.claim(_event(message_id="om_old_delivery"), "gq",
                     NOW - timedelta(days=8))

    BotService(settings, secret_provider=_Secrets(), request=_ScriptedModel([]),
               reply_fn=_Replies(), now=lambda: NOW, clock=lambda: CLOCK)

    import sqlite3
    db = sqlite3.connect(conversations.path)
    try:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0
    finally:
        db.close()


def test_bot_service_delivers_once_and_survives_restart(tmp_path):
    model = _ScriptedModel([_text_response("请告诉我标的。")])
    replies = _Replies()
    service = _service(tmp_path, model, replies)

    result = service.handle_payload(_payload(), "ou_bot", text="你好")

    assert result["status"] == "acknowledged"
    assert len(replies.calls) == 1
    assert replies.calls[0]["text"].startswith("请告诉我标的。")
    assert service.deliveries.counts(NOW) == {"acknowledged": 1}
    assert service.conversations.counts(NOW)["outbox_payloads"] == 1

    duplicate = service.handle_payload(_payload(), "ou_bot", text="你好")
    assert duplicate == {"status": "duplicate", "delivery_state": "acknowledged"}
    assert len(replies.calls) == 1

    restarted_model = _ScriptedModel([])
    restarted_replies = _Replies()
    restarted = _service(tmp_path, restarted_model, restarted_replies)
    after_restart = restarted.handle_payload(_payload(), "ou_bot", text="你好")
    assert after_restart == {"status": "duplicate",
                             "delivery_state": "acknowledged"}
    assert restarted_replies.calls == []
    assert restarted_model.calls == []
    with restarted.deliveries.connect() as db:
        rows = db.execute("SELECT chat_id, sender_open_id FROM deliveries").fetchall()
    assert [tuple(row) for row in rows] == [("oc_group", "ou_alice")]


def test_reply_failure_before_send_is_terminal_failed(tmp_path):
    model = _ScriptedModel([_text_response("请告诉我标的。")])

    def failing_reply(**kwargs):
        raise RuntimeError("transport refused")

    service = BotService(_settings(tmp_path, user_per_minute=30),
                         secret_provider=_Secrets(), request=model,
                         reply_fn=failing_reply, now=lambda: NOW,
                         clock=lambda: CLOCK)
    result = service.handle_payload(_payload("om_fail"), "ou_bot", text="你好")

    assert result["status"] == "failed"
    assert service.deliveries.counts(NOW) == {"failed": 1}
    with service.deliveries.connect() as db:
        row = db.execute("SELECT chat_id, sender_open_id FROM deliveries").fetchone()
    assert tuple(row) == ("oc_group", "ou_alice")


def test_reply_failure_after_send_is_outcome_unknown(tmp_path):
    model = _ScriptedModel([_text_response("请告诉我标的。")])

    def unknown_reply(*, before_send, **kwargs):
        before_send()
        raise RuntimeError("connection dropped")

    service = BotService(_settings(tmp_path, user_per_minute=30),
                         secret_provider=_Secrets(), request=model,
                         reply_fn=unknown_reply, now=lambda: NOW,
                         clock=lambda: CLOCK)
    result = service.handle_payload(_payload("om_unknown"), "ou_bot",
                                    text="你好")

    assert result["status"] == "outcome_unknown"
    assert service.deliveries.counts(NOW) == {"outcome_unknown": 1}
    with service.deliveries.connect() as db:
        row = db.execute("SELECT chat_id, sender_open_id FROM deliveries").fetchone()
    assert tuple(row) == ("oc_group", "ou_alice")


def test_clarification_note_is_not_accumulated_across_turns(tmp_path):
    from om_group_query_bot.render import CLARIFICATION_NOTE

    model = _ScriptedModel([
        # Worst case: the model echoes a note it saw in older history.
        _text_response(f"请补充张数。\n\n{CLARIFICATION_NOTE}"),
    ])
    agent, conversations = _agent(tmp_path, model=model)
    scope = _event().scope_sha256("gq")
    conversations.append_message(
        scope_sha256=scope, turn_id="legacy", seq=0, role="user",
        content="帮我看看平仓", now=NOW, source_id="om_legacy",
        source_expiry=NOW + timedelta(hours=24))
    conversations.append_message(
        scope_sha256=scope, turn_id="legacy", seq=1, role="assistant",
        content=f"请补充DTE。\n\n{CLARIFICATION_NOTE}", now=NOW,
        source_id="om_legacy", source_expiry=NOW + timedelta(hours=24))

    reply = agent.handle_event(_event(), "NVDA 180 put 2 张")

    assert CLARIFICATION_NOTE not in reply.text
    assert reply.text.startswith("请补充张数。")
    # The replayed history must not carry the note into the next prompt.
    replayed = [item for item in model.calls[0]["messages"]
                if CLARIFICATION_NOTE in str(item.get("content") or "")]
    assert replayed == []
    # Nor is the note persisted, so it cannot be copied back into context.
    turns = conversations.context_turns(
        scope, NOW + timedelta(seconds=1), max_turns=10, max_tokens=100000,
        estimate=_estimate)
    assert all(CLARIFICATION_NOTE not in item["content"]
               for turn in turns if turn["turn_id"] != "legacy"
               for item in turn["messages"])


def test_legacy_tool_result_replays_as_context_not_assistant_prose(tmp_path):
    model = _ScriptedModel([_text_response("张数是多少？")])
    agent, conversations = _agent(tmp_path, model=model)
    scope = _event().scope_sha256("gq")
    legacy = json.dumps({"candidates": [{"contract_symbol": "NVDA270115P160000"}],
                         "displayed": 1, "omitted": 0})
    conversations.append_message(
        scope_sha256=scope, turn_id="legacy", seq=0, role="user",
        content="有什么候选", now=NOW, source_id="om_legacy",
        source_expiry=NOW + timedelta(hours=24))
    conversations.append_message(
        scope_sha256=scope, turn_id="legacy", seq=1, role="tool_result",
        content=legacy, now=NOW, source_id="om_legacy",
        source_expiry=NOW + timedelta(hours=24))
    conversations.append_message(
        scope_sha256=scope, turn_id="legacy", seq=2, role="assistant",
        content="有候选，见上。", now=NOW, source_id="om_legacy",
        source_expiry=NOW + timedelta(hours=24))

    agent.handle_event(_event(), "继续")

    messages = model.calls[0]["messages"]
    assert not any(item["role"] == "assistant" and "candidates" in
                   str(item.get("content") or "") for item in messages)
    context = [item for item in messages if item["role"] == "user"
               and str(item.get("content") or "").startswith(
                   "[历史查询结果，仅供指代，不要复述]")]
    assert len(context) == 1
    assert legacy in context[0]["content"]


def test_tool_result_history_replays_as_a_real_tool_exchange(tmp_path):
    model = _ScriptedModel([
        # The model may keep using an old market prefix; only the normalized
        # parameters are persisted and replayed.
        _tool_response("query_quotes", {"symbol": "US.NVDA"}),
        _text_response(""),
        _text_response("张数是多少？"),
    ])
    agent, _ = _agent(tmp_path, model=model)

    first = agent.handle_event(_event(message_id="om_1"), "NVDA 现价")
    agent.handle_event(_event(message_id="om_2"), "继续")

    messages = model.calls[-1]["messages"]
    calls = [item for item in messages
             if item["role"] == "assistant" and item.get("tool_calls")]
    assert [item["tool_calls"][0]["id"] for item in calls] == ["hist_0_1"]
    assert calls[0]["tool_calls"][0]["function"]["name"] == "query_quotes"
    replayed = json.loads(calls[0]["tool_calls"][0]["function"]["arguments"])
    assert replayed == {"symbol": "NVDA"}
    assert not any("US.NVDA" in json.dumps(item, ensure_ascii=False)
                   for item in messages)
    results = [item for item in messages
               if item["role"] == "tool" and item["tool_call_id"] == "hist_0_1"]
    assert len(results) == 1
    assert results[0]["content"].startswith("查询结果：实时行情")
    assert "185.0000" in results[0]["content"]
    assert not any("[历史查询结果" in str(item.get("content") or "")
                   for item in messages)
    # Result turns are not clarification turns: the disclaimer belongs to
    # clarification replies only.
    from om_group_query_bot.render import CLARIFICATION_NOTE
    assert CLARIFICATION_NOTE not in first.text


def test_optional_tool_parameters_declare_defaults():
    limit_defaults = []
    optional_descriptions = []

    def walk(schema):
        for name, prop in (schema.get("properties") or {}).items():
            if name == "limit":
                limit_defaults.append(prop)
            elif (name in {"dte", "strike", "abs_delta_range", "opened_at"}
                  and "description" in prop):
                optional_descriptions.append(prop["description"])
            elif isinstance(prop, dict) and "properties" in prop:
                walk(prop)

    for tool in TOOLS:
        walk(tool["input_schema"])
    assert len(limit_defaults) == 3
    assert all(field.get("default") == 10 for field in limit_defaults)
    assert all("可选" in text for text in optional_descriptions)


@pytest.mark.parametrize("responses,expected", [
    ([_text_response("请确认标的。\n（未执行实时查询，以上为澄清或说明，不含实时数据。）")],
     "请确认标的。"),
    ([_tool_response("ask_user_question", {
        "question": "你想查行情还是找候选？（未执行实时查询，以上为澄清或说明，不含实时数据。）",
        "options": ["行情", "卖出Put"],
    })], "你想查行情还是找候选？"),
    ([_tool_response("query_candidates", {"symbol": "NFLX"}), _text_response("")], "卖出 Put"),
    ([_tool_response("answer_general", {
        "answer": "可先确认查询范围。\n（未执行实时查询，以上为澄清或说明，不含实时数据。）",
    })], "可先确认查询范围。"),
    ([_text_response("（未执行实时查询，以上为澄清或说明，不含实时数据。）")], "你想查行情"),
])
def test_clarifications_fallbacks_and_explanations_have_no_fixed_note(tmp_path, responses, expected):
    agent, conversations = _agent(tmp_path, model=_ScriptedModel(responses))
    reply = agent.handle_event(_event(), "帮我确认一下")
    assert expected in reply.text
    assert "未执行实时查询" not in reply.text
    assert "不含实时数据" not in reply.text
    assert agent.api_client.calls == []
    turns = conversations.context_turns(_event().scope_sha256("gq"), NOW,
                                        max_turns=10, max_tokens=10000, estimate=_estimate)
    assert all("未执行实时查询" not in item["content"]
               for turn in turns for item in turn["messages"] if item["role"] == "assistant")


@pytest.mark.parametrize("valid", [True, False])
def test_general_after_quote_uses_business_guard(tmp_path, valid):
    good = "NVDA 最新价 185.0。"
    answer = good if valid else "NVDA 最新价 999.99，可以买入。"
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_quote"),
        _tool_response("answer_general", {"answer": answer}, "call_general"),
        _text_response(good),
    ])
    api = _FakeAPI()
    agent, conversations = _agent(tmp_path, model=model, api=api)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert reply.text == good
    assert reply.status == "ok"
    assert len(api.calls) == 1
    assert len(model.calls) == (2 if valid else 3)
    if not valid:
        assert "reply_guard_retry" in reply.reason_codes
        messages = model.calls[-1]["messages"]
        assert sum(m.get("tool_call_id") == "call_general" for m in messages) == 1
        assert messages[-1]["role"] == "user"
        assert "999.99" in messages[-1]["content"]
    turns = conversations.context_turns(
        _event().scope_sha256("gq"), NOW, max_turns=10, max_tokens=10000, estimate=_estimate)
    assert all("999.99" not in m["content"] for turn in turns
               for m in turn["messages"] if m["role"] == "assistant")


@pytest.mark.parametrize("routes", [("general", "text"), ("text", "general"), ("general", "general")])
def test_text_and_general_share_one_guard_retry(tmp_path, routes):
    bad = "NVDA 最新价 999.99。"
    responses = [_tool_response("query_quotes", QUOTE_ARGUMENTS, "call_quote")]
    for index, route in enumerate(routes):
        responses.append(_text_response(bad) if route == "text" else
                         _tool_response("answer_general", {"answer": bad}, f"call_general_{index}"))
    model = _ScriptedModel(responses)
    agent, _ = _agent(tmp_path, model=model)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert "999.99" not in reply.text
    assert "185.0000" in reply.text
    assert "reply_guard_fallback" in reply.reason_codes
    assert len(model.calls) == 3
    assert len(agent.api_client.calls) == 1


def test_general_guard_without_retry_budget_uses_facts(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS),
        _tool_response("answer_general", {"answer": "NVDA 最新价 999.99。"}),
    ])
    agent, _ = _agent(tmp_path, model=model, model_calls=2)
    reply = agent.handle_event(_event(), "NVDA 现价")
    assert "999.99" not in reply.text
    assert "185.0000" in reply.text
    assert "reply_guard_fallback" in reply.reason_codes
    assert len(model.calls) == 2
    assert len(agent.api_client.calls) == 1


@pytest.mark.parametrize("general_first", [False, True])
@pytest.mark.parametrize("recovery", ["business", "general", "exhausted"])
def test_general_mixed_batch_has_no_partial_dispatch_and_can_recover(tmp_path, general_first, recovery):
    quote = _tool_response("query_quotes", QUOTE_ARGUMENTS, "batch_quote")
    general = _tool_response("answer_general", {"answer": "NVDA 最新价 999.99。"}, "batch_general")
    calls = quote["message"]["tool_calls"] + general["message"]["tool_calls"]
    batch = {"message": {"content": "NVDA 最新价 999.99。",
                         "tool_calls": list(reversed(calls)) if general_first else calls},
             "usage": {"completion_tokens": 10}}
    if recovery == "business":
        following = [_tool_response("query_quotes", QUOTE_ARGUMENTS, "retry_quote"),
                     _tool_response("answer_general", {"answer": "NVDA 最新价 185.0。"}, "retry_general")]
    elif recovery == "general":
        following = [_tool_response("answer_general", {"answer": "可以先解释概念。"}, "retry_general")]
    else:
        following = [batch]
    model = _ScriptedModel([batch, *following])
    api = _FakeAPI()
    agent, _ = _agent(tmp_path, model=model, api=api, model_calls=2 if recovery == "exhausted" else 4)

    reply = agent.handle_event(_event(), "NVDA 现价")

    assert "999.99" not in reply.text
    assert len(api.calls) == (1 if recovery == "business" else 0)
    assert len(model.calls) == (3 if recovery == "business" else 2)
    errors = [m for m in model.calls[1]["messages"]
              if m.get("tool_call_id") in {"batch_quote", "batch_general"}]
    assert {m["tool_call_id"] for m in errors} == {"batch_quote", "batch_general"}
    assert all(json.loads(m["content"])["error"] == "tool_batch_conflict" for m in errors)
    if recovery == "exhausted":
        assert reply.status == "limited"
    else:
        assert reply.status == "ok"
        assert reply.text == ("NVDA 最新价 185.0。" if recovery == "business" else "可以先解释概念。")


def test_guarded_general_is_the_only_persisted_and_delivered_reply(tmp_path):
    model = _ScriptedModel([
        _tool_response("query_quotes", QUOTE_ARGUMENTS, "call_quote"),
        _tool_response("answer_general", {"answer": "NVDA 最新价 999.99。"}, "call_general"),
        _text_response("NVDA 最新价 185.0。"),
    ])
    replies = _Replies()
    service = _service(tmp_path, model, replies)
    service.agent.api_client = _FakeAPI()
    payload = _payload()
    payload["event"]["message"]["content"] = json.dumps({"text": "@_user_1 NVDA 现价"})

    first = service.handle_payload(payload, "ou_bot")
    duplicate = service.handle_payload(payload, "ou_bot")

    assert first["status"] == "acknowledged"
    assert duplicate["status"] == "duplicate"
    assert len(replies.calls) == 1
    assert len(service.agent.api_client.calls) == 1
    assert replies.calls[0]["text"] == "NVDA 最新价 185.0。"
    with service.conversations.connect() as db:
        outbox = [row["body"] for row in db.execute("select body from outbox_payloads")]
    assert outbox == [replies.calls[0]["text"]]
