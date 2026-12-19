"""Real Feishu entry coverage for config scope and scheduler facts."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from functools import partial
from pathlib import Path

import pytest

from src.application import service_deploy
from src.application.agent_tools import scheduled_tasks_impl
from src.application.config_yaml import build_yaml_runtime_config_file
from src.application.inbound.feishu_ws import FeishuWsSettings, handle_feishu_ws_event
from tests.test_inbound_feishu_ws import _message_payload
from src.application.bot import channel_facade, runtime, tools


REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _forbid_legacy_execution(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected legacy channel or model invocation")

    monkeypatch.setattr(runtime, "request_model", forbidden)
    monkeypatch.setattr(channel_facade, "run_channel_request", forbidden)


def _bot_config(tmp_path: Path, provider_url: str) -> Path:
    path = tmp_path / "config.bot.json"
    path.write_text(
        json.dumps(
            {
                "bot": {'enabled': True, 'llm': {'provider': 'ollama', 'model': 'om-test', 'base_url': provider_url + '/v1', 'context_window_tokens': 128000, 'max_output_tokens': 2048, 'max_attempts': 1}}
            }
        ),
        encoding="utf-8",
    )
    return path


def _build_runtime_config(runtime_root: Path, *, market: str) -> Path:
    path = runtime_root / f"config.{market}.json"
    build_yaml_runtime_config_file(
        repo_root=REPO,
        market=market,
        config_path=REPO / "configs" / "examples" / "config.yaml.example",
        output_config_path=path,
    )
    return path


def _reply_collector(target: list[dict]):
    def reply(**kwargs):
        target.append(kwargs)
        return {"code": 0, "data": {"message_id": "reply"}}

    return reply


def _feishu_settings(
    tmp_path: Path, url: str, *, config_key: str | None, config_path: str | None = None
) -> FeishuWsSettings:
    return FeishuWsSettings(
        config_key=config_key,
        config_path=config_path,
        bot_config_path=str(_bot_config(tmp_path, url)),
        allowed_senders="feishu:ou_1",
        app_id="test",
        app_secret="test",
        audit_db=str(tmp_path / "audit.sqlite3"),
    )


def _run_ws_event(text: str, settings: FeishuWsSettings, replies: list[dict]) -> dict:
    return handle_feishu_ws_event(
        _message_payload(text=text),
        settings=settings,
        reply_fn=_reply_collector(replies),
        reaction_fn=lambda **kwargs: {"code": 0},
        execute_tool_fn=lambda *args, **kwargs: pytest.fail("unexpected Control execution"),
    )


@pytest.mark.parametrize("mode", [None, "full"], ids=["default-index", "explicit-full"])
def test_feishu_unknown_origin_stays_silent_with_runtime_reader_available(monkeypatch, tmp_path, mode):
    if mode is None:
        monkeypatch.delenv("OM_BOT_TOOL_DISCOVERY", raising=False)
    else:
        monkeypatch.setenv("OM_BOT_TOOL_DISCOVERY", mode)
    config = _build_runtime_config(tmp_path, market="us")
    state = tmp_path / "output_shared" / "state" / "scheduler_state_us.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"last_run_utc_by_account": {"lx": "2026-09-11T01:40:00+00:00"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    _verify_silent_text_and_readers(tmp_path, config, "us", "读取 lx 当前业务调度状态", ["runtime_status"])


def _verify_silent_text_and_readers(tmp_path, config, market, text, names):
    replies = []
    settings = _feishu_settings(tmp_path, "https://fixture.invalid", config_key=market)
    out = _run_ws_event(text, settings, replies)
    assert out["ok"] and out["data"]["inbound"]["status"] == "ignored"
    assert not replies
    for name in names:
        payload, error = tools.build_tool_payload(name, {}, fixed_input={"config_path": str(config), "config_key": market})
        assert error is None, error
        result = tools.call_read_tool(name, payload, allowed_tools=(name,))
        assert result["ok"], result


@pytest.mark.parametrize("failure", [None, "config_identity_mismatch", "config_stale"])
def test_feishu_explicit_income_checks_scope_before_read(monkeypatch, tmp_path, failure):
    from src.application.agent_tool_contracts import build_response
    from src.application.bot.config_scope import BotConfigScopeError, resolve_trusted_config_scope

    config = _build_runtime_config(tmp_path, market="us")
    payload = json.loads(config.read_text(encoding="utf-8"))
    if failure == "config_identity_mismatch":
        payload["_generated"]["market"] = "hk"
    elif failure == "config_stale":
        source = next(item for item in payload["_generated"]["sources"] if item.get("loaded"))
        source["sha256"] = "0" * 64
    config.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", "https://fixture.invalid")
    params = dict(config_key=None, config_path=str(config))
    if failure:
        with pytest.raises(BotConfigScopeError) as exc:
            resolve_trusted_config_scope(**params)
        assert exc.value.reason == failure
    settings = _feishu_settings(tmp_path, "https://fixture.invalid", **params)
    event = _message_payload(text="/income lx ytd")
    event["event"]["message"].update(chat_type="p2p", chat_id="oc_fixture")
    calls = []

    def read(name, args):
        calls.append((name, args))
        return build_response(tool_name=name, ok=True, data={})

    out = handle_feishu_ws_event(event, settings=settings, reply_fn=_reply_collector([]),
                                 reaction_fn=lambda **kw: {"code": 0}, execute_tool_fn=read)
    if failure:
        assert not out["ok"] and out["data"]["inbound"]["error_code"] == "SCOPE_ERROR"
        assert not calls
    else:
        assert out["ok"] and calls == [("option_performance_report", {"config_key": "us", "account": "lx", "period": "ytd"})]
    with sqlite3.connect(tmp_path / "audit.sqlite3") as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='bot_runs'").fetchone():
            assert conn.execute("SELECT count(*) FROM bot_runs").fetchone()[0] == 0


def test_feishu_hk_can_use_two_active_read_tools(monkeypatch, tmp_path):
    monkeypatch.delenv("OM_BOT_TOOL_DISCOVERY", raising=False)
    config = _build_runtime_config(tmp_path, market="hk")
    state = tmp_path / "output_shared" / "state" / "scheduler_state_hk.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps(
            {
                "last_run_utc_by_account": {"lx": "2026-09-11T01:40:00+00:00"},
                "last_notify_utc_by_account": {"lx": "2026-09-11T01:41:00+00:00"},
            }
        ),
        encoding="utf-8",
    )
    bundle = service_deploy.render_service_bundle(
        target="systemd",
        repo_root=REPO,
        runtime_root=tmp_path,
        accounts=["lx"],
        markets=["hk"],
        config_paths={"hk": config},
    )
    profile = json.loads(
        next(
            item for item in bundle["files"] if item["relative_path"] == "service.profile.json"
        )["content"]
    )
    (tmp_path / "service.profile.json").write_text(json.dumps(profile), encoding="utf-8")
    probes: list[list[str]] = []

    def run_os(command, **kwargs):
        probes.append(command)
        assert 0 < kwargs["timeout"] <= 1
        if "is-enabled" in command:
            return subprocess.CompletedProcess(command, 1, "disabled\n", "")
        return subprocess.CompletedProcess(command, 3, "inactive\n", "")

    monkeypatch.setattr(
        scheduled_tasks_impl,
        "scheduled_tasks_from_profile",
        partial(service_deploy.scheduled_tasks_from_profile, run_cmd=run_os),
    )
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    _verify_silent_text_and_readers(tmp_path, config, "hk", "查看 HK lx 调度历史、业务窗口和系统定时任务状态",
                                    ["runtime_status", "project_context"])
    assert probes == []
