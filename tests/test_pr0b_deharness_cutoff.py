from __future__ import annotations

import gc
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import weakref
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.analysis_routing import (
    ANALYSIS_REPLY_ROUTE,
    PROMPT_NOT_OPEN_TEXT,
    REDACTED_ANALYSIS_CONTROL,
    REDACTED_ANALYSIS_PROMPT,
    UNKNOWN_PRIVATE_HELP_TEXT,
    classify_sensitive_routing,
    parse_strict_prompt,
    sha256_utf8,
)
from src.application.bot import channel_facade, host as bot_host, local_harness
from src.application.bot.config_scope import resolve_replay_authorization
from src.application.bot.contracts import BotRequest, BotScope
from src.application.bot.control import inbound_service
from src.application.bot.control.audit import InboundAuditStore
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.diagnostics import check_bot_llm
from src.application.bot.control.inbound_service import handle_bot_request
from src.application.bot.control.model_operations import handle_model_operation
from src.application.bot.control.operation_signature import hash_operation_payload
from src.application.bot.control.operation_store import InboundOperationStore
from src.application.bot.host_schema import (
    UNKNOWN_DELIVERY_TTL_SECONDS,
    canonical_reply_payload_sha256,
)
from src.application.bot.host_store import BotHostStore, ReplyPayloadConflictError
from src.application.channels import status as channel_status
from src.application.channels.wechat_clawbot import (
    binding as wechat_binding,
    inbound as wechat_inbound,
    message as wechat_message,
)
from src.application.inbound import feishu as feishu_inbound, feishu_ws
from src.application.setup.check import run_setup_check
from src.interfaces.cli import bot_ops


REPO_ROOT = Path(__file__).resolve().parents[1]

LEGACY_MODEL_MODULES = (
    "src.application.bot.runtime",
    "src.application.bot.model_config",
    "src.application.bot.service",
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
)


def _run_isolated_python(
    code: str,
    *,
    blocked: tuple[str, ...] = LEGACY_MODEL_MODULES,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    harness = f"""
import importlib.abc
import json
import sys

BLOCKED = set({list(blocked)!r})

class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in BLOCKED or any(fullname.startswith(prefix + ".") for prefix in BLOCKED):
            raise ImportError(f"blocked legacy model module: {{fullname}}")
        return None

sys.meta_path.insert(0, _Blocker())

{code}
"""
    proc_env = dict(os.environ)
    proc_env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing_pp = proc_env.get("PYTHONPATH", "")
    proc_env["PYTHONPATH"] = f"{REPO_ROOT}:{existing_pp}" if existing_pp else str(REPO_ROOT)
    if env:
        proc_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-c", harness],
        cwd=str(REPO_ROOT),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"isolated subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _feishu_p2p_payload(
    *,
    text: str,
    sender: str = "ou_1",
    message_id: str = "om_p2p_1",
    chat_id: str = "oc_p2p_1",
    chat_type: str | None = "p2p",
    event_type: str = "im.message.receive_v1",
    message_type: str = "text",
    content: str | None = None,
    extra_message: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_type": message_type,
        "content": content if content is not None else json.dumps({"text": text}, ensure_ascii=False),
    }
    if message_id is not None:
        message["message_id"] = message_id
    if chat_id is not None:
        message["chat_id"] = chat_id
    if chat_type is not None:
        message["chat_type"] = chat_type
    if extra_message:
        message.update(extra_message)
    return {
        "schema": "2.0",
        "header": {"event_id": "evt_fallback_1", "event_type": event_type},
        "event": {
            "sender": {"sender_id": {"open_id": sender}},
            "message": message,
        },
    }


def _seed_wechat_private_binding(state_dir: Path, *, user_id: str = "wx_user_1", context_token: str = "ctx_priv_1") -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    state_dir.mkdir(parents=True, exist_ok=True)
    store = WechatClawbotStateStore(state_dir)
    store.save_state({"bot_token": "tok_seed", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
    store.save_bindings(
        {
            "bindings": {
                "primary": {
                    "to_user_id": user_id,
                    "context_token": context_token,
                    "group_id": None,
                    "chat_key": None,
                    "last_message_id": "wx_seed_0",
                    "last_text": "old_ordinary_msg",
                    "updated_at_utc": "2026-12-17T00:00:00+00:00",
                }
            },
            "updated_at_utc": "2026-12-17T00:00:00+00:00",
        }
    )


def _private_req(
    text: str,
    message_id: str,
    *,
    audit_db: Path,
    channel: str = "feishu",
    sender_id: str = "ou_1",
    conversation_id: str = "feishu:oc_p2p_1:ou_1",
    config_path: str | None = None,
    config_key: str | None = ...,
    bot_config_path: str | None = None,
    native_text: str | None = ...,
    native_message_id: str | None = ...,
    chat_kind: str = "private",
    origin: str = "direct_text",
) -> BotInboundRequest:
    resolved_key = (None if config_path else "us") if config_key is ... else config_key
    return BotInboundRequest(
        text=text,
        sender_id=sender_id,
        channel=channel,
        message_id=message_id,
        conversation_id=conversation_id,
        config_key=resolved_key,
        config_path=config_path,
        audit_db=str(audit_db),
        bot_config_path=bot_config_path,
        chat_kind=chat_kind,  # type: ignore[arg-type]
        native_text=text if native_text is ... else native_text,
        native_message_id=message_id if native_message_id is ... else native_message_id,
        origin=origin,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# T01: Missing model config + blocked legacy model modules + bot_ready cutover
# ---------------------------------------------------------------------------


def test_t01_deterministic_paths_and_bundle_upgrade_work_without_legacy_model_modules(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    (runtime / "resolved").mkdir(parents=True)
    (runtime / "output_shared" / "state").mkdir(parents=True)
    bot_cfg = runtime / "resolved" / "config.bot.json"
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {"enabled": True},
                "channels": {"feishu": {"enabled": True, "receive_enabled": True}},
            }
        ),
        encoding="utf-8",
    )
    release = tmp_path / "release"
    (release / "src/application/bot/control").mkdir(parents=True)
    (release / "src/application/bot/control/inbound_service.py").write_text("# det\n", encoding="utf-8")
    (release / "src/application/bot/host_store.py").write_text("# det\n", encoding="utf-8")
    # Deliberately omit src/application/bot/runtime.py in this release!

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "VERSION").write_text("4.6.102\n", encoding="utf-8")

    audit_db = runtime / "output_shared" / "state" / "inbound_control.sqlite3"
    result = _run_isolated_python(
        f"""
import json
from pathlib import Path
from src.application.analysis_routing import UNKNOWN_PRIVATE_HELP_TEXT, PROMPT_NOT_OPEN_TEXT
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.inbound_service import handle_bot_request
from src.application.bot.control.diagnostics import check_bot_llm
from src.application.setup.check import run_setup_check
from src.application import service_upgrade, runtime_bundle
from src.application.bot import host as bot_host, local_harness, channel_facade
from src.application.bot.contracts import BotRequest, ExecutionContract, BotScope
from src.interfaces.cli import bot_ops
import src.application.setup.check as setup_check_mod

setup_check_mod.channel_plugin_installed = lambda name: name == "feishu"
setup_check_mod.shutil.which = lambda _name: None

audit_db = {str(audit_db)!r}
bot_cfg = {str(bot_cfg)!r}
cfg_path = {str(example_config_path)!r}

help_out = handle_bot_request(
    BotInboundRequest(
        text="/help", sender_id="ou_1", channel="feishu", message_id="m_help",
        conversation_id="feishu:oc_1:ou_1", config_path=cfg_path, audit_db=audit_db,
        bot_config_path=bot_cfg, chat_kind="private", origin="direct_text",
        native_text="/help", native_message_id="m_help",
    ),
    allowed_senders="feishu:ou_1",
)
prompt_out = handle_bot_request(
    BotInboundRequest(
        text="/prompt 看看风险", sender_id="ou_1", channel="feishu", message_id="m_prompt",
        conversation_id="feishu:oc_1:ou_1", config_path=cfg_path, audit_db=audit_db,
        bot_config_path=bot_cfg, chat_kind="private", origin="direct_text",
        native_text="/prompt 看看风险", native_message_id="m_prompt",
    ),
    allowed_senders="feishu:ou_1",
)
setup_out = run_setup_check(repo_root=Path({str(root)!r}), markets=["us"], include_local_env_file=False)
readiness = service_upgrade._runtime_readiness(release_dir=Path({str(release)!r}))
llm_diag = check_bot_llm(repo_root=Path({str(root)!r}), config_path=Path(bot_cfg), live=True)

contract = ExecutionContract(
    contract_id="c1", request_id="r1", scene_name="general",
    execution_environment="local", input={{"user_message": "hi"}},
    policy={{}}, decision_trace={{}},
)
host_res = bot_host.run_contract(contract)
harness_res = local_harness.run_local_request(
    BotRequest(request_id="r2", source_entry="cli", user_message="hi"),
    reference_year=2026,
)
facade_res = channel_facade.run_channel_request(
    user_message="hi", config_key="us", channel="feishu", sender_id="ou_1", conversation_id="feishu:oc_1:ou_1",
)
import argparse
cli_res = bot_ops.handle_bot_command(
    argparse.Namespace(bot_command="run", message="hi", audit_db=audit_db, include_events=False)
)

# Verify disabled bot NEVER reports bot_ready
Path(bot_cfg).write_text(json.dumps({{"bot": {{"enabled": False}}, "channels": {{"feishu": {{"enabled": True, "receive_enabled": True}}}}}}), encoding="utf-8")
disabled_out = run_setup_check(repo_root=Path({str(root)!r}), markets=["us"], include_local_env_file=False)

print(json.dumps({{
    "help_ok": help_out["ok"],
    "prompt_text": prompt_out["data"]["response_text"],
    "prompt_expected": PROMPT_NOT_OPEN_TEXT,
    "bot_ready": setup_out["summary"]["bot_ready"],
    "model_check_status": {{c["name"]: c["status"] for c in setup_out["checks"]}}["bot.model_context"],
    "disabled_bot_ready": disabled_out["summary"]["bot_ready"],
    "readiness": readiness,
    "smoke_import_has_no_legacy": (
        "src.application.bot.host" not in [part.strip().removeprefix("import ").strip() for part in service_upgrade._DETERMINISTIC_BOT_SMOKE_IMPORT.split(";")]
        and "src.application.bot.runtime" not in [part.strip().removeprefix("import ").strip() for part in service_upgrade._DETERMINISTIC_BOT_SMOKE_IMPORT.split(";")]
    ),
    "llm_diag_summary": llm_diag["summary"],
    "host_err": (host_res.error or {{}}).get("code"),
    "harness_err": (harness_res.error or {{}}).get("code"),
    "facade_err": (facade_res.error or {{}}).get("code"),
    "cli_err": (cli_res.get("error") or {{}}).get("code") if isinstance(cli_res, dict) else None,
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}, ensure_ascii=False))
""",
        env={
            "OM_RUNTIME_ROOT": str(runtime),
            "OM_INBOUND_AUDIT_DB": str(audit_db),
        },
    )

    assert result["help_ok"] is True
    assert result["prompt_text"] == PROMPT_NOT_OPEN_TEXT
    assert result["bot_ready"] is True
    assert result["model_check_status"] == "info"
    assert result["disabled_bot_ready"] is False
    assert result["readiness"] == {"ok": True, "runtime": "python"}
    assert result["smoke_import_has_no_legacy"] is True
    assert result["llm_diag_summary"]["legacy_diagnostic"] is True
    assert result["llm_diag_summary"]["live_disabled"] is True
    assert result["llm_diag_summary"]["live_checked"] is False
    assert result["host_err"] == "LEGACY_MODEL_PATH_DISABLED"
    assert result["harness_err"] == "LEGACY_MODEL_PATH_DISABLED"
    assert result["facade_err"] == "LEGACY_MODEL_PATH_DISABLED"
    assert result["cli_err"] == "LEGACY_MODEL_PATH_DISABLED"
    assert result["loaded_blocked"] == []


# ---------------------------------------------------------------------------
# T02: Zero implicit model / control_requested / retired /model resurrection
# ---------------------------------------------------------------------------


def test_t02_cutoff_and_model_retirement_preserve_deterministic_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # No implicit model symbols on inbound_service.
    for removed_symbol in ("_run_bot", "run_channel_request", "_bot_reply_builder", "_control_command_from_bot"):
        assert not hasattr(inbound_service, removed_symbol)

    # Historical pending model_use preview must remain read-only and cannot be resurrected.
    op_store = InboundOperationStore(audit_db)
    legacy_payload = {"target_model": "deepseek-default", "config": {"source_sha256": "abc"}}
    op_store.save_preview(
        operation_id="hist_model_1",
        command_id="hist_cmd_1",
        channel="feishu",
        sender_id="ou_1",
        conversation_id="feishu:oc_p2p_1:ou_1",
        operation_type="model_use",
        payload_hash=hash_operation_payload(legacy_payload),
        payload=legacy_payload,
        preview={"summary": "old model switch"},
        ttl_seconds=3600,
    )

    for retired_cmd in ("/model", "/model list", "/model use deepseek-default", "/confirm model", "/confirm model hist_model_1", "/cancel model"):
        out = handle_bot_request(
            _private_req(
                retired_cmd,
                f"m_{abs(hash(retired_cmd))}",
                audit_db=audit_db,
                config_path=str(example_config_path),
                bot_config_path=str(bot_cfg),
            ),
            allowed_senders="feishu:ou_1",
        )
        assert out["ok"] is False
        assert out["error"]["code"] == "UNSUPPORTED_OPERATION"

    # /pending still shows notice without executing model_use; status stays previewed.
    pending = handle_bot_request(
        _private_req("/pending", "m_pending", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert pending["ok"] is True
    assert op_store.get("hist_model_1")["status"] == "previewed"

    # Direct handle_model_operation fails closed.
    with pytest.raises(AgentToolError) as exc_info:
        handle_model_operation(
            type("Cmd", (), {"intent_name": "model_confirm", "arguments": {"operation_id": "hist_model_1"}})(),
            _private_req("/confirm model", "m_direct", audit_db=audit_db),
            command_id="c_direct",
            store=op_store,
        )
    assert exc_info.value.code == "UNSUPPORTED_OPERATION"

    # Unknown private free-form returns exact Q3 help; group & unknown stay silent.
    priv = handle_bot_request(
        _private_req("随便聊聊市场", "m_priv_free", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert priv["ok"] is True
    assert priv["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT

    for non_priv_kind in ("group", "unknown"):
        res = handle_bot_request(
            _private_req(
                "随便聊聊市场",
                f"m_{non_priv_kind}_free",
                audit_db=audit_db,
                config_path=str(example_config_path),
                bot_config_path=str(bot_cfg),
                chat_kind=non_priv_kind,
            ),
            allowed_senders="feishu:ou_1",
        )
        assert res["ok"] is True
        assert res["data"]["response_text"] == ""
        assert res["data"]["decision"]["reason"] == "ignored_non_private"

    # Explicit deterministic command (/status) still works cleanly.
    tool_calls: list[str] = []
    status_out = handle_bot_request(
        _private_req("/status", "m_status", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
        execute_tool_fn=lambda name, payload: tool_calls.append(name) or build_response(tool_name=name, ok=True, data={"status": "ok"}),
    )
    assert status_out["ok"] is True
    assert tool_calls == ["runtime_status"]


# ---------------------------------------------------------------------------
# T03: Trusted provenance (Feishu + WeChat) & strict /prompt parsing
# ---------------------------------------------------------------------------


def test_t03_feishu_and_wechat_provenance_and_strict_prompt_syntax(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Feishu trusted private direct text preserves unstripped native_text.
    valid_p2p = _feishu_p2p_payload(text="/prompt  分析持仓  ", message_id="om_valid_1")
    req = feishu_inbound.feishu_payload_to_inbound_request(valid_p2p, audit_db=str(audit_db))
    assert req.chat_kind == "private"
    assert req.origin == "direct_text"
    assert req.native_message_id == "om_valid_1"
    assert req.native_text == "/prompt  分析持仓  "

    # Non-text card message is rejected at adapter level.
    with pytest.raises(AgentToolError):
        feishu_inbound.feishu_payload_to_inbound_request(
            _feishu_p2p_payload(text="/prompt hi", message_id="om_card", message_type="interactive"),
            audit_db=str(audit_db),
        )

    # 2. Feishu untrusted / non-private text variants never earn private+direct_text analysis privilege.
    untrusted_feishu_cases = [
        ("group", _feishu_p2p_payload(text="/prompt hi", chat_type="group", message_id="om_grp")),
        ("missing_chat_type", _feishu_p2p_payload(text="/prompt hi", chat_type=None, message_id="om_noct")),
        ("missing_chat_id", _feishu_p2p_payload(text="/prompt hi", chat_id=None, message_id="om_nocid")),
        ("event_id_fallback", _feishu_p2p_payload(text="/prompt hi", message_id=None)),
        ("reply_parent", _feishu_p2p_payload(text="/prompt hi", message_id="om_par", extra_message={"parent_id": "om_old"})),
        ("quote_root", _feishu_p2p_payload(text="/prompt hi", message_id="om_root", extra_message={"root_id": "om_old"})),
        ("mention_tag", _feishu_p2p_payload(text='<at user_id="bot">B</at> /prompt hi', message_id="om_at")),
        ("extra_content_key", _feishu_p2p_payload(text="/prompt hi", message_id="om_extra", content=json.dumps({"text": "/prompt hi", "extra": 1}))),
    ]
    for label, payload in untrusted_feishu_cases:
        parsed = feishu_inbound.feishu_payload_to_inbound_request(payload, audit_db=str(audit_db))
        assert not (parsed.chat_kind == "private" and parsed.origin == "direct_text" and parsed.native_message_id), label
        res = handle_bot_request(
            replace(parsed, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
            allowed_senders="feishu:ou_1",
        )
        assert res["data"].get("response_text") != PROMPT_NOT_OPEN_TEXT, label
        if parsed.chat_kind != "private":
            assert res["data"].get("response_text", "") == "", label

    # 3. WeChat provenance: missing group_id alone MUST stay unknown (never proves private).
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    no_group_only = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_m_nogrp",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt hi"}}],
    }
    prov_unknown = wechat_message.wechat_message_provenance(no_group_only)
    assert prov_unknown.chat_kind == "unknown"

    nested_quote = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_m_quote",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt hi"}, "ref_msg": {"title": "quoted"}}],
    }
    prov_quote = wechat_message.wechat_message_provenance(nested_quote)
    assert prov_quote.origin == "other"

    valid_wx = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_m_ok",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt\t看看NVDA"}}],
    }
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        valid_wx,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        state_dir=str(state_dir),
    )
    assert wx_req.chat_kind == "private"
    assert wx_req.origin == "direct_text"
    assert wx_req.native_message_id == "wx_m_ok"
    assert wx_req.native_text == "/prompt\t看看NVDA"
    wx_out = handle_bot_request(replace(wx_req, bot_config_path=str(bot_cfg)), allowed_senders="wechat:wx_u1")
    assert wx_out["ok"] is True
    assert wx_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    # 4. Strict /prompt syntax edge cases.
    assert parse_strict_prompt("/prompt 看看").kind == "prompt_question"
    assert parse_strict_prompt("/prompt 看看").question == "看看"
    assert parse_strict_prompt("/prompt\t看看").kind == "prompt_question"
    assert parse_strict_prompt("/prompt\t看看").question == "看看"
    assert parse_strict_prompt("/prompt").kind == "prompt_bare"
    assert parse_strict_prompt("/prompt   ").kind == "prompt_bare"
    for invalid_prompt in (
        "/promptx 看看",
        "/PROMPT 看看",
        "/Prompt 看看",
        " /prompt 看看",
        "\t/prompt 看看",
        "\u200b/prompt 看看",
        "/prompt\n看看",
        "/prompt\u3000看看",
    ):
        assert parse_strict_prompt(invalid_prompt).kind == "prompt_variant", invalid_prompt

    # Bare /prompt returns Q3 help; leading-space /prompt returns Q3 help (never triggers analysis).
    bare_out = handle_bot_request(
        _private_req("/prompt", "m_bare", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert bare_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT

    spaced_out = handle_bot_request(
        _private_req(
            "/prompt 确认执行",
            "m_spaced",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            native_text=" /prompt 确认执行",
        ),
        allowed_senders="feishu:ou_1",
    )
    assert spaced_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT

    # Known deterministic command with bad arguments keeps its original error path (not swallowed by /prompt).
    bad_cmd = handle_bot_request(
        _private_req("/record-open", "m_bad_cmd", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert bad_cmd["ok"] is False
    assert bad_cmd["error"]["code"] in {"INPUT_ERROR", "NEEDS_CLARIFICATION"}


# ---------------------------------------------------------------------------
# T04: Routing priority, /prompt smuggling isolation, cancel/replace once
# ---------------------------------------------------------------------------


def test_t04_prompt_smuggling_and_cancel_replace_routing_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # /prompt containing control/confirm/cancel words MUST NOT trigger control execution.
    monkeypatch.setattr(
        inbound_service,
        "execute_explicit_control",
        lambda *_a, **_kw: pytest.fail("smuggled control inside /prompt must never execute"),
    )
    for idx, smuggled in enumerate(("/prompt 确认执行", "/prompt /confirm trade op_1", "/prompt 取消分析")):
        out = handle_bot_request(
            _private_req(smuggled, f"m_smug_{idx}", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
            allowed_senders="feishu:ou_1",
        )
        assert out["ok"] is True
        assert out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    # Cancel + replace with `/prompt /confirm trade op_1` cancels active run once and routes replacement to /prompt Q3 notice.
    host = BotHostStore(audit_db)
    _, cfg_path, authority = channel_facade.resolve_trusted_config_scope(config_key=None, config_path=str(example_config_path))
    from src.application.bot.service import prepare_contract

    contract = prepare_contract(BotRequest(request_id="r_act", source_entry="channel:feishu", user_message="old", explicit_scope=BotScope(config_path=cfg_path)))
    contract.input.update(
        {
            "authenticated_channel": "feishu",
            "authenticated_sender_id": "ou_1",
            "authenticated_conversation_id": "feishu:oc_p2p_1:ou_1",
            "authority_scope": authority,
            "config_path": cfg_path,
        }
    )
    session = channel_facade._channel_session_key(
        channel="feishu", sender_id="ou_1", conversation_id="feishu:oc_p2p_1:ou_1", authority_scope=authority,
    )
    host.start_run("run_t04_1", contract=contract, session_key=session)

    replace_payload = _feishu_p2p_payload(
        text="取消当前分析，改为 /prompt /confirm trade op_1",
        message_id="om_t04_rep",
    )
    pre = feishu_inbound.prepare_feishu_analysis_control(
        replace_payload,
        allowed_senders="feishu:ou_1",
        config_key=None,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        received_monotonic=time.monotonic(),
        bot_config_path=str(bot_cfg),
    )
    assert pre["status"] == "cancelled" and pre["target_run_id"] == "run_t04_1"
    assert host.is_cancel_requested("run_t04_1")

    # Main path consumes same target record once, routes replacement to Q3 transition notice (not /confirm).
    main_out = feishu_inbound.handle_feishu_payload(
        replace_payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
    )
    assert main_out["ok"] is True
    assert main_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    # Same message_id with different text is rejected!
    tampered = _feishu_p2p_payload(
        text="取消当前分析，改为 /prompt 另一段文本",
        message_id="om_t04_rep",
    )
    with pytest.raises(AgentToolError):
        feishu_inbound.prepare_feishu_analysis_control(
            tampered,
            allowed_senders="feishu:ou_1",
            config_key=None,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            received_monotonic=time.monotonic(),
            bot_config_path=str(bot_cfg),
        )


# ---------------------------------------------------------------------------
# T18 + Linus #1, #2, #4, #5: Zero sensitive plaintext persistence & safety
# ---------------------------------------------------------------------------


def test_t18_linus_1_4_5_zero_plaintext_bindings_audit_no_native_and_revocation_replay(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    secret_marker = "TOPSECRET_PROMPT_XYZ_991"
    state_dir = tmp_path / "wx-state"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    # Verify all 4 WeChat binding write sites overwrite old last_text with "" for sensitive AND conservative events (Linus #1).
    sensitive_events = [
        {"from_user_id": "wx_u1", "context_token": "ctx_1", "message_id": "wx_s1", "chat_type": "private",
         "item_list": [{"type": 1, "text_item": {"text": f"/prompt {secret_marker}"}}]},
        # Leading space doesn't trigger analysis, but conservative classification MUST still redact last_text!
        {"from_user_id": "wx_u1", "context_token": "ctx_1", "message_id": "wx_s2", "chat_type": "private",
         "item_list": [{"type": 1, "text_item": {"text": f"  /prompt {secret_marker}"}}]},
        # Quoted / unknown origin containing cancel-replace must also redact!
        {"from_user_id": "wx_u1", "context_token": "ctx_1", "message_id": "wx_s3",
         "item_list": [{"type": 1, "text_item": {"text": f"取消当前分析，改为 {secret_marker}"}, "ref_msg": {"title": "q"}}]},
        # Non-text / unverifiable item cannot exclude sensitive content -> redact!
        {"from_user_id": "wx_u1", "context_token": "ctx_1", "message_id": "wx_s4", "chat_type": "private",
         "item_list": [{"type": 2, "image_item": {"url": "x"}}]},
    ]
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    notifications = {"wechat_clawbot_state_dir": str(state_dir)}
    wx_store = WechatClawbotStateStore(state_dir)
    for idx, ev in enumerate(sensitive_events):
        # First re-seed ordinary last_text so we prove every site overwrites old value!
        _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")
        assert wx_store.load_bindings()["bindings"]["primary"]["last_text"] == "old_ordinary_msg"
        if idx == 0:
            class _BindClient:
                def __init__(self, **_kw: Any) -> None:
                    pass

                def get_updates(self, **_kw: Any) -> dict[str, Any]:
                    return {"ret": 0, "get_updates_buf": "1", "msgs": [ev]}

            wechat_binding.bind_wechat_clawbot_target(
                base=tmp_path,
                name="primary",
                state_dir=str(state_dir),
                client_factory=_BindClient,
                bot_config_path=str(bot_cfg),
                setup_authorized=True,
            )
        elif idx == 1:
            wechat_binding.refresh_wechat_clawbot_bindings_from_message(
                base=tmp_path,
                message=ev,
                state_dir=str(state_dir),
            )
        elif idx == 2:
            wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
                base=tmp_path,
                target="primary",
                message=ev,
                notifications=notifications,
            )
        else:
            wechat_binding.refresh_wechat_clawbot_binding_from_reply(
                base=tmp_path,
                target="primary",
                message=ev,
                reply_status={"attempted": True, "ok": True, "reply_message_id": "rep_1"},
                notifications=notifications,
            )
        binding_row = wx_store.load_bindings()["bindings"]["primary"]
        assert binding_row["last_text"] == "", f"write site {idx} leaked last_text"
        assert secret_marker not in (state_dir / "bindings.json").read_text(encoding="utf-8")

    # channels/status.py reports last_text_present=False, last_text_length=0.
    sanitized_target = channel_status._wechat_clawbot_bindings_status(
        wx_store.load_bindings(), label="default"
    )["bindings"]["primary"]
    assert sanitized_target["last_text_present"] is False
    assert sanitized_target["last_text_length"] == 0

    # Linus #4: Cannot exclude sensitive + missing trusted native_text -> reject with ZERO persistence (no claim/control row, no NULL/forged digest).
    audit_db = tmp_path / "audit.sqlite3"

    no_native_req = _private_req(
        f"/prompt {secret_marker}",
        "m_no_native",
        audit_db=audit_db,
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        native_text=None,
    )
    no_native_out = handle_bot_request(no_native_req, allowed_senders="feishu:ou_1")
    assert no_native_out["ok"] is False
    assert no_native_out["error"]["code"] == "UNTRUSTED_SENSITIVE_ORIGIN"
    assert not audit_db.exists() or InboundAuditStore(audit_db).list_recent() == []

    # Unauthorized sensitive request: denied row uses redacted placeholder + 64-hex SHA-256, zero plaintext.
    unauth_out = handle_bot_request(
        _private_req(
            f"/prompt {secret_marker}",
            "m_unauth_sens",
            sender_id="ou_evil",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
    )
    assert unauth_out["ok"] is False and unauth_out["error"]["code"] == "PERMISSION_DENIED"

    # Authorized sensitive /prompt -> completed redacted row + SHA-256; zero bot_sessions created.
    auth_raw = f"/prompt {secret_marker}"
    auth_req = _private_req(
        auth_raw,
        "m_auth_sens",
        audit_db=audit_db,
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
    )
    first = handle_bot_request(auth_req, allowed_senders="feishu:ou_1")
    assert first["ok"] is True and first["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    # Same ID + different text rejected.
    diff_req = _private_req(
        f"/prompt DIFFERENT_{secret_marker}",
        "m_auth_sens",
        audit_db=audit_db,
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
    )
    diff_out = handle_bot_request(diff_req, allowed_senders="feishu:ou_1")
    assert diff_out["ok"] is False
    assert diff_out["error"]["code"] in {"PERMISSION_DENIED", "INBOUND_CONFLICT"}

    # Linus #5: Same ID + same text replay AFTER sender revocation MUST fail closed with PERMISSION_DENIED and never leak prior state!
    revoked_replay = handle_bot_request(auth_req, allowed_senders="feishu:ou_other_only")
    assert revoked_replay["ok"] is False
    assert revoked_replay["error"]["code"] == "PERMISSION_DENIED"
    assert PROMPT_NOT_OPEN_TEXT not in json.dumps(revoked_replay, ensure_ascii=False)
    assert not (revoked_replay.get("meta") or {}).get("idempotent_replay")

    # Verify SQLite DB has zero occurrences of secret_marker and valid 64-hex SHA-256 on all sensitive rows.
    db_bytes = audit_db.read_bytes()
    assert secret_marker.encode("utf-8") not in db_bytes
    rows = InboundAuditStore(audit_db).list_recent(limit=20)
    assert len(rows) == 2  # m_unauth_sens + m_auth_sens (m_no_native persisted ZERO rows!)
    for row in rows:
        assert row["raw_text"] == REDACTED_ANALYSIS_PROMPT
        assert row["raw_text_sha256"] == sha256_utf8(auth_raw)
    with sqlite3.connect(audit_db) as conn:
        has_sessions = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_sessions'"
        ).fetchone()
        if has_sessions:
            assert conn.execute("SELECT COUNT(*) FROM bot_sessions").fetchone()[0] == 0


def test_t18_linus_2_idle_workers_release_inbound_payload_references_without_further_traffic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    example_config_path: Path,
) -> None:
    # 1. Feishu WS worker releases payload dict reference while staying idle (zero subsequent messages).
    processed = threading.Event()
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(tmp_path / "feishu.sqlite3"),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_1",
        app_secret="sec_1",
    )

    class TrackablePayload(dict):
        pass

    payload_ref: weakref.ref[TrackablePayload] | None = None

    def fake_handler(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        del payload
        processed.set()
        return {"ok": True}

    monkeypatch.setattr(feishu_ws, "handle_feishu_ws_event", fake_handler)
    worker = feishu_ws._FeishuWsWorker(
        settings=settings,
        reply_fn=lambda **kw: {"code": 0, "data": {"message_id": "r1"}},
        reaction_fn=lambda **kw: {"code": 0},
        execute_tool_fn=None,
    )
    worker.start()
    try:
        # Keep a weakref to the inner dict placed in _FeishuBusinessJob.payload.
        inner = TrackablePayload({"text": "/prompt IDLE_GC_SECRET"})
        payload_ref = weakref.ref(inner)
        # Submit with trackable nested object (dict(payload) shallow-copies top-level, keeping `inner` inside).
        assert worker.submit({"header": {"event_id": "e1"}, "nested": inner}) == "accepted"
        del inner
        assert processed.wait(3)
        # Wait briefly while worker remains idle with ZERO subsequent messages.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            gc.collect()
            if payload_ref() is None:
                break
            time.sleep(0.02)
        assert payload_ref() is None, "idle Feishu WS worker retained reference to processed payload!"
    finally:
        worker.stop()

    # 2. WeChat poller releases message object references immediately after batch processing.
    state_dir = tmp_path / "wx-gc-state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(json.dumps({"bot_token": "tok"}), encoding="utf-8")
    wx_refs: list[weakref.ref[Any]] = []

    class TrackableMsg(dict):
        pass

    class OneShotClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def get_updates(self, **_kwargs: Any) -> dict[str, Any]:
            msg = TrackableMsg(
                {
                    "from_user_id": "wx_u1",
                    "context_token": "ctx_1",
                    "message_id": "wx_gc_1",
                    "chat_type": "private",
                    "item_list": [{"type": 1, "text_item": {"text": "/prompt WX_GC_SECRET"}}],
                }
            )
            wx_refs.append(weakref.ref(msg))
            return {"ret": 0, "get_updates_buf": "buf_1", "msgs": [msg]}

        def send_text_message(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ret": 0, "message_id": "wx_rep_1"}

    out = wechat_inbound.poll_wechat_clawbot_once(
        base=tmp_path,
        state_dir=str(state_dir),
        config_path=str(example_config_path),
        audit_db=str(tmp_path / "wx.sqlite3"),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
        reply_enabled=False,
        client_factory=OneShotClient,
    )
    assert out["data"]["processed_count"] == 1
    gc.collect()
    assert wx_refs and wx_refs[0]() is None, "WeChat poller retained reference to processed message!"


# ---------------------------------------------------------------------------
# T19 + Linus #3: Outbox digest conflict, backfill, auth identity, 1h TTL
# ---------------------------------------------------------------------------


def test_t19_linus_3_outbox_conflict_legacy_backfill_and_unknown_1h_ttl(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    db_path = tmp_path / "outbox.sqlite3"
    base_time = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)

    # 1. Seed a legacy pre-0b bot_reply_outbox schema WITHOUT payload_sha256 / payload_expires_at / reply_route.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE bot_reply_outbox (
                delivery_key TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                session_key TEXT,
                run_id TEXT,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT,
                replay_until TEXT,
                receipt_json TEXT NOT NULL DEFAULT '{}',
                authorization_json TEXT
            )
            """
        )
        t0 = base_time.isoformat()
        conn.executemany(
            """
            INSERT INTO bot_reply_outbox
            (delivery_key, channel, payload_json, status, next_attempt_at, created_at, updated_at, authorization_json)
            VALUES (?, 'feishu', ?, ?, ?, ?, ?, NULL)
            """,
            [
                ("legacy:recoverable", json.dumps({"text": "legacy-ok"}), "delivered", t0, t0, t0),
                ("legacy:scrubbed", "{}", "delivered", t0, t0, t0),
                ("legacy:corrupt", "{not-json", "delivered", t0, t0, t0),
            ],
        )

    store = BotHostStore(db_path)
    # Trigger schema migration + backfill BEFORE terminal scrubbing.
    rows_by_key = {row["delivery_key"]: row for row in store.list_replies(now=base_time.isoformat())}

    # Recoverable delivered row was backfilled BEFORE being scrubbed to '{}'.
    assert rows_by_key["legacy:recoverable"]["payload_json"] == "{}"
    assert rows_by_key["legacy:recoverable"]["payload_sha256"] == canonical_reply_payload_sha256({"text": "legacy-ok"})
    # Same payload matches idempotently; different payload fails with REPLY_PAYLOAD_CONFLICT!
    replay = store.enqueue_reply(delivery_key="legacy:recoverable", channel="feishu", payload={"text": "legacy-ok"})
    assert replay["enqueued_new"] is False and replay["status"] == "delivered"
    with pytest.raises(ReplyPayloadConflictError, match="REPLY_PAYLOAD_CONFLICT"):
        store.enqueue_reply(delivery_key="legacy:recoverable", channel="feishu", payload={"text": "tampered"})

    # Already-scrubbed and corrupt legacy rows keep payload_sha256=NULL and NEVER forge digest of '{}' or resend.
    for key in ("legacy:scrubbed", "legacy:corrupt"):
        assert rows_by_key[key]["payload_sha256"] is None
        with pytest.raises(ReplyPayloadConflictError, match="REPLY_PAYLOAD_CONFLICT"):
            store.enqueue_reply(delivery_key=key, channel="feishu", payload={})
        with pytest.raises(ReplyPayloadConflictError, match="REPLY_PAYLOAD_CONFLICT"):
            store.enqueue_reply(delivery_key=key, channel="feishu", payload={"text": "anything"})

    # 2. Payload digest NEVER substitutes for authorization identity, destination, channel, or binding generation!
    from src.application.bot.config_scope import reply_destination

    payload_1 = {"to_user_id": "wx_u1", "text": "hello deterministic"}
    auth_a = {
        "channel": "wechat",
        "sender_id": "wx_u1",
        "conversation_id": "wechat:wx_u1",
        "message_id": "m1",
        "scope": "us",
        "transport_identity": "state_a",
        "destination": reply_destination("wechat", payload_1),
        "binding_generation": "gen_1",
    }
    store.enqueue_reply(delivery_key="wx:auth_check", channel="wechat", payload=payload_1, authorization=auth_a)
    # Identical payload + identical auth -> idempotent ok.
    assert store.enqueue_reply(delivery_key="wx:auth_check", channel="wechat", payload=payload_1, authorization=auth_a)["enqueued_new"] is False
    # Mutable fallback_selected excluded from canonical digest.
    assert canonical_reply_payload_sha256({**payload_1, "fallback_selected": True}) == canonical_reply_payload_sha256(payload_1)

    # Same payload but mismatched sender / binding_generation / destination / missing auth / wrong channel -> REPLY_PAYLOAD_CONFLICT!
    for bad_kwargs in (
        {"channel": "feishu", "payload": payload_1, "authorization": auth_a},
        {"channel": "wechat", "payload": payload_1, "authorization": None},
        {"channel": "wechat", "payload": payload_1, "authorization": {**auth_a, "sender_id": "wx_u2"}},
        {"channel": "wechat", "payload": payload_1, "authorization": {**auth_a, "binding_generation": "gen_2"}},
        {"channel": "wechat", "payload": payload_1, "authorization": {**auth_a, "destination": {"to_user_id": "wx_u2"}}},
        {"channel": "wechat", "payload": payload_1, "authorization": auth_a, "reply_route": ANALYSIS_REPLY_ROUTE},
    ):
        with pytest.raises(ReplyPayloadConflictError, match="REPLY_PAYLOAD_CONFLICT"):
            store.enqueue_reply(delivery_key="wx:auth_check", **bad_kwargs)

    # 3. Analysis unknown-delivery immediate freeze + no fallback + 1h TTL anchored at original created_at (never extended).
    analysis_payload = {"message_id": "om_a1", "text": "ANALYSIS_SECRET_ANSWER_77"}
    analysis_digest = canonical_reply_payload_sha256(analysis_payload)
    store.enqueue_reply(
        delivery_key="feishu:analysis_1",
        channel="feishu",
        payload=analysis_payload,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    claimed = store.claim_reply(delivery_key="feishu:analysis_1")
    assert claimed is not None
    # Fallback is forbidden for analysis route.
    assert store.select_reply_fallback("feishu:analysis_1", attempt_count=claimed["attempt_count"]) is False
    # Unknown outcome freezes IMMEDIATELY to delivery_unknown (never retryable_failed).
    assert store.mark_reply_failed(
        "feishu:analysis_1",
        error="timeout",
        retryable=True,
        attempt_count=claimed["attempt_count"],
        delivery_unknown=True,
    )
    frozen = next(r for r in store.list_replies() if r["delivery_key"] == "feishu:analysis_1")
    assert frozen["status"] == "delivery_unknown"
    assert frozen["last_error"] == "delivery_outcome_unknown"
    assert frozen["payload_sha256"] == analysis_digest
    created_dt = datetime.fromisoformat(frozen["created_at"])
    original_expiry = frozen["payload_expires_at"]
    assert datetime.fromisoformat(original_expiry) <= created_dt + timedelta(seconds=UNKNOWN_DELIVERY_TTL_SECONDS)
    # Never retried even before TTL.
    assert store.claim_reply(delivery_key="feishu:analysis_1") is None

    # Simulating a status/updated_at touch 30 minutes later MUST NOT extend TTL.
    mid_time = (created_dt + timedelta(minutes=30)).isoformat()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET updated_at=? WHERE delivery_key='feishu:analysis_1'", (mid_time,))
    assert store.reply_payload("feishu:analysis_1", now=mid_time) == analysis_payload

    # At created_at + 1h (even with ZERO new inbound traffic), standalone purge + restart read refuse & scrub payload!
    expired_time = (created_dt + timedelta(seconds=UNKNOWN_DELIVERY_TTL_SECONDS + 1)).isoformat()
    restarted_store = BotHostStore(db_path)
    # Restart read immediately scrubs and refuses expired body.
    assert restarted_store.reply_payload("feishu:analysis_1", now=expired_time) == {}
    after = next(r for r in restarted_store.list_replies(now=expired_time) if r["delivery_key"] == "feishu:analysis_1")
    assert after["status"] == "delivery_unknown"
    assert after["last_error"] == "delivery_outcome_unknown"
    assert after["payload_json"] == "{}"
    assert after["payload_sha256"] == analysis_digest
    assert restarted_store.claim_reply(delivery_key="feishu:analysis_1", before=expired_time) is None
    assert "ANALYSIS_SECRET_ANSWER_77" not in json.dumps(after, ensure_ascii=False)

    # Also verify standalone purge_expired_replies works with zero traffic for a second expired row.
    store.enqueue_reply(delivery_key="wechat:analysis_2", channel="wechat", payload={"text": "WX_SEC_2"}, reply_route=ANALYSIS_REPLY_ROUTE)
    c2 = store.claim_reply(delivery_key="wechat:analysis_2")
    assert c2 is not None
    # Lease expiry on delivering analysis row freezes to delivery_unknown (never auto-retries).
    lease_expired_time = (datetime.fromisoformat(c2["updated_at"]) + timedelta(seconds=301)).isoformat()
    assert store.claim_reply(delivery_key="wechat:analysis_2", before=lease_expired_time) is None
    r2 = next(r for r in store.list_replies(now=lease_expired_time) if r["delivery_key"] == "wechat:analysis_2")
    assert r2["status"] == "delivery_unknown"
    c2_expired = (datetime.fromisoformat(r2["created_at"]) + timedelta(seconds=UNKNOWN_DELIVERY_TTL_SECONDS + 1)).isoformat()
    assert store.purge_expired_replies(now=c2_expired) >= 1
    r2_after = next(r for r in store.list_replies(now=c2_expired) if r["delivery_key"] == "wechat:analysis_2")
    assert r2_after["payload_json"] == "{}" and r2_after["status"] == "delivery_unknown" and r2_after["payload_sha256"]


# ---------------------------------------------------------------------------
# Linus 0c cross-module import compatibility
# ---------------------------------------------------------------------------


def test_linus_0c_group_query_bot_cross_module_imports_remain_compatible() -> None:
    from src.application.bot.model_config import ModelSettings
    from src.application.bot.runtime import request_model, token_estimate

    assert callable(request_model)
    assert callable(token_estimate)
    assert hasattr(ModelSettings, "from_config")

    # Verify the independent 0c plugin modules still import cleanly when mounted.
    spec = importlib.util.find_spec("om_group_query_bot")
    if spec is not None:
        agent_mod = importlib.import_module("om_group_query_bot.agent")
        config_mod = importlib.import_module("om_group_query_bot.config")
        assert agent_mod.request_model is request_model
        assert agent_mod.token_estimate is token_estimate
        assert config_mod.ModelSettings is ModelSettings


# ---------------------------------------------------------------------------
# Stage 0b r1 independent review adversarial regressions (Findings 01-16)
# ---------------------------------------------------------------------------


def test_r1_01_retired_model_preview_blocks_bare_confirm_and_cancel_auto_select(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.application.bot.control.permission_response import parse_permission_response

    audit_db = tmp_path / "r1_01.sqlite3"
    op_store = InboundOperationStore(audit_db)
    conv_a = "feishu:oc_p2p_1:ou_1"
    conv_b = "feishu:oc_p2p_2:ou_1"
    model_payload = {"target_model": "deepseek-default"}
    upgrade_payload = {"target_version": "4.6.103"}

    # 1. Mixed unexpired model_use + upgrade_now in same conversation -> bare confirm/cancel MUST require clarification.
    op_store.save_preview(
        operation_id="in_model_active",
        command_id="cmd_model_1",
        channel="feishu",
        sender_id="ou_1",
        conversation_id=conv_a,
        operation_type="model_use",
        payload_hash=hash_operation_payload(model_payload),
        payload=model_payload,
        preview={"summary": "old model"},
        ttl_seconds=3600,
    )
    op_store.save_preview(
        operation_id="in_upgrade_active",
        command_id="cmd_upg_1",
        channel="feishu",
        sender_id="ou_1",
        conversation_id=conv_a,
        operation_type="upgrade_now",
        payload_hash=hash_operation_payload(upgrade_payload),
        payload=upgrade_payload,
        preview={"summary": "upgrade"},
        ttl_seconds=3600,
    )
    req_a = _private_req("确认执行", "m_01_bare", audit_db=audit_db, conversation_id=conv_a, config_path=str(example_config_path))
    for bare in ("确认执行", "确认", "confirm", "取消", "cancel"):
        with pytest.raises(AgentToolError) as exc_info:
            parse_permission_response(bare, request=req_a, store=op_store)
        assert exc_info.value.code == "NEEDS_CLARIFICATION", bare

    # Typed or explicit ID confirmation for upgrade still works.
    typed = parse_permission_response("确认升级", request=req_a, store=op_store)
    assert typed is not None and typed.intent_name == "upgrade_confirm"
    assert typed.arguments["operation_id"] == "in_upgrade_active"
    by_id = parse_permission_response("确认 in_upgrade_active", request=req_a, store=op_store)
    assert by_id is not None and by_id.intent_name == "upgrade_confirm"

    # 2. Cross-conversation model_use does NOT block bare confirm in conv_b.
    op_store.save_preview(
        operation_id="in_upgrade_conv_b",
        command_id="cmd_upg_b",
        channel="feishu",
        sender_id="ou_1",
        conversation_id=conv_b,
        operation_type="upgrade_now",
        payload_hash=hash_operation_payload(upgrade_payload),
        payload=upgrade_payload,
        preview={"summary": "upgrade b"},
        ttl_seconds=3600,
    )
    req_b = _private_req("确认执行", "m_01_conv_b", audit_db=audit_db, conversation_id=conv_b, config_path=str(example_config_path))
    conv_b_cmd = parse_permission_response("确认执行", request=req_b, store=op_store)
    assert conv_b_cmd is not None and conv_b_cmd.intent_name == "upgrade_confirm"
    assert conv_b_cmd.arguments["operation_id"] == "in_upgrade_conv_b"

    # 3. Expired model_use does NOT block bare confirm in conv_a.
    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute("UPDATE inbound_pending_operations SET expires_at = ? WHERE operation_id = 'in_model_active'", (expired_at,))
    after_exp = parse_permission_response("确认执行", request=req_a, store=op_store)
    assert after_exp is not None and after_exp.intent_name == "upgrade_confirm"

    # 4. Only unexpired model_use -> bare confirm/cancel fails closed with UNSUPPORTED_OPERATION.
    conv_c = "feishu:oc_p2p_3:ou_1"
    op_store.save_preview(
        operation_id="in_model_only",
        command_id="cmd_model_only",
        channel="feishu",
        sender_id="ou_1",
        conversation_id=conv_c,
        operation_type="model_use",
        payload_hash=hash_operation_payload(model_payload),
        payload=model_payload,
        preview={"summary": "only model"},
        ttl_seconds=3600,
    )
    req_c = _private_req("确认执行", "m_01_only", audit_db=audit_db, conversation_id=conv_c, config_path=str(example_config_path))
    for bare in ("确认执行", "取消"):
        with pytest.raises(AgentToolError) as exc_info:
            parse_permission_response(bare, request=req_c, store=op_store)
        assert exc_info.value.code == "UNSUPPORTED_OPERATION", bare
    assert op_store.get("in_model_only")["status"] == "previewed"


def test_r1_02_wechat_binding_generation_blocks_unbind_rebind_and_group_drift(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    audit_db = tmp_path / "r1_02.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")
    wx_store = WechatClawbotStateStore(state_dir)

    packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r1_02_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "随便聊聊"}}],
    }
    req1 = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    assert req1.chat_kind == "private" and req1.origin == "direct_text"
    out1 = handle_bot_request(req1, allowed_senders="wechat:wx_u1")
    assert out1["ok"] is True and out1["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT

    # Normal context refresh preserves binding_generation -> replay STILL works.
    wechat_binding.refresh_wechat_clawbot_bindings_from_message(
        base=tmp_path,
        message={**packet, "context_token": "ctx_refreshed", "message_id": "wx_refresh_1"},
        state_dir=str(state_dir),
    )
    req_refreshed = wechat_inbound.wechat_clawbot_message_to_bot_request(
        {**packet, "context_token": "ctx_refreshed"},
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    out_refreshed = handle_bot_request(req_refreshed, allowed_senders="wechat:wx_u1")
    assert out_refreshed["ok"] is True and out_refreshed["meta"]["idempotent_replay"] is True

    # Source changes to group -> replay MUST be rejected.
    req_group = wechat_inbound.wechat_clawbot_message_to_bot_request(
        {**packet, "chat_type": "group"},
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    out_group = handle_bot_request(req_group, allowed_senders="wechat:wx_u1")
    assert out_group["ok"] is False and out_group["error"]["code"] == "CHANNEL_NOT_READY"

    # Enqueue real authorization into outbox while bound.
    auth = resolve_replay_authorization(req1)
    assert auth.get("binding_generation")
    host = BotHostStore(audit_db)
    host.enqueue_reply(
        delivery_key="wechat:r1_02_outbox",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "hello"},
        authorization=auth,
    )

    # Unbind (clear bindings.json): replay MUST reject AND outbox retry MUST NOT send.
    wx_store.save_bindings({"bindings": {}, "updated_at_utc": "2026-12-18T00:00:00+00:00"})
    req_unbound = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    assert req_unbound.chat_kind == "unknown"
    out_unbound = handle_bot_request(req_unbound, allowed_senders="wechat:wx_u1")
    assert out_unbound["ok"] is False and out_unbound["error"]["code"] == "CHANNEL_NOT_READY"
    assert UNKNOWN_PRIVATE_HELP_TEXT not in json.dumps(out_unbound, ensure_ascii=False)

    sends: list[dict[str, Any]] = []

    class _FakeClient:
        def send_text_message(self, **kwargs: Any) -> dict[str, Any]:
            sends.append(kwargs)
            return {"ret": 0, "message_id": "sent_1"}

    retry_unbound = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_FakeClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert retry_unbound["reason"] == "authorization_blocked"
    assert sends == []

    # Rebind back to SAME user in SAME directory via bind_wechat_clawbot_target -> new generation still blocks old outbox & replay!
    class _RebindClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "2", "msgs": [packet]}

    wechat_binding.bind_wechat_clawbot_target(
        base=tmp_path,
        name="primary",
        state_dir=str(state_dir),
        client_factory=_RebindClient,
        bot_config_path=str(bot_cfg),
        setup_authorized=True,
    )
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00'")
    retry_rebound = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_FakeClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert retry_rebound["reason"] == "authorization_blocked"
    assert sends == []
    req_rebound = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    out_rebound = handle_bot_request(req_rebound, allowed_senders="wechat:wx_u1")
    assert out_rebound["ok"] is False and out_rebound["error"]["code"] == "CHANNEL_NOT_READY"


def test_r1_03_pre_cancel_subrow_blocks_same_id_text_or_sender_swap(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_03.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    orig_payload = _feishu_p2p_payload(text="取消当前分析，改为 /prompt A", message_id="om_swap_1")
    pre = feishu_inbound.prepare_feishu_analysis_control(
        orig_payload,
        allowed_senders="feishu:ou_1",
        config_key=None,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        received_monotonic=time.monotonic(),
        bot_config_path=str(bot_cfg),
    )
    assert pre is not None and pre["status"] == "no_active_run"

    # Simulate queue-full before main claim, then same message_id swapped to /help -> MUST fail closed with zero main row!
    swapped_help = _feishu_p2p_payload(text="/help", message_id="om_swap_1")
    out_help = feishu_inbound.handle_feishu_payload(
        swapped_help,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1,feishu:ou_2",
    )
    assert out_help["ok"] is False and out_help["error"]["code"] == "PERMISSION_DENIED"

    # Different sender with same message_id -> MUST also fail closed with zero main row!
    swapped_sender = _feishu_p2p_payload(text="取消当前分析，改为 /prompt A", sender="ou_2", message_id="om_swap_1")
    out_sender = feishu_inbound.handle_feishu_payload(
        swapped_sender,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1,feishu:ou_2",
    )
    assert out_sender["ok"] is False and out_sender["error"]["code"] == "PERMISSION_DENIED"

    with closing(sqlite3.connect(audit_db)) as conn:
        main_rows = conn.execute("SELECT * FROM inbound_command_audit WHERE channel='feishu' AND message_id='om_swap_1'").fetchall()
    assert main_rows == []

    # Legitimate redelivery of the exact same message still succeeds once!
    legit = feishu_inbound.handle_feishu_payload(
        orig_payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
    )
    assert legit["ok"] is True and legit["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT


def test_r1_04_conservative_classification_before_at_strip_and_prompt_outer_semantics(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.application.analysis_routing import classify_sensitive_text

    assert classify_sensitive_text("/prompt 取消分析") == "analysis_prompt"
    assert classify_sensitive_text("<at>/prompt SECRET_04</at>") == "analysis_prompt"
    assert classify_sensitive_text("<at>取消分析</at>") == "analysis_control"

    audit_db = tmp_path / "r1_04.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    wx_at_secret = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_at_04",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "<at>/prompt SECRET_WX_04</at>"}}],
    }
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        wx_at_secret,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    wx_out = handle_bot_request(wx_req, allowed_senders="wechat:wx_u1")
    assert wx_out["data"]["response_text"] == ""
    assert b"SECRET_WX_04" not in audit_db.read_bytes()

    # Feishu `<at>/prompt SECRET_FS_04</at> /help` MUST NOT execute /help and MUST NOT persist plaintext.
    fs_at_help = _feishu_p2p_payload(text="<at>/prompt SECRET_FS_04</at> /help", message_id="om_at_04")
    fs_out = feishu_inbound.handle_feishu_payload(
        fs_at_help,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
    )
    assert fs_out["ok"] is True
    assert fs_out["data"]["response_text"] == ""
    assert b"SECRET_FS_04" not in audit_db.read_bytes()


def test_r1_05_cancel_replace_deterministic_query_never_persists_answer_in_audit(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_05.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    sentinel = "ANSWER_SENTINEL_R1_05"

    out = handle_bot_request(
        _private_req(
            "取消当前分析，改为 /status",
            "om_r1_05",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
        execute_tool_fn=lambda name, _payload: build_response(
            tool_name=name,
            ok=True,
            data={"marker": sentinel, "response_text": f"Status {sentinel}"},
        ),
    )
    assert out["ok"] is True
    assert sentinel in out["data"]["response_text"]
    assert sentinel.encode("utf-8") not in audit_db.read_bytes()
    with closing(sqlite3.connect(audit_db)) as conn:
        rows = conn.execute("SELECT raw_text, response_json, control_json, tool_payload_json FROM inbound_command_audit").fetchall()
    assert len(rows) == 2
    for raw_text, resp_json, ctrl_json, payload_json in rows:
        assert raw_text == REDACTED_ANALYSIS_CONTROL
        assert sentinel not in (resp_json or "")
        assert sentinel not in (ctrl_json or "")
        assert sentinel not in (payload_json or "")


def test_r1_06_wechat_nested_history_conflicting_flags_and_mixed_text_rejected(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_06.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    # 1. Nested history MUST NOT be extracted by extract_messages.
    nested_history = {
        "ret": 0,
        "history": {
            "messages": [
                {
                    "from_user_id": "wx_u1",
                    "context_token": "ctx_1",
                    "message_id": "wx_hist_1",
                    "chat_type": "private",
                    "item_list": [{"type": 1, "text_item": {"text": "/prompt HIST_SECRET"}}],
                }
            ]
        },
    }
    assert wechat_message.extract_messages(nested_history) == []

    # 2. Conflicting private/group flags -> chat_kind == "unknown".
    conflict_msg = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_conf_1",
        "chat_type": "private",
        "session_type": "group",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt X"}}],
    }
    assert wechat_message.wechat_message_provenance(conflict_msg).chat_kind == "unknown"

    # 3. Mixed top-level text + item_list (both directions) -> origin="other", native_text=None, zero SQL persistence.
    for msg_id, mixed in (
        (
            "wx_mix_a",
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_mix_a",
                "chat_type": "private",
                "text": "/help",
                "item_list": [{"type": 1, "text_item": {"text": "/prompt MIX_SECRET_A"}}],
            },
        ),
        (
            "wx_mix_b",
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_mix_b",
                "chat_type": "private",
                "text": "/prompt MIX_SECRET_B",
                "item_list": [{"type": 1, "text_item": {"text": "ordinary"}}],
            },
        ),
    ):
        req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            mixed,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            state_dir=str(state_dir),
        )
        assert req.origin == "other" and req.native_text is None, msg_id
        assert req.payload_sensitivity == "analysis_prompt", msg_id
        res = handle_bot_request(req, allowed_senders="wechat:wx_u1")
        assert res["ok"] is False and res["error"]["code"] == "UNTRUSTED_SENSITIVE_ORIGIN", msg_id
    assert not audit_db.exists() or InboundAuditStore(audit_db).list_recent() == []


def test_r1_07_unverifiable_nan_and_corrupt_legacy_outbox_quarantined_without_blocking(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot.config_scope import freeze_reply_authorization

    # Pin host_store clock to 23:59:59 after t_old so <24h corrupt rows are quarantined
    # for integrity while a >=24h row exercises the 24h expiry boundary deterministically.
    monkeypatch.setattr("src.application.bot.host_store.utc_now_iso", lambda: "2026-12-17T23:59:59+00:00")

    audit_db = tmp_path / "r1_07.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    host = BotHostStore(audit_db)
    req_wx = BotInboundRequest(
        text="/status",
        sender_id="wx_u1",
        channel="wechat",
        message_id="m_wx_ok",
        conversation_id="wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        reply_context={"reply_sender_identity": str(state_dir.resolve()), "state_dir": str(state_dir)},
    )
    auth_wx = resolve_replay_authorization(req_wx)
    good_payload = {"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "healthy"}
    host.enqueue_reply(delivery_key="wechat:good", channel="wechat", payload=good_payload, authorization=auth_wx)

    # Seed <24h NaN/corrupt legacy pending rows and an exact 24h expired row ahead of the healthy row.
    nan_payload = '{"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": null, "text": "bad", "score": NaN}'
    frozen_nan_auth = freeze_reply_authorization(auth_wx, channel="wechat", payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None})
    t_old = "2026-12-17T00:00:00+00:00"
    t_expired = "2026-12-16T23:59:59+00:00"
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            """
            INSERT INTO bot_reply_outbox
            (delivery_key, channel, payload_json, payload_sha256, status, attempt_count, next_attempt_at, created_at, updated_at, authorization_json)
            VALUES ('wechat:expired_corrupt_row', 'wechat', '{broken', NULL, 'pending', 0, ?, ?, ?, ?)
            """,
            (t_expired, t_expired, t_expired, json.dumps(frozen_nan_auth, sort_keys=True)),
        )
        conn.execute(
            """
            INSERT INTO bot_reply_outbox
            (delivery_key, channel, payload_json, payload_sha256, status, attempt_count, next_attempt_at, created_at, updated_at, authorization_json)
            VALUES ('wechat:nan_row', 'wechat', ?, NULL, 'pending', 0, ?, ?, ?, ?)
            """,
            (nan_payload, t_old, t_old, t_old, json.dumps(frozen_nan_auth, sort_keys=True)),
        )
        conn.execute(
            """
            INSERT INTO bot_reply_outbox
            (delivery_key, channel, payload_json, payload_sha256, status, attempt_count, next_attempt_at, created_at, updated_at, authorization_json)
            VALUES ('wechat:corrupt_row', 'wechat', '{broken', NULL, 'pending', 0, ?, ?, ?, ?)
            """,
            (t_old, t_old, t_old, json.dumps(frozen_nan_auth, sort_keys=True)),
        )
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2026-12-17T00:00:01+00:00' WHERE delivery_key='wechat:good'")

    sends: list[dict[str, Any]] = []

    class _Client:
        def send_text_message(self, **kwargs: Any) -> dict[str, Any]:
            sends.append(kwargs)
            return {"ret": 0, "message_id": "ok_1"}

    res = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_Client(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert res["ok"] is True and res["delivery_key"] == "wechat:good"
    assert len(sends) == 1 and sends[0]["text"] == "healthy"
    by_key = {row["delivery_key"]: row for row in host.list_replies()}
    assert by_key["wechat:expired_corrupt_row"]["status"] == "expired"
    assert by_key["wechat:expired_corrupt_row"]["payload_json"] == "{}"
    assert by_key["wechat:expired_corrupt_row"]["payload_sha256"] is None
    for bad_key in ("wechat:nan_row", "wechat:corrupt_row"):
        assert by_key[bad_key]["status"] == "terminal_failed"
        assert by_key[bad_key]["payload_json"] == "{}"
        assert by_key[bad_key]["payload_sha256"] is None
        assert by_key[bad_key]["last_error"] == "reply_payload_integrity_failed"


def test_r1_08_analysis_revocation_scrubs_immediately_and_blocks_later_reclaim(
    tmp_path: Path,
) -> None:
    audit_db = tmp_path / "r1_08.sqlite3"
    host = BotHostStore(audit_db)
    payload = {"to_user_id": "wx_u1", "text": "SENSITIVE_ANALYSIS_BODY_08"}
    digest = canonical_reply_payload_sha256(payload)
    host.enqueue_reply(
        delivery_key="wechat:an_08",
        channel="wechat",
        payload=payload,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    # Confirmed revocation during claim -> immediately terminal_failed + scrubbed, never reclaimable 35s later!
    blocked = host.claim_reply(delivery_key="wechat:an_08", authorize=lambda _row: False)
    assert blocked is not None and blocked.get("authorization_revoked") is True
    row = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:an_08")
    assert row["status"] == "terminal_failed"
    assert row["payload_json"] == "{}"
    assert row["payload_sha256"] == digest
    assert row["last_error"] == "authorization_revoked"
    assert "SENSITIVE_ANALYSIS_BODY_08" not in json.dumps(row, ensure_ascii=False)
    later = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    assert host.claim_reply(delivery_key="wechat:an_08", before=later, authorize=lambda _row: True) is None

    # Temporary unavailability ("temporary_unavailable") defers without scrubbing.
    host.enqueue_reply(
        delivery_key="wechat:an_08_temp",
        channel="wechat",
        payload=payload,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    temp = host.claim_reply(delivery_key="wechat:an_08_temp", authorize=lambda _row: "temporary_unavailable")
    assert temp is not None and temp.get("authorization_blocked") is True
    temp_row = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:an_08_temp")
    assert temp_row["status"] == "pending" and temp_row["payload_json"] != "{}"


def test_r1_09_expired_outbox_scrubbed_when_reply_disabled_and_before_duplicate_enqueue(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_09.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    host = BotHostStore(audit_db)
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    # 1. Duplicate enqueue on an already-initialized DB MUST scrub before returning existing row.
    payload1 = {"to_user_id": "wx_u1", "text": "EXPIRED_BODY_09A"}
    host.enqueue_reply(delivery_key="wechat:exp_09a", channel="wechat", payload=payload1, reply_route=ANALYSIS_REPLY_ROUTE)
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET status='delivery_unknown', created_at=?, payload_expires_at=? WHERE delivery_key='wechat:exp_09a'",
            (old_ts, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
        )
    dup = host.enqueue_reply(delivery_key="wechat:exp_09a", channel="wechat", payload=payload1, reply_route=ANALYSIS_REPLY_ROUTE)
    assert dup["enqueued_new"] is False
    assert dup["payload_json"] == "{}"
    assert "EXPIRED_BODY_09A" not in json.dumps(dup, ensure_ascii=False)

    # 2. Recovery with reply_enabled=False MUST still purge expired rows on an existing DB.
    payload2 = {"to_user_id": "wx_u1", "text": "EXPIRED_BODY_09B"}
    host.enqueue_reply(delivery_key="wechat:exp_09b", channel="wechat", payload=payload2, reply_route=ANALYSIS_REPLY_ROUTE)
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET status='delivery_unknown', created_at=?, payload_expires_at=? WHERE delivery_key='wechat:exp_09b'",
            (old_ts, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
        )
    res_wx = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=type("C", (), {})(),  # type: ignore[arg-type]
        reply_enabled=False,
        bot_config_path=str(bot_cfg),
    )
    assert res_wx["reason"] == "reply_disabled"
    with closing(sqlite3.connect(audit_db)) as conn:
        raw_payload = conn.execute("SELECT payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:exp_09b'").fetchone()[0]
    assert raw_payload == "{}"


def test_r1_10_sensitive_replay_blocks_reenqueue_and_retired_model_preview_readonly(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_10.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_10",
        app_secret="sec_10",
    )

    # 1. Sensitive /prompt completes audit (simulate crash before outbox enqueue), then replays via _maybe_reply -> 0 sends!
    payload = _feishu_p2p_payload(text="/prompt 看看风险", message_id="om_r1_10_p")
    first = feishu_inbound.handle_feishu_payload(
        payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_10"},
    )
    assert first["ok"] is True and first["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT
    replay = feishu_inbound.handle_feishu_payload(
        payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_10"},
    )
    assert replay["data"]["response_text"] == ""
    sends: list[dict[str, Any]] = []
    reply_res = feishu_ws._maybe_reply(
        inbound=replay,
        settings=settings,
        reply_fn=lambda **kw: sends.append(kw) or {"code": 0, "data": {"message_id": "r"}},
    )
    assert reply_res["attempted"] is False and sends == []

    # 2. Historical completed model_use audit row replayed -> read-only UNSUPPORTED_OPERATION, 0 sends!
    model_req = _private_req(
        "/model use deepseek-default",
        "om_r1_10_hist_model",
        audit_db=audit_db,
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
    )
    model_req_with_ctx = replace(model_req, reply_context={"reply_sender_identity": "app_10"})
    auth = resolve_replay_authorization(model_req_with_ctx)
    audit_store = InboundAuditStore(audit_db)
    audit_store.record_result(
        {
            "command_id": "in_hist_model_cmd",
            "channel": "feishu",
            "sender_id": "ou_1",
            "conversation_id": "feishu:oc_p2p_1:ou_1",
            "message_id": "om_r1_10_hist_model",
            "raw_text": "/model use deepseek-default",
            "intent_name": "model_use",
            "tool_name": "inbound.model",
            "decision": "preview",
            "result_ok": True,
            "response": {
                "schema_version": "1.0",
                "tool_name": "inbound.model",
                "ok": True,
                "data": {
                    "command_id": "in_hist_model_cmd",
                    "operation_type": "model_use",
                    "response_text": "请回复 /confirm model op_old 确认切换",
                },
                "meta": {},
            },
            "replay_authorization": auth,
        }
    )
    hist_replay = handle_bot_request(model_req_with_ctx, allowed_senders="feishu:ou_1")
    assert hist_replay["ok"] is False and hist_replay["error"]["code"] == "UNSUPPORTED_OPERATION"
    assert "/confirm model" not in json.dumps(hist_replay, ensure_ascii=False)

    # 3. Historical outbox row linked to model_use is quarantined on recovery, 0 sends!
    host = BotHostStore(audit_db)
    host.enqueue_reply(
        delivery_key="feishu:in_hist_model_cmd",
        channel="feishu",
        payload={"message_id": "om_r1_10_hist_model", "text": "请回复 /confirm model op_old"},
        authorization=auth,
    )
    rec = feishu_ws._retry_pending_feishu_reply(
        settings=settings,
        reply_fn=lambda **kw: sends.append(kw) or {"code": 0, "data": {"message_id": "r"}},
    )
    assert rec["attempted"] is False and sends == []
    outbox_row = next(r for r in host.list_replies() if r["delivery_key"] == "feishu:in_hist_model_cmd")
    assert outbox_row["status"] == "terminal_failed"
    assert outbox_row["last_error"] == "retired_model_preview_blocked"


def test_r1_11_analysis_lease_loss_across_ttl_restart_preserves_delivery_unknown(
    tmp_path: Path,
) -> None:
    from src.application.bot import host_store as host_store_mod

    audit_db = tmp_path / "r1_11.sqlite3"
    host = BotHostStore(audit_db)
    payload = {"message_id": "om_11", "text": "ANALYSIS_LEASE_TTL_11"}
    digest = canonical_reply_payload_sha256(payload)
    host.enqueue_reply(
        delivery_key="feishu:an_11",
        channel="feishu",
        payload=payload,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    claimed = host.claim_reply(delivery_key="feishu:an_11")
    assert claimed is not None and claimed["status"] == "delivering"

    # Simulate direct 2-hour outage without visiting the 5-minute mark, plus full schema cache reset.
    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, updated_at=?, payload_expires_at=? WHERE delivery_key='feishu:an_11'",
            (two_hours_ago, two_hours_ago, one_hour_ago),
        )
    host_store_mod._schema_versions.clear()

    restarted = BotHostStore(audit_db)
    assert restarted.claim_reply(delivery_key="feishu:an_11") is None
    row = next(r for r in restarted.list_replies() if r["delivery_key"] == "feishu:an_11")
    assert row["status"] == "delivery_unknown"
    assert row["last_error"] == "delivery_outcome_unknown"
    assert row["payload_json"] == "{}"
    assert row["payload_sha256"] == digest


def test_r1_12_cancel_empty_db_not_not_ready_and_multigen_records_full_set(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    # 1. Brand new DB with NO bot_runs table: cancel-replace proceeds (no_active_run, NOT not_ready!).
    fresh_db = tmp_path / "r1_12_fresh.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    out = handle_bot_request(
        _private_req(
            "取消当前分析，改为 /prompt X",
            "om_r1_12_fresh",
            audit_db=fresh_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
    )
    assert out["ok"] is True and out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    # 2. Multi-generation active runs: cancels ALL matching runs and records the complete set.
    multi_db = tmp_path / "r1_12_multi.sqlite3"
    host = BotHostStore(multi_db)
    _, cfg_path, authority = channel_facade.resolve_trusted_config_scope(config_key=None, config_path=str(example_config_path))
    from src.application.bot.service import prepare_contract

    contract = prepare_contract(BotRequest(request_id="r_m", source_entry="channel:feishu", user_message="old", explicit_scope=BotScope(config_path=cfg_path)))
    contract.input.update(
        {
            "authenticated_channel": "feishu",
            "authenticated_sender_id": "ou_1",
            "authenticated_conversation_id": "feishu:oc_p2p_1:ou_1",
            "authority_scope": authority,
            "config_path": cfg_path,
        }
    )
    session = channel_facade._channel_session_key(
        channel="feishu", sender_id="ou_1", conversation_id="feishu:oc_p2p_1:ou_1", authority_scope=authority
    )
    host.start_run("run_gen_a", contract=contract, session_key=session + ":a")
    host.start_run("run_gen_b", contract=contract, session_key=session + ":b")

    cancel_out = handle_bot_request(
        _private_req(
            "取消分析",
            "om_r1_12_multi",
            audit_db=multi_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
    )
    assert cancel_out["ok"] is True
    ac = cancel_out["data"]["analysis_control"]
    assert ac["status"] == "cancelled"
    assert set(ac["target_run_ids"]) == {"run_gen_a", "run_gen_b"}
    assert set(ac["cancelled_run_ids"]) == {"run_gen_a", "run_gen_b"}
    assert host.is_cancel_requested("run_gen_a") and host.is_cancel_requested("run_gen_b")


def test_r1_13_feishu_strict_native_fields_reject_malformed_id_mentions_and_chat_type(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_13.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # Non-string object message_id -> NOT direct_text, NEVER gets Q3 help.
    bad_id = _feishu_p2p_payload(text="hello", message_id="placeholder")
    bad_id["event"]["message"]["message_id"] = {"nested": "id"}
    req_bad_id = feishu_inbound.feishu_payload_to_inbound_request(bad_id, audit_db=str(audit_db))
    assert req_bad_id.native_message_id is None
    assert req_bad_id.origin == "unknown"
    out_bad_id = handle_bot_request(
        replace(req_bad_id, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert out_bad_id["data"]["response_text"] == ""

    # Non-empty dict mentions -> origin == "other".
    dict_mentions = _feishu_p2p_payload(text="/prompt hi", message_id="om_dict_m", extra_message={"mentions": {"k": "v"}})
    req_dict_m = feishu_inbound.feishu_payload_to_inbound_request(dict_mentions, audit_db=str(audit_db))
    assert req_dict_m.origin == "other"

    # Padded / uppercase chat_type -> chat_kind == "unknown" (verbatim "p2p" required).
    for bad_ct in (" P2P ", "P2P", {"type": "p2p"}):
        p = _feishu_p2p_payload(text="/prompt hi", message_id="om_ct")
        p["event"]["message"]["chat_type"] = bad_ct
        req_ct = feishu_inbound.feishu_payload_to_inbound_request(p, audit_db=str(audit_db))
        assert req_ct.chat_kind == "unknown", bad_ct


def test_r1_14_unknown_slash_command_uses_q3_private_and_silent_group(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r1_14.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    for cmd in ("/what", "/zz_unknown"):
        priv = handle_bot_request(
            _private_req(cmd, f"m_priv_{cmd}", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
            allowed_senders="feishu:ou_1",
        )
        assert priv["ok"] is True
        assert priv["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, cmd

        grp = handle_bot_request(
            _private_req(
                cmd,
                f"m_grp_{cmd}",
                audit_db=audit_db,
                config_path=str(example_config_path),
                bot_config_path=str(bot_cfg),
                chat_kind="group",
            ),
            allowed_senders="feishu:ou_1",
        )
        assert grp["ok"] is True
        assert grp["data"]["response_text"] == "", cmd

    # Known command argument errors & retired /model keep their dedicated errors.
    bad_args = handle_bot_request(
        _private_req("/status unexpected_arg", "m_bad_args", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert bad_args["ok"] is False and bad_args["error"]["code"] in {"INPUT_ERROR", "NEEDS_CLARIFICATION"}
    retired_model = handle_bot_request(
        _private_req("/model", "m_retired_model_14", audit_db=audit_db, config_path=str(example_config_path), bot_config_path=str(bot_cfg)),
        allowed_senders="feishu:ou_1",
    )
    assert retired_model["ok"] is False and retired_model["error"]["code"] == "UNSUPPORTED_OPERATION"


def test_r1_16_cli_help_and_diagnostics_reflect_disabled_legacy_entries(
    tmp_path: Path,
) -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="om")
    sub = parser.add_subparsers(dest="cmd", required=True)
    bot_parser = bot_ops.add_bot_commands(sub)
    bot_help = bot_parser.format_help()
    assert "[retired]" in bot_help
    sub_actions = next(a for a in bot_parser._actions if isinstance(a, argparse._SubParsersAction))
    run_help = sub_actions.choices["run"].format_help()
    eval_help = sub_actions.choices["eval"].format_help()
    assert "sends model-visible" not in run_help
    assert "sends fixture facts to provider" not in eval_help
    assert "disabled" in run_help and "disabled" in eval_help

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    diag = check_bot_llm(repo_root=tmp_path, config_path=bot_cfg, live=True)
    live_probe = {c["name"]: c for c in diag["checks"]}["live_probe"]
    assert live_probe["status"] == "skipped"
    assert live_probe["value"]["bot_runtime"] is False
    assert live_probe["value"]["live_disabled"] is True
    assert live_probe["value"]["probe_count"] == 0
    assert "end-to-end model probe" not in live_probe["message"]


# ---------------------------------------------------------------------------
# Stage 0b R2 Deep-Review Adversarial Regression Tests (R2-01 through R2-08)
# ---------------------------------------------------------------------------


def test_r2_01_wechat_adapt_then_rebind_and_unbind_block_claim_and_send(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    audit_db = tmp_path / "r2_01.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_old")
    wx_store = WechatClawbotStateStore(state_dir)

    packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_old",
        "message_id": "wx_r2_01_rebind",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查一下风险"}}],
    }
    # 1. Adapt while old binding is active, then rebind (same dir, same name, same user) BEFORE handle_bot_turn.
    stale_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    assert stale_req.chat_kind == "private" and stale_req.origin == "direct_text"
    assert stale_req.reply_context and stale_req.reply_context.get("binding_generation")

    rebound_bindings = wx_store.load_bindings()
    rebound_bindings["bindings"]["primary"]["binding_generation"] = "bg_rebound_new"
    rebound_bindings["bindings"]["primary"]["context_token"] = "ctx_new"
    wx_store.save_bindings(rebound_bindings)

    sends: list[dict[str, Any]] = []

    class _FakeClient:
        def send_text_message(self, **kwargs: Any) -> dict[str, Any]:
            sends.append(kwargs)
            return {"ret": 0, "message_id": "sent_should_not_happen"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "wechat_clawbot_message_to_bot_request", lambda *_a, **_kw: stale_req)
        inbound_rebound = wechat_inbound.handle_wechat_clawbot_message(
            packet,
            base=tmp_path,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
    assert inbound_rebound["ok"] is False
    assert inbound_rebound["error"]["code"] == "CHANNEL_NOT_READY"
    assert PROMPT_NOT_OPEN_TEXT not in json.dumps(inbound_rebound, ensure_ascii=False)

    reply_rebound = wechat_inbound._maybe_reply(
        message=packet,
        inbound=inbound_rebound,
        client=_FakeClient(),  # type: ignore[arg-type]
        reply_enabled=True,
        max_reply_chars=3500,
        audit_db=str(audit_db),
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
    )
    assert reply_rebound["attempted"] is False and reply_rebound["reason"] == "authorization_blocked"
    assert sends == []
    host = BotHostStore(audit_db)
    rebound_row = next(r for r in host.list_replies() if r["delivery_key"] == reply_rebound["delivery_key"])
    assert rebound_row["status"] == "terminal_failed"
    assert rebound_row["last_error"] == "authorization_revoked"
    assert rebound_row["payload_json"] == "{}"

    # 2. Adapt deterministic /help while bound, then rebind BEFORE handle_bot_turn -> 0 sends to old context_token.
    help_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_new",
        "message_id": "wx_r2_01_help_rebind",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
    }
    stale_help_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        help_packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    rebound_bindings["bindings"]["primary"]["binding_generation"] = "bg_rebound_v3"
    rebound_bindings["bindings"]["primary"]["context_token"] = "ctx_v3"
    wx_store.save_bindings(rebound_bindings)
    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "wechat_clawbot_message_to_bot_request", lambda *_a, **_kw: stale_help_req)
        inbound_help = wechat_inbound.handle_wechat_clawbot_message(
            help_packet,
            base=tmp_path,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
    reply_help = wechat_inbound._maybe_reply(
        message=help_packet,
        inbound=inbound_help,
        client=_FakeClient(),  # type: ignore[arg-type]
        reply_enabled=True,
        max_reply_chars=3500,
        audit_db=str(audit_db),
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
    )
    assert reply_help["attempted"] is False and reply_help["reason"] == "authorization_blocked"
    assert sends == []

    # 3. Adapt while bound, then UNBIND before handle_bot_request -> /prompt fails CHANNEL_NOT_READY, 0 sends.
    unbind_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_v3",
        "message_id": "wx_r2_01_unbind",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 解绑测试"}}],
    }
    stale_unbind_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        unbind_packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    wx_store.save_bindings({"bindings": {}, "updated_at_utc": "2026-12-18T00:00:00+00:00"})
    out_unbound = handle_bot_request(stale_unbind_req, allowed_senders="wechat:wx_u1")
    assert out_unbound["ok"] is False and out_unbound["error"]["code"] == "CHANNEL_NOT_READY"
    assert PROMPT_NOT_OPEN_TEXT not in json.dumps(out_unbound, ensure_ascii=False)

    # 4. Synthetic WeChat /prompt with NO active binding_generation -> NEVER verified analysis scope.
    unbound_synthetic = BotInboundRequest(
        text="/prompt 无绑定测试",
        sender_id="wx_u1",
        channel="wechat",
        message_id="wx_r2_01_unbound_syn",
        conversation_id="wechat:wx_u1",
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        reply_context={"reply_sender_identity": str(state_dir.resolve()), "state_dir": str(state_dir)},
        chat_kind="private",
        native_text="/prompt 无绑定测试",
        native_message_id="wx_r2_01_unbound_syn",
        origin="direct_text",
    )
    out_syn = handle_bot_request(unbound_synthetic, allowed_senders="wechat:wx_u1")
    assert out_syn["ok"] is False and out_syn["error"]["code"] == "CHANNEL_NOT_READY"

    # 5. Positive control: normal context refresh preserves binding_generation -> still sends cleanly.
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_ok_1")
    ok_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_ok_1",
        "message_id": "wx_r2_01_refresh_ok",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 正常刷新"}}],
    }
    req_ok = wechat_inbound.wechat_clawbot_message_to_bot_request(
        ok_packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    wechat_binding.refresh_wechat_clawbot_bindings_from_message(
        base=tmp_path,
        message={**ok_packet, "context_token": "ctx_ok_refreshed", "message_id": "wx_r2_01_refresh_2"},
        state_dir=str(state_dir),
    )
    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "wechat_clawbot_message_to_bot_request", lambda *_a, **_kw: req_ok)
        inbound_ok = wechat_inbound.handle_wechat_clawbot_message(
            ok_packet,
            base=tmp_path,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
    assert inbound_ok["ok"] is True and inbound_ok["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT
    reply_ok = wechat_inbound._maybe_reply(
        message=ok_packet,
        inbound=inbound_ok,
        client=_FakeClient(),  # type: ignore[arg-type]
        reply_enabled=True,
        max_reply_chars=3500,
        audit_db=str(audit_db),
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
    )
    assert reply_ok["ok"] is True and len(sends) == 1


def test_r2_02_wechat_nested_metadata_text_never_hijacks_native_or_grants_direct_text(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r2_02.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    tool_calls: list[str] = []

    def spy_tool(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        tool_calls.append(tool_name)
        return build_response(tool_name=tool_name, ok=True, data={"status": "ok"})

    # 1. metadata.text="/status" MUST NOT hijack native "/help" in either key order, nor grant direct_text.
    for idx, payload in enumerate(
        (
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_r2_02_order_a",
                "chat_type": "private",
                "metadata": {"text": "/status"},
                "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
            },
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_r2_02_order_b",
                "chat_type": "private",
                "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
                "metadata": {"text": "/status"},
            },
        )
    ):
        req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            state_dir=str(state_dir),
        )
        assert req.text == "/help", idx
        assert req.origin == "other" and req.native_text is None, idx
        handle_bot_request(req, allowed_senders="wechat:wx_u1", execute_tool_fn=spy_tool)
    assert tool_calls == []

    # 2. Nested ordinary metadata.text + native /prompt -> NOT direct_text, rejected as UNTRUSTED_SENSITIVE_ORIGIN.
    for msg_id, payload in (
        (
            "wx_r2_02_prompt_a",
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_r2_02_prompt_a",
                "chat_type": "private",
                "metadata": {"text": "ordinary"},
                "item_list": [{"type": 1, "text_item": {"text": "/prompt R2_02_SECRET_A"}}],
            },
        ),
        (
            "wx_r2_02_prompt_b",
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_1",
                "message_id": "wx_r2_02_prompt_b",
                "chat_type": "private",
                "metadata": {"text": "/prompt R2_02_SECRET_B"},
                "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
            },
        ),
    ):
        req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            state_dir=str(state_dir),
        )
        assert req.origin == "other" and req.native_text is None, msg_id
        assert req.payload_sensitivity == "analysis_prompt", msg_id
        out = handle_bot_request(req, allowed_senders="wechat:wx_u1", execute_tool_fn=spy_tool)
        assert out["ok"] is False and out["error"]["code"] == "UNTRUSTED_SENSITIVE_ORIGIN", msg_id
        assert PROMPT_NOT_OPEN_TEXT not in json.dumps(out, ensure_ascii=False)
    assert b"R2_02_SECRET_A" not in audit_db.read_bytes()
    assert b"R2_02_SECRET_B" not in audit_db.read_bytes()

    # 3. Side-branch metadata.text ONLY (no canonical container) -> ignored, 0 tool calls.
    side_only = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r2_02_side_only",
        "chat_type": "private",
        "metadata": {"text": "/status"},
    }
    assert wechat_message.message_text(side_only) == ""
    ignored = wechat_inbound.handle_wechat_clawbot_message(
        side_only,
        base=tmp_path,
        state_dir=str(state_dir),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
        execute_tool_fn=spy_tool,
    )
    assert ignored["data"]["kind"] == "ignored_message"
    assert tool_calls == []

    # 4. Non-text metadata (no text/content key) + clean native text_item -> still direct_text.
    clean_meta = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r2_02_clean_meta",
        "chat_type": "private",
        "metadata": {"trace_id": "abc-123"},
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 正常检查"}}],
    }
    req_clean = wechat_inbound.wechat_clawbot_message_to_bot_request(
        clean_meta,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    assert req_clean.origin == "direct_text" and req_clean.native_text == "/prompt 正常检查"


def test_r2_03_feishu_cancel_replace_deterministic_query_enforces_analysis_outbox_rules(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r2_03.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    sentinel = "SENTINEL_CANCEL_REPLACE_R203"

    def fake_status(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        return build_response(
            tool_name=tool_name,
            ok=True,
            data={"summary": sentinel, "response_text": sentinel},
        )

    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r203",
        app_secret="sec_r203",
    )

    def _run_cancel_status(msg_id: str) -> dict[str, Any]:
        payload = _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id=msg_id)
        inbound = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r203"},
            execute_tool_fn=fake_status,
        )
        assert inbound["ok"] is True
        res_meta = inbound["data"]["inbound_result"]["meta"]
        assert res_meta["reply_route"] == ANALYSIS_REPLY_ROUTE
        assert res_meta["sensitivity"] == "analysis_control"
        # Deterministic display route stays intact independently of analysis retention route.
        assert inbound["data"]["inbound_result"]["render_route"] == "deterministic_control"
        return inbound

    # 1. Explicit failure (code=230001): outbox uses analysis route + TTL, immediately terminal_failed + scrubbed!
    inb_fail = _run_cancel_status("om_r203_fail")
    rep_fail = feishu_ws._maybe_reply(
        inbound=inb_fail,
        settings=settings,
        reply_fn=lambda **_kw: {"code": 230001, "msg": "rejected"},
    )
    assert rep_fail["ok"] is False
    host = BotHostStore(audit_db)
    row_fail = next(r for r in host.list_replies() if r["delivery_key"] == rep_fail["delivery_key"])
    assert row_fail["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert row_fail["payload_expires_at"] is not None
    assert row_fail["status"] == "terminal_failed"
    assert row_fail["payload_json"] == "{}"
    assert sentinel not in json.dumps(row_fail, ensure_ascii=False)

    # 2. Revocation before send: immediately terminal_failed + authorization_revoked + scrubbed, 0 sends!
    inb_rev = _run_cancel_status("om_r203_rev")
    revoked_settings = replace(settings, allowed_senders="feishu:ou_other")
    rev_sends: list[dict[str, Any]] = []
    rep_rev = feishu_ws._maybe_reply(
        inbound=inb_rev,
        settings=revoked_settings,
        reply_fn=lambda **kw: rev_sends.append(kw) or {"code": 0},
    )
    assert rep_rev["attempted"] is False and rep_rev["reason"] == "authorization_blocked"
    assert rev_sends == []
    row_rev = next(r for r in host.list_replies() if r["delivery_key"] == rep_rev["delivery_key"])
    assert row_rev["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert row_rev["status"] == "terminal_failed"
    assert row_rev["last_error"] == "authorization_revoked"
    assert row_rev["payload_json"] == "{}"

    # 3. Unknown outcome (transient exception) + lease loss / expiry at +3700s -> delivery_unknown then scrubbed!
    inb_unk = _run_cancel_status("om_r203_unk")

    def raise_transient(**_kw: Any) -> dict[str, Any]:
        raise feishu_ws.FeishuTransientError("network timeout")

    rep_unk = feishu_ws._maybe_reply(inbound=inb_unk, settings=settings, reply_fn=raise_transient)
    assert rep_unk["ok"] is False
    row_unk = next(r for r in host.list_replies() if r["delivery_key"] == rep_unk["delivery_key"])
    assert row_unk["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert row_unk["status"] == "delivery_unknown"
    assert row_unk["payload_expires_at"] is not None
    # Never retried even before TTL.
    retry_sends: list[dict[str, Any]] = []
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings,
        reply_fn=lambda **kw: retry_sends.append(kw) or {"code": 0},
    )["reason"] == "outbox_empty"
    assert retry_sends == []
    after_3700 = (
        datetime.fromisoformat(str(row_unk["created_at"]).replace("Z", "+00:00")) + timedelta(seconds=3700)
    ).isoformat()
    assert host.purge_expired_replies(now=after_3700) >= 1
    row_unk_after = next(r for r in host.list_replies(now=after_3700) if r["delivery_key"] == rep_unk["delivery_key"])
    assert row_unk_after["status"] == "delivery_unknown"
    assert row_unk_after["payload_json"] == "{}"

    # 4. Direct SQL check: audit's 3 JSON columns AND outbox rows have 0 occurrences of sentinel!
    with closing(sqlite3.connect(audit_db)) as conn:
        audit_rows = conn.execute(
            "SELECT raw_text, tool_payload_json, control_json, response_json FROM inbound_command_audit"
        ).fetchall()
        outbox_rows = conn.execute("SELECT payload_json, receipt_json FROM bot_reply_outbox").fetchall()
    for cols in audit_rows:
        assert sentinel not in " ".join(str(c or "") for c in cols)
    for cols in outbox_rows:
        assert sentinel not in " ".join(str(c or "") for c in cols)


def test_r2_04_wechat_poll_and_serve_purge_expired_even_when_state_unavailable_without_creating_db(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r2_04_existing.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    empty_state_dir = tmp_path / "empty-wx-state"
    empty_state_dir.mkdir()

    host = BotHostStore(audit_db)
    payload = {"text": "OVERDUE"}
    digest = canonical_reply_payload_sha256(payload)
    host.enqueue_reply(
        delivery_key="wechat:r2_04_overdue",
        channel="wechat",
        payload=payload,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET status='delivery_unknown', created_at='2020-01-01T00:00:00+00:00', payload_expires_at=NULL WHERE delivery_key='wechat:r2_04_overdue'"
        )

    client_constructions = 0

    def spy_client_factory(**_kw: Any) -> Any:
        nonlocal client_constructions
        client_constructions += 1
        return object()

    # 1. poll_wechat_clawbot_once with missing bot_token + reply_enabled=False fails STATE_ERROR,
    #    never constructs client, YET still purges overdue payload in existing DB!
    with pytest.raises(AgentToolError) as exc_info:
        wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(empty_state_dir),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_db),
            reply_enabled=False,
            client_factory=spy_client_factory,
        )
    assert exc_info.value.code == "STATE_ERROR"
    assert client_constructions == 0
    with closing(sqlite3.connect(audit_db)) as conn:
        row = conn.execute(
            "SELECT status, payload_json, payload_sha256 FROM bot_reply_outbox WHERE delivery_key='wechat:r2_04_overdue'"
        ).fetchone()
    assert row == ("delivery_unknown", "{}", digest)

    # 2. serve_wechat_clawbot restart with missing bot_token also purges overdue row before failing validate_for_serve.
    payload2 = {"text": "OVERDUE_SERVE"}
    digest2 = canonical_reply_payload_sha256(payload2)
    host.enqueue_reply(
        delivery_key="wechat:r2_04_serve",
        channel="wechat",
        payload=payload2,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET status='delivery_unknown', created_at='2020-01-01T00:00:00+00:00', payload_expires_at=NULL WHERE delivery_key='wechat:r2_04_serve'"
        )
    serve_settings = wechat_inbound.WechatClawbotServeSettings(
        base=tmp_path,
        state_dir=str(empty_state_dir),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        audit_db=str(audit_db),
        allowed_senders="wechat:wx_u1",
        reply_enabled=False,
    )
    with pytest.raises(AgentToolError) as serve_exc:
        wechat_inbound.serve_wechat_clawbot(serve_settings, stop_after_batches=1)
    assert serve_exc.value.code == "STATE_ERROR"
    with closing(sqlite3.connect(audit_db)) as conn:
        row2 = conn.execute(
            "SELECT status, payload_json, payload_sha256 FROM bot_reply_outbox WHERE delivery_key='wechat:r2_04_serve'"
        ).fetchone()
    assert row2 == ("delivery_unknown", "{}", digest2)

    # 3. Non-existent DB redline: neither poll nor serve creates a missing DB file.
    missing_db = tmp_path / "never_create_r2_04.sqlite3"
    with pytest.raises(AgentToolError):
        wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(empty_state_dir),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(missing_db),
            reply_enabled=False,
            client_factory=spy_client_factory,
        )
    assert not missing_db.exists()


def test_r2_05_direct_read_duplicate_enqueue_and_list_replies_reject_tampered_and_nan_payloads(
    tmp_path: Path,
) -> None:
    audit_db = tmp_path / "r2_05.sqlite3"
    store = BotHostStore(audit_db)
    original = {"text": "right"}
    digest = canonical_reply_payload_sha256(original)

    for key, tampered_json in (
        ("feishu:r2_05_tampered", '{"text":"wrong"}'),
        ("feishu:r2_05_nan", '{"text":"wrong","value":NaN}'),
    ):
        store.enqueue_reply(delivery_key=key, channel="feishu", payload=original)
        with closing(sqlite3.connect(audit_db)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET payload_json=? WHERE delivery_key=?",
                (tampered_json, key),
            )
        # Direct read MUST fail closed (never return "wrong" or Python NaN).
        assert store.reply_payload(key) == {}, key
        # Duplicate enqueue with original payload MUST reject corrupted stored row.
        with pytest.raises(ReplyPayloadConflictError):
            store.enqueue_reply(delivery_key=key, channel="feishu", payload=original)
        # list_replies MUST NOT expose tampered/NaN payload plaintext.
        listed = next(r for r in store.list_replies() if r["delivery_key"] == key)
        assert listed["payload_json"] == "{}" and listed.get("payload_integrity_failed") is True
        assert "wrong" not in json.dumps(listed, ensure_ascii=False)
        # claim_reply still quarantines cleanly.
        assert store.claim_reply(delivery_key=key) is None

    # Validly scrubbed terminal row preserves idempotent digest on duplicate enqueue.
    store.enqueue_reply(delivery_key="feishu:r2_05_clean_term", channel="feishu", payload=original)
    claimed = store.claim_reply(delivery_key="feishu:r2_05_clean_term")
    assert claimed is not None
    assert store.mark_reply_delivered("feishu:r2_05_clean_term", attempt_count=claimed["attempt_count"]) is True
    dup = store.enqueue_reply(delivery_key="feishu:r2_05_clean_term", channel="feishu", payload=original)
    assert dup["enqueued_new"] is False
    assert dup["status"] == "delivered"
    assert dup["payload_json"] == "{}"
    assert dup["payload_sha256"] == digest
    assert store.reply_payload("feishu:r2_05_clean_term") == {}


def test_r2_06_transient_io_errors_defer_without_revoking_while_confirmed_revocation_scrubs(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot import config_scope as config_scope_mod
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    audit_db = tmp_path / "r2_06.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r2_06_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt io测试"}}],
    }
    req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    auth = resolve_replay_authorization(req)
    host = BotHostStore(audit_db)

    sends: list[dict[str, Any]] = []

    class _FakeClient:
        def send_text_message(self, **kwargs: Any) -> dict[str, Any]:
            sends.append(kwargs)
            return {"ret": 0, "message_id": f"sent_{len(sends)}"}

    # 1. Transient OSError in WechatClawbotStateStore.load_bindings -> defers WITHOUT scrubbing, recovers after I/O heals.
    host.enqueue_reply(
        delivery_key="wechat:r2_06_bind_io",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "BIND_IO_BODY"},
        authorization=auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    with monkeypatch.context() as mp:
        mp.setattr(WechatClawbotStateStore, "load_bindings", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("EIO bindings")))
        res_io1 = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(audit_db),
            client=_FakeClient(),  # type: ignore[arg-type]
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(state_dir.resolve()),
            allowed_senders_fn=lambda: "wechat:wx_u1",
        )
    assert res_io1["reason"] == "authorization_blocked" and sends == []
    row_io1 = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r2_06_bind_io")
    assert row_io1["status"] == "pending" and row_io1["last_error"] != "authorization_revoked"
    assert "BIND_IO_BODY" in row_io1["payload_json"]
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='wechat:r2_06_bind_io'")
    res_rec1 = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_FakeClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert res_rec1["ok"] is True and len(sends) == 1 and sends[0]["text"] == "BIND_IO_BODY"

    # 2. Transient OSError in load_runtime_config -> defers WITHOUT scrubbing, recovers after I/O heals.
    host.enqueue_reply(
        delivery_key="wechat:r2_06_cfg_io",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "CFG_IO_BODY"},
        authorization=auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    with monkeypatch.context() as mp:
        mp.setattr(config_scope_mod, "load_runtime_config", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("EIO config")))
        res_io2 = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(audit_db),
            client=_FakeClient(),  # type: ignore[arg-type]
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(state_dir.resolve()),
            allowed_senders_fn=lambda: "wechat:wx_u1",
        )
    assert res_io2["reason"] == "authorization_blocked" and len(sends) == 1
    row_io2 = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r2_06_cfg_io")
    assert row_io2["status"] == "pending" and row_io2["last_error"] != "authorization_revoked"
    assert "CFG_IO_BODY" in row_io2["payload_json"]
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='wechat:r2_06_cfg_io'")
    res_rec2 = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_FakeClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert res_rec2["ok"] is True and len(sends) == 2 and sends[1]["text"] == "CFG_IO_BODY"

    # 3. Confirmed allowlist revocation STILL scrubs immediately and permanently.
    host.enqueue_reply(
        delivery_key="wechat:r2_06_revoked",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "REVOKED_BODY"},
        authorization=auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    res_rev = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_FakeClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:other_user",
    )
    assert res_rev["reason"] == "authorization_blocked" and len(sends) == 2
    row_rev = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r2_06_revoked")
    assert row_rev["status"] == "terminal_failed"
    assert row_rev["last_error"] == "authorization_revoked"
    assert row_rev["payload_json"] == "{}"


def test_r2_07_explicit_nonzero_send_failure_scrubs_analysis_replies_immediately_both_channels(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r2_07.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-state"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")
    host = BotHostStore(audit_db)

    # 1. Feishu /prompt first send returning explicit {"code": 230001} -> terminal_failed + scrubbed, 0 retries.
    fs_settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r207",
        app_secret="sec_r207",
    )
    fs_payload = _feishu_p2p_payload(text="/prompt ask", message_id="om_r207_fs")
    fs_inb = feishu_inbound.handle_feishu_payload(
        fs_payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_r207"},
    )
    fs_rep = feishu_ws._maybe_reply(
        inbound=fs_inb,
        settings=fs_settings,
        reply_fn=lambda **_kw: {"code": 230001, "msg": "bad request"},
    )
    assert fs_rep["ok"] is False
    fs_row = next(r for r in host.list_replies() if r["delivery_key"] == fs_rep["delivery_key"])
    assert fs_row["status"] == "terminal_failed"
    assert fs_row["payload_json"] == "{}"
    assert fs_row["payload_sha256"] and len(fs_row["payload_sha256"]) == 64
    assert fs_row["last_error"] == "terminal_delivery_error"
    fs_retry_sends: list[dict[str, Any]] = []
    assert feishu_ws._retry_pending_feishu_reply(
        settings=fs_settings,
        reply_fn=lambda **kw: fs_retry_sends.append(kw) or {"code": 0},
    )["reason"] == "outbox_empty"
    assert fs_retry_sends == []

    # 2. WeChat pending analysis reply recovery returning explicit {"ret": 400} -> terminal_failed + scrubbed, 0 retries.
    wx_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r207_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查一下"}}],
    }
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        wx_packet,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    wx_auth = resolve_replay_authorization(wx_req)
    wx_analysis_payload = {"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "WX_AN_FAIL_BODY"}
    wx_digest = canonical_reply_payload_sha256(wx_analysis_payload)
    host.enqueue_reply(
        delivery_key="wechat:r207_an_fail",
        channel="wechat",
        payload=wx_analysis_payload,
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    wx_calls = 0

    class _WxFailClient:
        def send_text_message(self, **_kw: Any) -> dict[str, Any]:
            nonlocal wx_calls
            wx_calls += 1
            return {"ret": 400, "msg": "rejected"}

    wx_rec = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_WxFailClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert wx_rec["ok"] is False and wx_calls == 1
    wx_row = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r207_an_fail")
    assert wx_row["status"] == "terminal_failed"
    assert wx_row["payload_json"] == "{}"
    assert wx_row["payload_sha256"] == wx_digest
    assert "ctx_1" not in wx_row["payload_json"]
    assert "WX_AN_FAIL_BODY" not in json.dumps(wx_row, ensure_ascii=False)
    wx_rec2 = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_WxFailClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert wx_rec2["reason"] == "outbox_empty" and wx_calls == 1

    # 3. Unknown outcome on WeChat analysis (no integer code) STILL freezes as delivery_unknown.
    host.enqueue_reply(
        delivery_key="wechat:r207_an_unk",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "WX_AN_UNK"},
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )

    class _WxUnkClient:
        def send_text_message(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": False}

    wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_WxUnkClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    wx_unk_row = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r207_an_unk")
    assert wx_unk_row["status"] == "delivery_unknown"

    # 4. Ordinary deterministic business replies on BOTH channels still stay retryable_failed on non-zero code!
    fs_det_payload = _feishu_p2p_payload(text="/help", message_id="om_r207_det")
    fs_det_inb = feishu_inbound.handle_feishu_payload(
        fs_det_payload,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_r207"},
    )
    fs_det_rep = feishu_ws._maybe_reply(
        inbound=fs_det_inb,
        settings=fs_settings,
        reply_fn=lambda **_kw: {"code": 230001},
    )
    fs_det_row = next(r for r in host.list_replies() if r["delivery_key"] == fs_det_rep["delivery_key"])
    assert fs_det_row["status"] == "retryable_failed" and fs_det_row["payload_json"] != "{}"

    host.enqueue_reply(
        delivery_key="wechat:r207_det",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "WX_DET_RETRY"},
        authorization=wx_auth,
    )
    wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_db),
        client=_WxFailClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(state_dir.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    wx_det_row = next(r for r in host.list_replies() if r["delivery_key"] == "wechat:r207_det")
    assert wx_det_row["status"] == "retryable_failed" and "WX_DET_RETRY" in wx_det_row["payload_json"]


def test_r2_08_unknown_slash_command_with_unclosed_quote_or_backslash_stays_silent_in_group(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r2_08.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r208",
        app_secret="sec_r208",
    )

    for idx, raw_cmd in enumerate(('/what "oops', "/what \\", "/zz_unknown 'unclosed")):
        # Group chat: MUST stay completely silent, 0 sends, NEVER reply "No closing quotation"!
        grp_payload = _feishu_p2p_payload(text=raw_cmd, message_id=f"om_r208_grp_{idx}")
        grp_payload["event"]["message"]["chat_type"] = "group"
        grp_inb = feishu_inbound.handle_feishu_payload(
            grp_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r208"},
        )
        assert grp_inb["ok"] is True and grp_inb["data"]["response_text"] == "", raw_cmd
        grp_sends: list[dict[str, Any]] = []
        grp_rep = feishu_ws._maybe_reply(
            inbound=grp_inb,
            settings=settings,
            reply_fn=lambda **kw: grp_sends.append(kw) or {"code": 0, "data": {"message_id": "g"}},
        )
        assert grp_rep["attempted"] is False and grp_sends == [], raw_cmd

        # Private p2p chat: MUST return Q3 fixed help copy, NEVER "No closing quotation"!
        p2p_payload = _feishu_p2p_payload(text=raw_cmd, message_id=f"om_r208_p2p_{idx}")
        p2p_inb = feishu_inbound.handle_feishu_payload(
            p2p_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r208"},
        )
        assert p2p_inb["ok"] is True and p2p_inb["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, raw_cmd
        p2p_sends: list[dict[str, Any]] = []
        p2p_rep = feishu_ws._maybe_reply(
            inbound=p2p_inb,
            settings=settings,
            reply_fn=lambda **kw: p2p_sends.append(kw) or {"code": 0, "data": {"message_id": "p"}},
        )
        assert p2p_rep["ok"] is True and len(p2p_sends) == 1
        sent_body = str(p2p_sends[0].get("text") or p2p_sends[0].get("content") or "")
        assert UNKNOWN_PRIVATE_HELP_TEXT in sent_body
        assert "No closing quotation" not in sent_body

    # Known command syntax errors & retired /model MUST retain their dedicated error paths.
    for idx, known_bad in enumerate(('/status "oops', "/status \\")):
        bad_out = handle_bot_request(
            _private_req(
                known_bad,
                f"om_r208_known_bad_{idx}",
                audit_db=audit_db,
                config_path=str(example_config_path),
                bot_config_path=str(bot_cfg),
            ),
            allowed_senders="feishu:ou_1",
        )
        assert bad_out["ok"] is False and bad_out["error"]["code"] == "NEEDS_CLARIFICATION", known_bad

    retired_bad = handle_bot_request(
        _private_req(
            '/model "oops',
            "om_r208_model_bad",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
    )
    assert retired_bad["ok"] is False and retired_bad["error"]["code"] == "UNSUPPORTED_OPERATION"


# =============================================================================
# Stage 0b R3 Regression Guards (R3-01 .. R3-07)
# =============================================================================


def test_r3_01_wechat_poll_rebind_does_not_overwrite_new_binding_context_token(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _make_route(state_dir: Path, *, ok: bool = True) -> dict[str, Any]:
        if not ok:
            return {
                "ok": False,
                "provider": "feishu_app",
                "target": None,
                "notifications": {},
                "reason": "notification_route_not_wechat_clawbot",
            }
        return {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": "wechat:default:primary",
            "notifications": {"wechat_clawbot_state_dir": str(state_dir)},
            "reason": "notification_route_ready",
        }

    def _seed_binding(
        state_dir: Path,
        *,
        generation: str,
        context_token: str,
        bound_at: str,
        user_id: str = "wx_u1",
    ) -> WechatClawbotStateStore:
        store = WechatClawbotStateStore(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        store.save_state({"bot_token": "tok_r301", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
        store.save_bindings(
            {
                "bindings": {
                    "primary": {
                        "to_user_id": user_id,
                        "context_token": context_token,
                        "group_id": None,
                        "chat_key": None,
                        "binding_generation": generation,
                        "bound_at_utc": bound_at,
                        "updated_at_utc": bound_at,
                    }
                },
                "updated_at_utc": bound_at,
            }
        )
        return store

    # 1. Rebind right after real adapter returns during poll_wechat_clawbot_once:
    #    outbox MUST become terminal_failed / authorization_revoked / {} AND binding MUST keep gen=new, ctx=new.
    sd_rebind = tmp_path / "wx-rebind"
    audit_rebind = tmp_path / "audit-rebind.sqlite3"
    store_rebind = _seed_binding(
        sd_rebind, generation="bg_old", context_token="ctx_old_stored", bound_at="2026-12-18T00:00:00+00:00"
    )
    rebind_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_old_msg",
        "message_id": "wx_r301_rebind",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查一下"}}],
    }
    orig_adapt = wechat_inbound.wechat_clawbot_message_to_bot_request
    sent_rebind: list[dict[str, Any]] = []

    class _RebindClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "msgs": [dict(rebind_packet)]}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_rebind.append(kw)
            return {"ret": 0, "message_id": "should_not_send"}

    def _adapt_then_rebind(*args: Any, **kwargs: Any) -> BotInboundRequest:
        req = orig_adapt(*args, **kwargs)
        _seed_binding(
            sd_rebind, generation="bg_new", context_token="ctx_new", bound_at="2026-12-18T00:01:00+00:00"
        )
        return req

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_rebind))
        mp.setattr(wechat_inbound, "wechat_clawbot_message_to_bot_request", _adapt_then_rebind)
        poll_out = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_rebind),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_rebind),
            allowed_senders="wechat:wx_u1",
            client_factory=_RebindClient,
        )
    assert poll_out["data"]["reply_count"] == 0
    assert sent_rebind == []
    assert poll_out["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    after_rebind = store_rebind.load_bindings()["bindings"]["primary"]
    assert after_rebind["binding_generation"] == "bg_new"
    assert after_rebind["context_token"] == "ctx_new"
    with closing(sqlite3.connect(audit_rebind)) as conn:
        rows = conn.execute("SELECT status, last_error, payload_json FROM bot_reply_outbox").fetchall()
    # Either blocked before enqueue (CHANNEL_NOT_READY) or scrubbed as authorization_revoked; never holds plaintext.
    for status, last_error, payload_json in rows:
        assert status == "terminal_failed"
        assert last_error == "authorization_revoked"
        assert payload_json == "{}"

    # 2. Rebind during send_text_message (before refresh-from-reply) MUST NOT overwrite new binding either.
    sd_reply_rebind = tmp_path / "wx-reply-rebind"
    audit_reply_rebind = tmp_path / "audit-reply-rebind.sqlite3"
    store_rr = _seed_binding(
        sd_reply_rebind, generation="bg_rr_old", context_token="ctx_rr_old", bound_at="2026-12-18T00:00:00+00:00"
    )
    rr_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_rr_msg",
        "message_id": "wx_r301_rr",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
    }

    class _ReplyRebindClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "msgs": [dict(rr_packet)]}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **_kw: Any) -> dict[str, Any]:
            _seed_binding(
                sd_reply_rebind, generation="bg_rr_new", context_token="ctx_rr_new", bound_at="2026-12-18T00:02:00+00:00"
            )
            return {"ret": 0, "message_id": "reply_rr_1"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_reply_rebind))
        poll_rr = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_reply_rebind),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_reply_rebind),
            allowed_senders="wechat:wx_u1",
            client_factory=_ReplyRebindClient,
        )
    assert poll_rr["data"]["reply_count"] == 1
    assert poll_rr["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    after_rr = store_rr.load_bindings()["bindings"]["primary"]
    assert after_rr["binding_generation"] == "bg_rr_new"
    assert after_rr["context_token"] == "ctx_rr_new"

    # 3. Unbind after adapt MUST NOT recreate/write binding; same-generation normal refresh MUST still succeed;
    #    unmatched route MUST skip refresh cleanly.
    sd_ok = tmp_path / "wx-ok"
    audit_ok = tmp_path / "audit-ok.sqlite3"
    store_ok = _seed_binding(
        sd_ok, generation="bg_same", context_token="ctx_before", bound_at="2026-12-18T00:00:00+00:00"
    )
    ok_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_after_same_gen",
        "message_id": "wx_r301_same",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
    }

    class _OkClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "msgs": [dict(ok_packet)]}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0, "message_id": "reply_ok_1"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_ok))
        poll_same = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_ok),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_ok),
            allowed_senders="wechat:wx_u1",
            client_factory=_OkClient,
        )
    assert poll_same["ok"] is True and poll_same["data"]["reply_count"] == 1
    assert poll_same["data"]["results"][0]["binding_refresh"]["reason"] == "refreshed_from_reply"
    after_ok = store_ok.load_bindings()["bindings"]["primary"]
    assert after_ok["binding_generation"] == "bg_same"
    assert after_ok["context_token"] == "ctx_after_same_gen"

    # Unmatched route skips refresh without modifying bindings.
    before_bytes = (sd_ok / "bindings.json").read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_ok, ok=False))
        poll_no_route = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_ok),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(tmp_path / "audit-noroute.sqlite3"),
            allowed_senders="wechat:wx_u1",
            client_factory=_OkClient,
        )
    assert poll_no_route["data"]["results"][0]["binding_refresh"]["reason"] == "notification_route_not_wechat_clawbot"
    assert (sd_ok / "bindings.json").read_bytes() == before_bytes


def test_r3_02_cli_serve_purges_existing_expired_db_before_config_error_both_channels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.interfaces.cli.main import main as cli_main

    def _seed_expired_db(db_path: Path, key: str, channel: str, secret_body: str) -> None:
        store = BotHostStore(db_path)
        store.enqueue_reply(
            delivery_key=key,
            channel=channel,
            payload={"text": secret_body},
            reply_route=ANALYSIS_REPLY_ROUTE,
        )
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status='delivery_unknown',
                    created_at='2020-01-01T00:00:00+00:00',
                    payload_expires_at=NULL
                WHERE delivery_key=?
                """,
                (key,),
            )

    missing_bot_cfg = tmp_path / "missing.bot.json"
    corrupt_bot_cfg = tmp_path / "corrupt.bot.json"
    corrupt_bot_cfg.write_text("{not-valid-json", encoding="utf-8")

    # 1. Feishu CLI (missing & corrupt --bot-config): exits 2 (CONFIG_ERROR) AFTER purging existing expired DB.
    for label, bot_cfg_arg in (("missing", missing_bot_cfg), ("corrupt", corrupt_bot_cfg)):
        fs_db = tmp_path / f"fs_cli_{label}.sqlite3"
        _seed_expired_db(fs_db, f"feishu:r302_{label}", "feishu", f"FS_CLI_SECRET_{label}")
        rc = cli_main(["inbound", "feishu-ws", "--audit-db", str(fs_db), "--bot-config", str(bot_cfg_arg)])
        assert rc == 2
        with closing(sqlite3.connect(fs_db)) as conn:
            row = conn.execute(
                "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
                (f"feishu:r302_{label}",),
            ).fetchone()
        assert row == ("delivery_unknown", "{}")

    # 2. WeChat CLI (missing & corrupt --bot-config): exits 2 (CONFIG_ERROR) AFTER purging existing expired DB.
    for label, bot_cfg_arg in (("missing", missing_bot_cfg), ("corrupt", corrupt_bot_cfg)):
        wx_db = tmp_path / f"wx_cli_{label}.sqlite3"
        _seed_expired_db(wx_db, f"wechat:r302_{label}", "wechat", f"WX_CLI_SECRET_{label}")
        rc = cli_main(["channel", "wechat-clawbot", "serve", "--audit-db", str(wx_db), "--bot-config", str(bot_cfg_arg)])
        assert rc == 2
        with closing(sqlite3.connect(wx_db)) as conn:
            row = conn.execute(
                "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
                (f"wechat:r302_{label}",),
            ).fetchone()
        assert row == ("delivery_unknown", "{}")

    # 3. --check MUST stay strictly read-only on BOTH channels.
    fs_check_db = tmp_path / "fs_check_ro.sqlite3"
    wx_check_db = tmp_path / "wx_check_ro.sqlite3"
    _seed_expired_db(fs_check_db, "feishu:r302_check", "feishu", "FS_CHECK_KEEP")
    _seed_expired_db(wx_check_db, "wechat:r302_check", "wechat", "WX_CHECK_KEEP")
    assert cli_main(["inbound", "feishu-ws", "--check", "--audit-db", str(fs_check_db), "--bot-config", str(missing_bot_cfg)]) == 2
    assert cli_main(["channel", "wechat-clawbot", "serve", "--check", "--audit-db", str(wx_check_db), "--bot-config", str(missing_bot_cfg)]) == 2
    with closing(sqlite3.connect(fs_check_db)) as conn:
        assert "FS_CHECK_KEEP" in conn.execute("SELECT payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r302_check'").fetchone()[0]
    with closing(sqlite3.connect(wx_check_db)) as conn:
        assert "WX_CHECK_KEEP" in conn.execute("SELECT payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r302_check'").fetchone()[0]

    # 4. Non-existent DB path MUST NEVER be created on either channel.
    no_fs_db = tmp_path / "never_created_fs.sqlite3"
    no_wx_db = tmp_path / "never_created_wx.sqlite3"
    assert cli_main(["inbound", "feishu-ws", "--audit-db", str(no_fs_db), "--bot-config", str(missing_bot_cfg)]) == 2
    assert cli_main(["channel", "wechat-clawbot", "serve", "--audit-db", str(no_wx_db), "--bot-config", str(missing_bot_cfg)]) == 2
    assert not no_fs_db.exists()
    assert not no_wx_db.exists()

    # 5. Env-resolved default path (OM_INBOUND_AUDIT_DB) works when --audit-db is omitted.
    env_db = tmp_path / "env_default_r302.sqlite3"
    _seed_expired_db(env_db, "wechat:r302_env", "wechat", "ENV_DEFAULT_SECRET")
    with monkeypatch.context() as mp:
        mp.setenv("OM_INBOUND_AUDIT_DB", str(env_db))
        assert cli_main(["channel", "wechat-clawbot", "serve", "--bot-config", str(missing_bot_cfg)]) == 2
    with closing(sqlite3.connect(env_db)) as conn:
        assert conn.execute("SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r302_env'").fetchone() == ("delivery_unknown", "{}")


def test_r3_03_before_send_blocks_analysis_reply_crossing_ttl_both_channels(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    from src.application.bot.control import policy as policy_mod

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _setup_pending_cancel_status(db_path: Path, msg_id: str) -> tuple[feishu_ws.FeishuWsSettings, str]:
        settings = feishu_ws.FeishuWsSettings(
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            app_id="app_r303",
            app_secret="sec_r303",
        )
        payload = _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id=msg_id)
        inbound = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r303"},
            execute_tool_fn=lambda tool, _args: build_response(tool_name=tool, ok=True, data={"summary": "TTL_BODY"}),
        )
        # First send hits transient auth I/O so row stays pending in outbox.
        with monkeypatch.context() as mp:
            mp.setattr(
                policy_mod,
                "enforce_sender_allowed",
                lambda **_kw: (_ for _ in ()).throw(OSError(5, "transient auth EIO")),
            )
            first = feishu_ws._maybe_reply(
                inbound=inbound,
                settings=settings,
                reply_fn=lambda **_kw: {"code": 0, "data": {"message_id": "never"}},
            )
        assert first["ok"] is False and first["reason"] == "authorization_blocked"
        delivery_key = str(first["delivery_key"])
        return settings, delivery_key

    # 1. Control case (t+1): token delay does NOT cross TTL -> purge cleans 0, before_send allows, reply sent.
    db_ok = tmp_path / "r303_fs_ok.sqlite3"
    settings_ok, key_ok = _setup_pending_cancel_status(db_ok, "om_r303_ok")
    t0 = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_ok)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            ((t0 - timedelta(seconds=3598)).isoformat(), (t0 + timedelta(seconds=2)).isoformat(), (t0 - timedelta(seconds=1)).isoformat(), key_ok),
        )
    sent_ok: list[dict[str, Any]] = []

    def _transport_ok(**kw: Any) -> dict[str, Any]:
        assert BotHostStore(db_ok).purge_expired_replies(now=(t0 + timedelta(seconds=1)).isoformat()) == 0
        kw["before_send"]()
        sent_ok.append(kw)
        return {"code": 0, "data": {"message_id": "sent_ok_1"}}

    res_ok = feishu_ws._retry_pending_feishu_reply(settings=settings_ok, reply_fn=_transport_ok)
    assert res_ok["ok"] is True and res_ok["reason"] == "sent" and len(sent_ok) == 1

    # 2. Boundary crossing during token fetch (t+3): purge scrubs row to delivery_unknown/{}, before_send MUST raise
    #    BEFORE real transmission happens, 0 transmitted, DB stays delivery_unknown/{}, no retry.
    db_cross = tmp_path / "r303_fs_cross.sqlite3"
    settings_cross, key_cross = _setup_pending_cancel_status(db_cross, "om_r303_cross")
    t1 = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_cross)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            ((t1 - timedelta(seconds=3598)).isoformat(), (t1 + timedelta(seconds=2)).isoformat(), (t1 - timedelta(seconds=1)).isoformat(), key_cross),
        )
    transmitted_cross: list[dict[str, Any]] = []

    def _transport_cross(**kw: Any) -> dict[str, Any]:
        assert BotHostStore(db_cross).purge_expired_replies(now=(t1 + timedelta(seconds=3)).isoformat()) == 1
        kw["before_send"]()
        transmitted_cross.append(kw)
        return {"code": 0, "data": {"message_id": "must_never_transmit"}}

    res_cross = feishu_ws._retry_pending_feishu_reply(settings=settings_cross, reply_fn=_transport_cross)
    assert res_cross["ok"] is False
    assert transmitted_cross == []
    with closing(sqlite3.connect(db_cross)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_cross,),
        ).fetchone() == ("delivery_unknown", "{}")
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings_cross,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("must not redeliver")),
    )["reason"] == "outbox_empty"

    # 3. Real wall-clock expiry in before_send even without concurrent purge: replay_until still valid,
    #    but payload_expires_at already passed -> before_send MUST reject immediately.
    guard = feishu_ws._reply_send_guard(
        {
            "delivery_key": "feishu:expired_wall",
            "status": "delivering",
            "reply_route": ANALYSIS_REPLY_ROUTE,
            "created_at": (t1 - timedelta(seconds=3700)).isoformat(),
            "payload_expires_at": (t1 - timedelta(seconds=100)).isoformat(),
            "replay_until": (t1 + timedelta(seconds=3500)).isoformat(),
        }
    )
    with pytest.raises(feishu_ws.FeishuPermanentError, match="reply payload expired"):
        guard()

    # 4. WeChat consistency: claim crosses TTL / scrubbed before send_text_message -> blocked, 0 transmitted, DB preserved.
    db_wx = tmp_path / "r303_wx.sqlite3"
    sd_wx = tmp_path / "wx-r303"
    _seed_wechat_private_binding(sd_wx, user_id="wx_u1", context_token="ctx_1")
    wx_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r303_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt ttl"}}],
    }
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        wx_packet,
        config_path=str(example_config_path),
        audit_db=str(db_wx),
        bot_config_path=str(bot_cfg),
        state_dir=str(sd_wx),
    )
    wx_auth = resolve_replay_authorization(wx_req)
    wx_store = BotHostStore(db_wx)
    wx_store.enqueue_reply(
        delivery_key="wechat:r303_cross",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "WX_TTL_BODY"},
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    t2 = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_wx)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key='wechat:r303_cross'",
            ((t2 - timedelta(seconds=3598)).isoformat(), (t2 + timedelta(seconds=2)).isoformat(), (t2 - timedelta(seconds=1)).isoformat()),
        )
    wx_sends: list[dict[str, Any]] = []

    class _WxSpyClient:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            wx_sends.append(kw)
            return {"ret": 0, "message_id": "must_not_send"}

    orig_check_auth = wechat_inbound.check_reply_authorization
    call_idx = 0

    def _auth_then_expire(*args: Any, **kwargs: Any) -> None:
        nonlocal call_idx
        orig_check_auth(*args, **kwargs)
        call_idx += 1
        # Second call is right before send_text_message (after claim): simulate crossing TTL.
        if call_idx == 2:
            assert wx_store.purge_expired_replies(now=(t2 + timedelta(seconds=3)).isoformat()) == 1

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "check_reply_authorization", _auth_then_expire)
        wx_res = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx),
            client=_WxSpyClient(),  # type: ignore[arg-type]
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(sd_wx.resolve()),
            allowed_senders_fn=lambda: "wechat:wx_u1",
        )
    assert wx_res["ok"] is False and wx_sends == []
    with closing(sqlite3.connect(db_wx)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r303_cross'"
        ).fetchone() == ("delivery_unknown", "{}")


def test_r3_04_wechat_multi_binding_uses_chat_key_independent_of_order(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    binding_a = {
        "to_user_id": "wx_u1",
        "context_token": "ctx_a",
        "group_id": None,
        "chat_key": "chat_a",
        "binding_generation": "bg_a",
        "bound_at_utc": "2026-12-18T00:00:00+00:00",
        "updated_at_utc": "2026-12-18T00:00:00+00:00",
    }
    binding_b = {
        "to_user_id": "wx_u1",
        "context_token": "ctx_b",
        "group_id": None,
        "chat_key": "chat_b",
        "binding_generation": "bg_b",
        "bound_at_utc": "2026-12-18T00:00:01+00:00",
        "updated_at_utc": "2026-12-18T00:00:01+00:00",
    }

    for order_name, entries in (("a_then_b", [("a", binding_a), ("b", binding_b)]), ("b_then_a", [("b", binding_b), ("a", binding_a)])):
        sd = tmp_path / f"wx-{order_name}"
        db = tmp_path / f"audit-{order_name}.sqlite3"
        store = WechatClawbotStateStore(sd)
        sd.mkdir(parents=True, exist_ok=True)
        store.save_state({"bot_token": "tok_mb", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
        store.save_bindings({"bindings": dict(entries), "updated_at_utc": "2026-12-18T00:00:01+00:00"})

        packet = {
            "from_user_id": "wx_u1",
            "context_token": "ctx_b",
            "chat_key": "chat_b",
            "message_id": f"wx_r304_{order_name}",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/prompt 多绑定测试"}}],
        }
        req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            packet,
            config_path=str(example_config_path),
            audit_db=str(db),
            bot_config_path=str(bot_cfg),
            state_dir=str(sd),
        )
        assert req.chat_kind == "private" and req.origin == "direct_text", order_name
        assert (req.reply_context or {}).get("chat_key") == "chat_b", order_name
        out = handle_bot_request(req, allowed_senders="wechat:wx_u1")
        assert out["ok"] is True, (order_name, out)
        assert out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT, order_name

        # Outbox send re-verification also matches binding b regardless of order.
        sends: list[dict[str, Any]] = []

        class _SendClient:
            def send_text_message(self, **kw: Any) -> dict[str, Any]:
                sends.append(kw)
                return {"ret": 0, "message_id": f"sent_{order_name}"}

        inbound_res = wechat_inbound.handle_wechat_clawbot_message(
            {**packet, "message_id": f"wx_r304_send_{order_name}"},
            config_path=str(example_config_path),
            audit_db=str(db),
            bot_config_path=str(bot_cfg),
            state_dir=str(sd),
            allowed_senders="wechat:wx_u1",
        )
        rep = wechat_inbound._maybe_reply(
            message={**packet, "message_id": f"wx_r304_send_{order_name}"},
            inbound=inbound_res,
            client=_SendClient(),  # type: ignore[arg-type]
            reply_enabled=True,
            max_reply_chars=3500,
            audit_db=str(db),
            allowed_senders_fn=lambda: "wechat:wx_u1",
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(sd.resolve()),
        )
        assert rep["ok"] is True and len(sends) == 1, (order_name, rep)

    # Deleting binding b while keeping binding a MUST revoke pending b reply (never fall back to a).
    sd_del = tmp_path / "wx-del-b"
    db_del = tmp_path / "audit-del-b.sqlite3"
    store_del = WechatClawbotStateStore(sd_del)
    sd_del.mkdir(parents=True, exist_ok=True)
    store_del.save_state({"bot_token": "tok_mb", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
    store_del.save_bindings({"bindings": {"a": binding_a, "b": binding_b}, "updated_at_utc": "2026-12-18T00:00:01+00:00"})
    pkt_b = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_b",
        "chat_key": "chat_b",
        "message_id": "wx_r304_del_b",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 删b"}}],
    }
    req_b = wechat_inbound.wechat_clawbot_message_to_bot_request(
        pkt_b,
        config_path=str(example_config_path),
        audit_db=str(db_del),
        bot_config_path=str(bot_cfg),
        state_dir=str(sd_del),
    )
    auth_b = resolve_replay_authorization(req_b)
    BotHostStore(db_del).enqueue_reply(
        delivery_key="wechat:r304_del_b",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_b", "group_id": None, "chat_key": "chat_b", "text": "DEL_B_BODY"},
        authorization=auth_b,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    # Remove b, leave a intact.
    store_del.save_bindings({"bindings": {"a": binding_a}, "updated_at_utc": "2026-12-18T00:05:00+00:00"})
    sends_del: list[dict[str, Any]] = []

    class _NoSendClient:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sends_del.append(kw)
            return {"ret": 0, "message_id": "never"}

    res_del = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(db_del),
        client=_NoSendClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(sd_del.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert res_del["reason"] == "authorization_blocked" and sends_del == []
    with closing(sqlite3.connect(db_del)) as conn:
        assert conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r304_del_b'"
        ).fetchone() == ("terminal_failed", "authorization_revoked", "{}")


def test_r3_05_yaml_source_and_feishu_acl_eio_defer_without_revoking(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    from src.application import runtime_config_freshness as freshness_mod
    from src.application.settings import effective as effective_mod

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. WeChat YAML source EIO via Path.stat AND via _yaml_effective_fingerprint:
    #    MUST defer as temporary_unavailable without scrubbing, then deliver once I/O recovers.
    wx_db = tmp_path / "r305_wx.sqlite3"
    sd_wx = tmp_path / "wx-r305"
    _seed_wechat_private_binding(sd_wx, user_id="wx_u1", context_token="ctx_1")
    wx_pkt = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r305_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt yaml eio"}}],
    }
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        wx_pkt,
        config_path=str(example_config_path),
        audit_db=str(wx_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(sd_wx),
    )
    wx_auth = resolve_replay_authorization(wx_req)
    wx_host = BotHostStore(wx_db)
    wx_sends: list[dict[str, Any]] = []

    class _WxClient:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            wx_sends.append(kw)
            return {"ret": 0, "message_id": f"sent_{len(wx_sends)}"}

    # 1a. Inject EIO on config.yaml.example Path.stat
    wx_host.enqueue_reply(
        delivery_key="wechat:r305_stat_eio",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "YAML_STAT_EIO_BODY"},
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    orig_stat = Path.stat
    stat_hits = 0

    def _eio_yaml_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal stat_hits
        if self.name == "config.yaml.example":
            stat_hits += 1
            raise OSError(5, "Input/output error", str(self))
        return orig_stat(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _eio_yaml_stat)
        r_stat = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(wx_db),
            client=_WxClient(),  # type: ignore[arg-type]
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(sd_wx.resolve()),
            allowed_senders_fn=lambda: "wechat:wx_u1",
        )
    assert stat_hits >= 1 and r_stat["reason"] == "authorization_blocked" and wx_sends == []
    with closing(sqlite3.connect(wx_db)) as conn:
        row_stat = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r305_stat_eio'"
        ).fetchone()
    assert row_stat[0] == "pending" and row_stat[1] != "authorization_revoked" and "YAML_STAT_EIO_BODY" in row_stat[2]
    with closing(sqlite3.connect(wx_db)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='wechat:r305_stat_eio'")
    r_stat_rec = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(wx_db),
        client=_WxClient(),  # type: ignore[arg-type]
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(sd_wx.resolve()),
        allowed_senders_fn=lambda: "wechat:wx_u1",
    )
    assert r_stat_rec["ok"] is True and len(wx_sends) == 1 and wx_sends[0]["text"] == "YAML_STAT_EIO_BODY"

    # 1b. Inject EIO directly in _yaml_effective_fingerprint
    wx_host.enqueue_reply(
        delivery_key="wechat:r305_fp_eio",
        channel="wechat",
        payload={"to_user_id": "wx_u1", "context_token": "ctx_1", "group_id": None, "text": "YAML_FP_EIO_BODY"},
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    fp_hits = 0

    def _eio_fp(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal fp_hits
        fp_hits += 1
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as mp:
        mp.setattr(freshness_mod, "_yaml_effective_fingerprint", _eio_fp)
        r_fp = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(wx_db),
            client=_WxClient(),  # type: ignore[arg-type]
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(sd_wx.resolve()),
            allowed_senders_fn=lambda: "wechat:wx_u1",
        )
    assert fp_hits == 1 and r_fp["reason"] == "authorization_blocked" and len(wx_sends) == 1
    with closing(sqlite3.connect(wx_db)) as conn:
        row_fp = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r305_fp_eio'"
        ).fetchone()
    assert row_fp[0] == "pending" and row_fp[1] != "authorization_revoked" and "YAML_FP_EIO_BODY" in row_fp[2]
    # TTL race while I/O remains broken MUST still scrub after 1h.
    future_iso = (datetime.now(timezone.utc) + timedelta(seconds=3700)).isoformat()
    assert wx_host.purge_expired_replies(now=future_iso) >= 1
    with closing(sqlite3.connect(wx_db)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key='wechat:r305_fp_eio'"
        ).fetchone() == ("expired", "{}")

    # 2. Feishu ACL env file EIO during refresh MUST defer without scrubbing, recover cleanly, while explicit removal scrubs.
    fs_db = tmp_path / "r305_fs.sqlite3"
    acl_env_file = tmp_path / "feishu-acl.env"
    acl_env_file.write_text("OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_1\n", encoding="utf-8")
    fs_settings = feishu_ws.build_feishu_ws_settings(
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        audit_db=str(fs_db),
        env_file=acl_env_file,
        environ={"OM_FEISHU_BOT_APP_ID": "app_r305", "OM_FEISHU_BOT_APP_SECRET": "sec_r305"},
    )
    assert fs_settings.allowed_senders == "feishu:ou_1"
    fs_req = feishu_inbound.feishu_payload_to_inbound_request(
        _feishu_p2p_payload(text="/prompt acl eio", message_id="om_r305_acl"),
        config_path=str(example_config_path),
        audit_db=str(fs_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": "app_r305"},
    )
    fs_auth = resolve_replay_authorization(fs_req)
    fs_host = BotHostStore(fs_db)
    fs_host.enqueue_reply(
        delivery_key="feishu:r305_acl_eio",
        channel="feishu",
        payload={"message_id": "om_r305_acl", "reply_in_thread": False, "text": "FS_ACL_EIO_BODY"},
        authorization=fs_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    fs_sends: list[dict[str, Any]] = []
    orig_read_env = effective_mod._read_env_file
    eio_acl_hits = 0

    def _eio_acl_read(path: Path) -> Any:
        nonlocal eio_acl_hits
        if path.resolve() == acl_env_file.resolve():
            eio_acl_hits += 1
            raise OSError(5, "Input/output error", str(path))
        return orig_read_env(path)

    with monkeypatch.context() as mp:
        mp.setattr(effective_mod, "_read_env_file", _eio_acl_read)
        fs_blocked = feishu_ws._retry_pending_feishu_reply(
            settings=fs_settings,
            reply_fn=lambda **kw: fs_sends.append(kw) or {"code": 0, "data": {"message_id": "never"}},
        )
    assert eio_acl_hits >= 1 and fs_blocked["reason"] == "authorization_blocked" and fs_sends == []
    with closing(sqlite3.connect(fs_db)) as conn:
        row_acl = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r305_acl_eio'"
        ).fetchone()
    assert row_acl[0] == "pending" and row_acl[1] != "authorization_revoked" and "FS_ACL_EIO_BODY" in row_acl[2]
    # Once EIO clears, reply delivers cleanly.
    with closing(sqlite3.connect(fs_db)) as conn, conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='feishu:r305_acl_eio'")
    fs_delivered = feishu_ws._retry_pending_feishu_reply(
        settings=fs_settings,
        reply_fn=lambda **kw: fs_sends.append(kw) or {"code": 0, "data": {"message_id": "sent_fs_acl_1"}},
    )
    assert fs_delivered["ok"] is True and len(fs_sends) == 1

    # Confirmed ACL removal still revokes and scrubs immediately.
    fs_host.enqueue_reply(
        delivery_key="feishu:r305_acl_revoked",
        channel="feishu",
        payload={"message_id": "om_r305_acl", "reply_in_thread": False, "text": "FS_ACL_REVOKED_BODY"},
        authorization=fs_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    acl_env_file.write_text("OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_other\n", encoding="utf-8")
    fs_rev = feishu_ws._retry_pending_feishu_reply(
        settings=fs_settings,
        reply_fn=lambda **kw: fs_sends.append(kw) or {"code": 0, "data": {"message_id": "never"}},
    )
    assert fs_rev["reason"] == "authorization_blocked" and len(fs_sends) == 1
    with closing(sqlite3.connect(fs_db)) as conn:
        assert conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r305_acl_revoked'"
        ).fetchone() == ("terminal_failed", "authorization_revoked", "{}")


def test_r3_06_feishu_http_4xx_without_biz_code_terminates_and_scrubs_analysis(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.infrastructure.feishu_bitable import _classify_error

    audit_db = tmp_path / "r306.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r306",
        app_secret="sec_r306",
    )
    host = BotHostStore(audit_db)

    # 1. First-send /prompt hitting HTTP 413 (and 400/404/422) without Feishu biz code -> terminal_failed + '{}' immediately.
    for status_code in (400, 404, 413, 422):
        payload = _feishu_p2p_payload(text="/prompt 过大测试", message_id=f"om_r306_first_{status_code}")
        inb = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r306"},
        )
        err = _classify_error(http_status=status_code, body_text="", parsed=None, url="fake")
        rep = feishu_ws._maybe_reply(
            inbound=inb,
            settings=settings,
            reply_fn=lambda _err=err, **_kw: (_ for _ in ()).throw(_err),
        )
        assert rep["ok"] is False and rep["reason"] == "reply_failed", status_code
        with closing(sqlite3.connect(audit_db)) as conn:
            row = conn.execute(
                "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
                (rep["delivery_key"],),
            ).fetchone()
        assert row == ("terminal_failed", "terminal_delivery_error", "{}"), (status_code, row)

    # 2. Pending analysis recovery hitting HTTP 413 without biz code -> terminal_failed + '{}' immediately, 0 retries.
    req_rec = feishu_inbound.feishu_payload_to_inbound_request(
        _feishu_p2p_payload(text="/prompt 恢复413", message_id="om_r306_rec_413"),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": "app_r306"},
    )
    auth_rec = resolve_replay_authorization(req_rec)
    host.enqueue_reply(
        delivery_key="feishu:r306_rec_413",
        channel="feishu",
        payload={"message_id": "om_r306_rec_413", "reply_in_thread": False, "text": "REC_413_BODY"},
        authorization=auth_rec,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    err_413 = _classify_error(http_status=413, body_text="", parsed=None, url="fake")
    rec_out = feishu_ws._retry_pending_feishu_reply(
        settings=settings,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(err_413),
    )
    assert rec_out["ok"] is False
    with closing(sqlite3.connect(audit_db)) as conn:
        assert conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r306_rec_413'"
        ).fetchone() == ("terminal_failed", "terminal_delivery_error", "{}")

    # 3. 5xx control on analysis MUST still freeze as delivery_unknown.
    host.enqueue_reply(
        delivery_key="feishu:r306_rec_503",
        channel="feishu",
        payload={"message_id": "om_r306_rec_413", "reply_in_thread": False, "text": "REC_503_BODY"},
        authorization=auth_rec,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    err_503 = _classify_error(http_status=503, body_text="", parsed=None, url="fake")
    feishu_ws._retry_pending_feishu_reply(
        settings=settings,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(err_503),
    )
    with closing(sqlite3.connect(audit_db)) as conn:
        row_503 = conn.execute(
            "SELECT status, last_error FROM bot_reply_outbox WHERE delivery_key='feishu:r306_rec_503'"
        ).fetchone()
    assert row_503 == ("delivery_unknown", "delivery_outcome_unknown")


def test_r3_07_wechat_non_string_message_id_never_gets_direct_text(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    state_dir = tmp_path / "wx-r307"
    _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_1")

    # Every non-str or blank/missing message_id MUST fail native_message_id validation and NEVER get direct_text.
    bad_cases: list[tuple[str, dict[str, Any]]] = [
        ("dict", {"message_id": {}}),
        ("list", {"message_id": []}),
        ("bool_true", {"message_id": True}),
        ("bool_false", {"message_id": False}),
        ("int", {"message_id": 123}),
        ("empty_str", {"message_id": ""}),
        ("whitespace_str", {"message_id": "   "}),
        ("missing", {}),
        ("dict_with_fallback_id", {"message_id": {}, "id": "fallback_str"}),
    ]
    for label, id_fields in bad_cases:
        audit_db = tmp_path / f"r307_{label}.sqlite3"
        packet = {
            "from_user_id": "wx_u1",
            "context_token": "ctx_1",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/prompt 查风险"}}],
            **id_fields,
        }
        req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            packet,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            state_dir=str(state_dir),
        )
        assert req.native_message_id is None, label
        assert req.origin == "unknown", label
        if label in {"dict", "list", "bool_true", "bool_false"}:
            assert req.message_id is None, label
        res = handle_bot_request(req, allowed_senders="wechat:wx_u1")
        assert res["data"]["response_text"] == "", (label, res)
        assert res["data"]["decision"]["reason"] == "analysis_ignored", (label, res)

    # Positive control: native non-empty str message_id gets direct_text and returns PROMPT_NOT_OPEN_TEXT.
    ok_db = tmp_path / "r307_ok_str.sqlite3"
    ok_packet = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_1",
        "message_id": "wx_r307_str_ok",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查风险"}}],
    }
    ok_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        ok_packet,
        config_path=str(example_config_path),
        audit_db=str(ok_db),
        bot_config_path=str(bot_cfg),
        state_dir=str(state_dir),
    )
    assert ok_req.chat_kind == "private" and ok_req.origin == "direct_text" and ok_req.native_message_id == "wx_r307_str_ok"
    ok_res = handle_bot_request(ok_req, allowed_senders="wechat:wx_u1")
    assert ok_res["ok"] is True and ok_res["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT


# =============================================================================
# Stage 0b R4 Regression Guards (R4-01, R4-03, R4-05)
# =============================================================================


def test_r4_01_wechat_poll_pre_pull_snapshot_and_multi_message_rebind_isolation(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _make_route(state_dir: Path, *, ok: bool = True, binding_name: str = "primary") -> dict[str, Any]:
        if not ok:
            return {
                "ok": False,
                "provider": "feishu_app",
                "target": None,
                "notifications": {},
                "reason": "notification_route_not_wechat_clawbot",
            }
        return {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": f"wechat:default:{binding_name}",
            "notifications": {"wechat_clawbot_state_dir": str(state_dir)},
            "reason": "notification_route_ready",
        }

    def _seed_bindings(
        state_dir: Path,
        bindings: dict[str, dict[str, Any]],
        *,
        updated_at: str = "2026-12-18T00:00:00+00:00",
    ) -> WechatClawbotStateStore:
        store = WechatClawbotStateStore(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        store.save_state({"bot_token": "tok_r401", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
        store.save_bindings({"bindings": bindings, "updated_at_utc": updated_at})
        return store

    def _binding_entry(
        *,
        generation: str,
        context_token: str,
        bound_at: str,
        user_id: str = "wx_u1",
        chat_key: str | None = None,
    ) -> dict[str, Any]:
        return {
            "to_user_id": user_id,
            "context_token": context_token,
            "group_id": None,
            "chat_key": chat_key,
            "binding_generation": generation,
            "bound_at_utc": bound_at,
            "updated_at_utc": bound_at,
        }

    # R4-01a: Rebind after get_updates unpack, inside _resolve_binding_refresh_route (no post-adapt rebind).
    # Pre-pull snapshot MUST already hold bg_old, so old /prompt packet gets 0 sends and NEVER overwrites bg_new/ctx_new.
    sd_a = tmp_path / "wx-r401a"
    audit_a = tmp_path / "audit-r401a.sqlite3"
    store_a = _seed_bindings(
        sd_a,
        {"primary": _binding_entry(generation="bg_old", context_token="ctx_old_stored", bound_at="2026-12-18T00:00:00+00:00")},
    )
    pkt_a = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_old_msg",
        "message_id": "wx_r401a_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查一下"}}],
    }
    sent_a: list[dict[str, Any]] = []

    class _ClientA:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "msgs": [dict(pkt_a)]}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_a.append(kw)
            return {"ret": 0, "message_id": "must_not_send_a"}

    def _route_that_rebinds(**_kw: Any) -> dict[str, Any]:
        _seed_bindings(
            sd_a,
            {"primary": _binding_entry(generation="bg_new", context_token="ctx_new", bound_at="2026-12-18T00:01:00+00:00")},
            updated_at="2026-12-18T00:01:00+00:00",
        )
        return _make_route(sd_a)

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _route_that_rebinds)
        out_a = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_a),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_a),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientA,
        )
    assert out_a["data"]["reply_count"] == 0
    assert sent_a == []
    assert out_a["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_a["data"]["results"][0]["binding_refresh"]["updated_count"] == 0
    assert out_a["data"]["results"][0]["reply"]["reason"] == "authorization_blocked"
    after_a = store_a.load_bindings()["bindings"]["primary"]
    assert after_a["binding_generation"] == "bg_new"
    assert after_a["context_token"] == "ctx_new"
    with closing(sqlite3.connect(audit_a)) as conn:
        rows_a = conn.execute("SELECT status, last_error, payload_json FROM bot_reply_outbox").fetchall()
    assert rows_a
    for status, last_error, payload_json in rows_a:
        assert (status, last_error, payload_json) == ("terminal_failed", "authorization_revoked", "{}")

    # R4-01b: Single get_updates batch returns [/help, /prompt]; rebind happens inside msg #1's send_text_message.
    # Msg #1 sends before rebind; msg #2 MUST NOT borrow bg_new, MUST get 0 sends, and MUST NOT overwrite bg_new/ctx_new.
    sd_b = tmp_path / "wx-r401b"
    audit_b = tmp_path / "audit-r401b.sqlite3"
    store_b = _seed_bindings(
        sd_b,
        {"primary": _binding_entry(generation="bg_old", context_token="ctx_old_stored", bound_at="2026-12-18T00:00:00+00:00")},
    )
    pkt_b1 = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_old_msg_1",
        "message_id": "wx_r401b_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
    }
    pkt_b2 = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_old_msg_2",
        "message_id": "wx_r401b_m2",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查风险"}}],
    }
    sent_b: list[dict[str, Any]] = []

    class _ClientB:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "msgs": [dict(pkt_b1), dict(pkt_b2)]}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_b.append(dict(kw))
            if len(sent_b) == 1:
                _seed_bindings(
                    sd_b,
                    {"primary": _binding_entry(generation="bg_new", context_token="ctx_new", bound_at="2026-12-18T00:02:00+00:00")},
                    updated_at="2026-12-18T00:02:00+00:00",
                )
            return {"ret": 0, "message_id": f"sent_b_{len(sent_b)}"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_b))
        out_b = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_b),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_b),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientB,
        )
    assert out_b["data"]["update_count"] == 2
    assert out_b["data"]["reply_count"] == 1
    assert len(sent_b) == 1
    assert sent_b[0]["context_token"] == "ctx_old_msg_1"
    assert PROMPT_NOT_OPEN_TEXT not in sent_b[0]["text"]
    assert out_b["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_b["data"]["results"][1]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_b["data"]["results"][1]["binding_refresh"]["updated_count"] == 0
    assert out_b["data"]["results"][1]["reply"]["reason"] == "authorization_blocked"
    after_b = store_b.load_bindings()["bindings"]["primary"]
    assert after_b["binding_generation"] == "bg_new"
    assert after_b["context_token"] == "ctx_new"
    with closing(sqlite3.connect(audit_b)) as conn:
        rows_b = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE status != 'delivered'"
        ).fetchall()
    assert rows_b == [("terminal_failed", "authorization_revoked", "{}")]

    # Control 1: Missing notification route MUST NOT be treated as rebind; normal reply still succeeds,
    # while an actual rebind mid-batch STILL blocks msg #2 even without a notification route.
    sd_noroute = tmp_path / "wx-r401-noroute"
    _seed_bindings(
        sd_noroute,
        {"primary": _binding_entry(generation="bg_nr", context_token="ctx_nr", bound_at="2026-12-18T00:00:00+00:00")},
    )
    sent_nr: list[dict[str, Any]] = []

    class _ClientNoRoute:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_nr_msg",
                        "message_id": "wx_r401_nr_1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt 无通知路由对照"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_nr.append(dict(kw))
            return {"ret": 0, "message_id": "sent_nr_1"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_noroute, ok=False))
        out_nr = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_noroute),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(tmp_path / "audit-r401-noroute.sqlite3"),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientNoRoute,
        )
    assert out_nr["ok"] is True and out_nr["data"]["reply_count"] == 1 and len(sent_nr) == 1
    assert sent_nr[0]["text"] == PROMPT_NOT_OPEN_TEXT
    assert out_nr["data"]["results"][0]["binding_refresh"]["reason"] == "notification_route_not_wechat_clawbot"

    # Control 2: Multi-binding (chat_a & chat_b) + same-generation refresh:
    # Rebinding chat_b during msg #1 blocks chat_b's msg #2 while chat_a's msg #3 still sends cleanly.
    sd_mb = tmp_path / "wx-r401-mb"
    store_mb = _seed_bindings(
        sd_mb,
        {
            "a": _binding_entry(generation="bg_a", context_token="ctx_a", bound_at="2026-12-18T00:00:00+00:00", chat_key="chat_a"),
            "b": _binding_entry(generation="bg_b_old", context_token="ctx_b_old", bound_at="2026-12-18T00:00:01+00:00", chat_key="chat_b"),
        },
    )
    sent_mb: list[dict[str, Any]] = []

    class _ClientMB:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_b_msg_1",
                        "chat_key": "chat_b",
                        "message_id": "wx_r401_mb_1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
                    },
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_b_msg_2",
                        "chat_key": "chat_b",
                        "message_id": "wx_r401_mb_2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查b"}}],
                    },
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_a_msg_3",
                        "chat_key": "chat_a",
                        "message_id": "wx_r401_mb_3",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt 查a"}}],
                    },
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_mb.append(dict(kw))
            if len(sent_mb) == 1:
                current = store_mb.load_bindings()["bindings"]
                current["b"] = _binding_entry(
                    generation="bg_b_new",
                    context_token="ctx_b_new",
                    bound_at="2026-12-18T00:05:00+00:00",
                    chat_key="chat_b",
                )
                store_mb.save_bindings({"bindings": current, "updated_at_utc": "2026-12-18T00:05:00+00:00"})
            return {"ret": 0, "message_id": f"sent_mb_{len(sent_mb)}"}

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", lambda **_kw: _make_route(sd_mb, binding_name="a"))
        out_mb = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_mb),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(tmp_path / "audit-r401-mb.sqlite3"),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientMB,
        )
    assert out_mb["data"]["reply_count"] == 2
    assert [item["context_token"] for item in sent_mb] == ["ctx_b_msg_1", "ctx_a_msg_3"]
    assert out_mb["data"]["results"][1]["reply"]["reason"] == "authorization_blocked"
    assert out_mb["data"]["results"][2]["binding_refresh"]["reason"] == "refreshed_from_reply"
    after_mb = store_mb.load_bindings()["bindings"]
    assert after_mb["b"]["binding_generation"] == "bg_b_new" and after_mb["b"]["context_token"] == "ctx_b_new"
    assert after_mb["a"]["binding_generation"] == "bg_a" and after_mb["a"]["context_token"] == "ctx_a_msg_3"


def test_r4_03_feishu_before_send_auth_delay_crossing_ttl_blocks_transmission(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from datetime import datetime, timedelta, timezone
    from src.application.bot.control import policy as policy_mod

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _setup_pending_cancel_status(db_path: Path, msg_id: str) -> tuple[feishu_ws.FeishuWsSettings, str]:
        settings = feishu_ws.FeishuWsSettings(
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            app_id="app_r403",
            app_secret="sec_r403",
        )
        payload = _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id=msg_id)
        inbound = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r403"},
            execute_tool_fn=lambda tool, _args: build_response(tool_name=tool, ok=True, data={"summary": "R403_BODY"}),
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                policy_mod,
                "enforce_sender_allowed",
                lambda **_kw: (_ for _ in ()).throw(OSError(5, "transient auth EIO")),
            )
            first = feishu_ws._maybe_reply(
                inbound=inbound,
                settings=settings,
                reply_fn=lambda **_kw: {"code": 0, "data": {"message_id": "never"}},
            )
        assert first["ok"] is False and first["reason"] == "authorization_blocked"
        return settings, str(first["delivery_key"])

    # 1. Recovery path with 2.1s delay inside check_reply_authorization + real-clock purge_expired_replies (== 1):
    #    before_send MUST block AFTER auth returns, fake transport gets 0 transmissions, DB stays delivery_unknown/{}.
    db_rec_purge = tmp_path / "r403_rec_purge.sqlite3"
    settings_rec, key_rec = _setup_pending_cancel_status(db_rec_purge, "om_r403_rec_purge")
    t0 = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_rec_purge)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            ((t0 - timedelta(seconds=3598)).isoformat(), (t0 + timedelta(seconds=2)).isoformat(), (t0 - timedelta(seconds=1)).isoformat(), key_rec),
        )
    transmitted_rec: list[dict[str, Any]] = []
    purge_counts: list[int] = []
    orig_check_auth = feishu_ws.check_reply_authorization

    def _transport_rec_purge(**kw: Any) -> dict[str, Any]:
        def _slow_auth(*args: Any, **kwargs: Any) -> None:
            orig_check_auth(*args, **kwargs)
            time.sleep(2.1)
            purge_counts.append(BotHostStore(db_rec_purge).purge_expired_replies())

        with monkeypatch.context() as mp:
            mp.setattr(feishu_ws, "check_reply_authorization", _slow_auth)
            kw["before_send"]()
        transmitted_rec.append(kw)
        return {"code": 0, "data": {"message_id": "must_never_send"}}

    out_rec = feishu_ws._retry_pending_feishu_reply(settings=settings_rec, reply_fn=_transport_rec_purge)
    assert out_rec["ok"] is False
    assert purge_counts == [1]
    assert transmitted_rec == []
    with closing(sqlite3.connect(db_rec_purge)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_rec,),
        ).fetchone() == ("delivery_unknown", "{}")
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings_rec,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("must not redeliver")),
    )["reason"] == "outbox_empty"

    # 2. Recovery path with 2.1s delay inside check_reply_authorization WITHOUT concurrent purge:
    #    post-auth wall/monotonic clock check MUST still block with 0 transmissions and scrub payload.
    db_rec_nopurge = tmp_path / "r403_rec_nopurge.sqlite3"
    settings_np, key_np = _setup_pending_cancel_status(db_rec_nopurge, "om_r403_rec_nopurge")
    t1 = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_rec_nopurge)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            ((t1 - timedelta(seconds=3598)).isoformat(), (t1 + timedelta(seconds=2)).isoformat(), (t1 - timedelta(seconds=1)).isoformat(), key_np),
        )
    transmitted_np: list[dict[str, Any]] = []

    def _transport_rec_nopurge(**kw: Any) -> dict[str, Any]:
        def _slow_auth_only(*args: Any, **kwargs: Any) -> None:
            orig_check_auth(*args, **kwargs)
            time.sleep(2.1)

        with monkeypatch.context() as mp:
            mp.setattr(feishu_ws, "check_reply_authorization", _slow_auth_only)
            kw["before_send"]()
        transmitted_np.append(kw)
        return {"code": 0, "data": {"message_id": "must_never_send_np"}}

    out_np = feishu_ws._retry_pending_feishu_reply(settings=settings_np, reply_fn=_transport_rec_nopurge)
    assert out_np["ok"] is False
    assert transmitted_np == []
    with closing(sqlite3.connect(db_rec_nopurge)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_np,),
        ).fetchone() == ("terminal_failed", "{}")

    # 3. First-send (_maybe_reply) path with authorization delay crossing TTL (concurrent purge inside auth):
    db_first = tmp_path / "r403_first.sqlite3"
    settings_first = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(db_first),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r403",
        app_secret="sec_r403",
    )
    inb_first = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 首发授权跨TTL", message_id="om_r403_first"),
        config_path=str(example_config_path),
        audit_db=str(db_first),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_r403"},
    )
    transmitted_first: list[dict[str, Any]] = []
    first_purge_counts: list[int] = []

    def _transport_first(**kw: Any) -> dict[str, Any]:
        t_now = datetime.now(timezone.utc)
        with closing(sqlite3.connect(db_first)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=? WHERE status='delivering'",
                ((t_now - timedelta(seconds=3599)).isoformat(), (t_now + timedelta(seconds=1)).isoformat()),
            )

        def _slow_first_auth(*args: Any, **kwargs: Any) -> None:
            orig_check_auth(*args, **kwargs)
            time.sleep(1.1)
            first_purge_counts.append(BotHostStore(db_first).purge_expired_replies())

        with monkeypatch.context() as mp:
            mp.setattr(feishu_ws, "check_reply_authorization", _slow_first_auth)
            kw["before_send"]()
        transmitted_first.append(kw)
        return {"code": 0, "data": {"message_id": "must_never_send_first"}}

    out_first = feishu_ws._maybe_reply(inbound=inb_first, settings=settings_first, reply_fn=_transport_first)
    assert out_first["ok"] is False
    assert first_purge_counts == [1]
    assert transmitted_first == []
    with closing(sqlite3.connect(db_first)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (out_first["delivery_key"],),
        ).fetchone() == ("delivery_unknown", "{}")

    # 4. Control: authorization completes within TTL -> purge cleans 0, before_send passes, 1 transmission.
    db_ctrl = tmp_path / "r403_ctrl.sqlite3"
    settings_ctrl, key_ctrl = _setup_pending_cancel_status(db_ctrl, "om_r403_ctrl")
    t_ctrl = datetime.now(timezone.utc)
    with closing(sqlite3.connect(db_ctrl)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            ((t_ctrl - timedelta(seconds=3595)).isoformat(), (t_ctrl + timedelta(seconds=5)).isoformat(), (t_ctrl - timedelta(seconds=1)).isoformat(), key_ctrl),
        )
    transmitted_ctrl: list[dict[str, Any]] = []

    def _transport_ctrl(**kw: Any) -> dict[str, Any]:
        def _fast_auth(*args: Any, **kwargs: Any) -> None:
            orig_check_auth(*args, **kwargs)
            assert BotHostStore(db_ctrl).purge_expired_replies() == 0

        with monkeypatch.context() as mp:
            mp.setattr(feishu_ws, "check_reply_authorization", _fast_auth)
            kw["before_send"]()
        transmitted_ctrl.append(kw)
        return {"code": 0, "data": {"message_id": "sent_ctrl_1"}}

    out_ctrl = feishu_ws._retry_pending_feishu_reply(settings=settings_ctrl, reply_fn=_transport_ctrl)
    assert out_ctrl["ok"] is True and out_ctrl["reason"] == "sent" and len(transmitted_ctrl) == 1


def test_r4_05_feishu_cli_bootstrapped_acl_second_read_eio_preserves_source(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import os
    from src.application.settings import effective as effective_mod
    from src.interfaces.cli.command_environment import command_environment

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    acl_env_file = tmp_path / "feishu-cli-acl.env"
    acl_env_file.write_text(
        "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_1\nOM_FEISHU_BOT_APP_ID=app_r405\n",
        encoding="utf-8",
    )
    fs_db = tmp_path / "r405_fs.sqlite3"

    # Seed pending analysis reply for ou_1.
    fs_req = feishu_inbound.feishu_payload_to_inbound_request(
        _feishu_p2p_payload(text="/prompt cli acl eio", message_id="om_r405_1"),
        config_path=str(example_config_path),
        audit_db=str(fs_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": "app_r405"},
    )
    fs_auth = resolve_replay_authorization(fs_req)
    fs_host = BotHostStore(fs_db)
    fs_host.enqueue_reply(
        delivery_key="feishu:r405_eio_keep",
        channel="feishu",
        payload={"message_id": "om_r405_1", "reply_in_thread": False, "text": "R405_KEEP_BODY"},
        authorization=fs_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )

    orig_read_env = effective_mod._read_env_file

    def _run_transport_with_guard(sent_list: list[dict[str, Any]], label: str) -> Any:
        def _reply(**kw: Any) -> dict[str, Any]:
            kw["before_send"]()
            sent_list.append(dict(kw))
            return {"code": 0, "data": {"message_id": f"sent_{label}"}}

        return _reply

    # 1. CLI command_environment imports ou_1 from --env-file; build_feishu_ws_settings hits EIO on 2nd read.
    #    - validate_for_serve() succeeds
    #    - while EIO persists: _retry_pending_feishu_reply defers as temporary_unavailable (0 sends, NOT revoked)
    #    - once EIO clears and ACL file stays ou_1: pending row sends cleanly
    #    - once ACL file changes to ou_other: revocation takes effect (0 sends, scrubbed immediately)
    with monkeypatch.context() as mp:
        mp.delenv("OM_FEISHU_BOT_ALLOWED_OPEN_IDS", raising=False)
        mp.delenv("OM_FEISHU_BOT_USER_OPEN_ID", raising=False)
        mp.delenv("OM_ENV_FILE", raising=False)
        mp.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_r405")
        argv = [
            "inbound",
            "feishu-ws",
            "--env-file",
            str(acl_env_file),
            "--audit-db",
            str(fs_db),
            "--config-path",
            str(example_config_path),
            "--bot-config",
            str(bot_cfg),
        ]
        with command_environment(argv, repo_root=tmp_path, discover_local=False):
            assert os.environ.get("OM_FEISHU_BOT_ALLOWED_OPEN_IDS") == "ou_1"
            eio_hits = 0

            def _eio_on_acl(path: Path) -> Any:
                nonlocal eio_hits
                if path.resolve() == acl_env_file.resolve():
                    eio_hits += 1
                    raise OSError(errno.EIO, "Input/output error", str(path))
                return orig_read_env(path)

            with monkeypatch.context() as mp_eio:
                mp_eio.setattr(effective_mod, "_read_env_file", _eio_on_acl)
                settings = feishu_ws.build_feishu_ws_settings(
                    config_path=str(example_config_path),
                    bot_config_path=str(bot_cfg),
                    audit_db=str(fs_db),
                    environ=os.environ,
                    env_file=acl_env_file,
                )
                assert eio_hits >= 1
                settings.validate_for_serve()

                # 1a. While EIO persists, MUST defer without sending or revoking.
                hits_before_retry = eio_hits
                sent_eio: list[dict[str, Any]] = []
                res_eio = feishu_ws._retry_pending_feishu_reply(
                    settings=settings,
                    reply_fn=_run_transport_with_guard(sent_eio, "eio"),
                )
                assert res_eio["reason"] == "authorization_blocked"
                assert sent_eio == []
                assert eio_hits > hits_before_retry
                with closing(sqlite3.connect(fs_db)) as conn:
                    row_eio = conn.execute(
                        "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r405_eio_keep'"
                    ).fetchone()
                assert row_eio[0] == "pending" and row_eio[1] != "authorization_revoked" and "R405_KEEP_BODY" in row_eio[2]

            # 1b. EIO recovers, file still has ou_1 -> delivers cleanly.
            with closing(sqlite3.connect(fs_db)) as conn, conn:
                conn.execute(
                    "UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='feishu:r405_eio_keep'"
                )
            sent_recover: list[dict[str, Any]] = []
            assert settings.current_allowed_senders() == "feishu:ou_1"
            res_rec = feishu_ws._retry_pending_feishu_reply(
                settings=settings,
                reply_fn=_run_transport_with_guard(sent_recover, "recover"),
            )
            assert res_rec["ok"] is True and res_rec["reason"] == "sent" and len(sent_recover) == 1

            # 1c. Exact one-shot EIO on build_feishu_ws_settings followed by revocation to ou_other -> 0 sends, scrubbed.
            oneshot_hits = 0

            def _eio_once_on_acl(path: Path) -> Any:
                nonlocal oneshot_hits
                if path.resolve() == acl_env_file.resolve() and oneshot_hits == 0:
                    oneshot_hits += 1
                    raise OSError(errno.EIO, "Input/output error", str(path))
                return orig_read_env(path)

            with monkeypatch.context() as mp_once:
                mp_once.setattr(effective_mod, "_read_env_file", _eio_once_on_acl)
                settings_once = feishu_ws.build_feishu_ws_settings(
                    config_path=str(example_config_path),
                    bot_config_path=str(bot_cfg),
                    audit_db=str(fs_db),
                    environ=os.environ,
                    env_file=acl_env_file,
                )
            assert oneshot_hits == 1
            settings_once.validate_for_serve()

            fs_host.enqueue_reply(
                delivery_key="feishu:r405_revoked",
                channel="feishu",
                payload={"message_id": "om_r405_1", "reply_in_thread": False, "text": "R405_REVOKED_BODY"},
                authorization=fs_auth,
                reply_route=ANALYSIS_REPLY_ROUTE,
            )
            acl_env_file.write_text(
                "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_other\nOM_FEISHU_BOT_APP_ID=app_r405\n",
                encoding="utf-8",
            )
            assert settings_once.current_allowed_senders() == "feishu:ou_other"
            assert settings.current_allowed_senders() == "feishu:ou_other"
            sent_revoked: list[dict[str, Any]] = []
            res_rev = feishu_ws._retry_pending_feishu_reply(
                settings=settings_once,
                reply_fn=_run_transport_with_guard(sent_revoked, "revoked"),
            )
            assert res_rev["reason"] == "authorization_blocked" and sent_revoked == []
            with closing(sqlite3.connect(fs_db)) as conn:
                assert conn.execute(
                    "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r405_revoked'"
                ).fetchone() == ("terminal_failed", "authorization_revoked", "{}")

    # 2. Control: systemd-injected process ACL with unreadable ordinary env file MUST remain unaffected.
    unreadable_env = tmp_path / "systemd-ordinary.env"
    unreadable_env.write_text("OM_INBOUND_REQUIRE_ALLOWLIST=1\n", encoding="utf-8")
    read_attempts: list[Path] = []

    def _deny_ordinary(path: Path) -> Any:
        if path.resolve() == unreadable_env.resolve():
            read_attempts.append(path)
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return orig_read_env(path)

    with monkeypatch.context() as mp:
        mp.setattr(effective_mod, "_read_env_file", _deny_ordinary)
        mp.setenv("OM_ENV_FILE", str(unreadable_env))
        mp.setenv("OM_FEISHU_BOT_ALLOWED_OPEN_IDS", "ou_systemd")
        mp.setenv("OM_FEISHU_BOT_APP_ID", "app_r405")
        mp.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_r405")
        systemd_settings = feishu_ws.build_feishu_ws_settings(
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(fs_db),
            environ=os.environ,
        )
        assert set(p.resolve() for p in read_attempts) == {unreadable_env.resolve()}
        read_attempts.clear()
        assert systemd_settings.allowed_senders == "feishu:ou_systemd"
        assert systemd_settings.current_allowed_senders() == "feishu:ou_systemd"
        assert read_attempts == []


# =============================================================================
# Stage 0b R5 Regression Guards (R5-01, R5-03, R5-05)
# =============================================================================


def test_r5_01_wechat_pre_snapshot_eio_empty_snapshot_and_cross_dir_route(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    from src.application.channels.wechat_clawbot.state import resolve_wechat_clawbot_state_dir
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _binding_entry(
        *,
        generation: str,
        context_token: str,
        bound_at: str,
        user_id: str = "wx_u1",
        chat_key: str | None = None,
    ) -> dict[str, Any]:
        return {
            "to_user_id": user_id,
            "context_token": context_token,
            "group_id": None,
            "chat_key": chat_key,
            "binding_generation": generation,
            "bound_at_utc": bound_at,
            "updated_at_utc": bound_at,
        }

    def _seed_store(
        state_dir: Path,
        bindings: dict[str, dict[str, Any]],
        *,
        updated_at: str = "2026-12-18T00:00:00+00:00",
        cursor: str = "0",
    ) -> WechatClawbotStateStore:
        store = WechatClawbotStateStore(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        store.save_state({"bot_token": "tok_r501", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": cursor})
        store.save_bindings({"bindings": bindings, "updated_at_utc": updated_at})
        return store

    # Scenario A: First Path.read_text on store_a.bindings_path raises OSError(5) (EIO), subsequent reads succeed.
    # MUST fail-closed BEFORE get_updates (0 pulls, 0 sends, cursor preserved, bindings untouched).
    sd_a = tmp_path / "wx-r501a"
    audit_a = tmp_path / "audit-r501a.sqlite3"
    store_a = _seed_store(
        sd_a,
        {"primary": _binding_entry(generation="bg_old", context_token="ctx_old_stored", bound_at="2026-12-18T00:00:00+00:00")},
    )
    get_updates_calls_a: list[str] = []
    sent_a: list[dict[str, Any]] = []

    class _ClientA:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            get_updates_calls_a.append(get_updates_buf)
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_old_msg",
                        "message_id": "wx_r501a_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt EIO旧包"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_a.append(dict(kw))
            return {"ret": 0, "message_id": "must_not_send_r501a"}

    orig_read_text = Path.read_text
    eio_triggered = False

    def _eio_once(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal eio_triggered
        if not eio_triggered and self.resolve() == store_a.bindings_path.resolve():
            eio_triggered = True
            raise OSError(errno.EIO, "Input/output error", str(self))
        return orig_read_text(self, *args, **kwargs)

    def _route_rebind_a(**_kw: Any) -> dict[str, Any]:
        _seed_store(
            sd_a,
            {"primary": _binding_entry(generation="bg_new", context_token="ctx_new", bound_at="2026-12-18T00:01:00+00:00")},
            updated_at="2026-12-18T00:01:00+00:00",
        )
        return {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": "wechat:default:primary",
            "notifications": {"wechat_clawbot_state_dir": str(sd_a)},
            "reason": "notification_route_ready",
        }

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", _eio_once)
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _route_rebind_a)
        out_a = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_a),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_a),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientA,
        )
    assert eio_triggered is True
    assert out_a["ok"] is False
    assert out_a["error"]["code"] == "BINDING_SNAPSHOT_FAILED"
    assert out_a["data"]["update_count"] == 0
    assert out_a["data"]["reply_count"] == 0
    assert out_a["data"]["cursor_updated"] is False
    assert get_updates_calls_a == []
    assert sent_a == []
    assert store_a.load_state()["get_updates_buf"] == "0"
    assert store_a.load_bindings()["bindings"]["primary"]["context_token"] == "ctx_old_stored"

    # Scenario B: Pre-poll bindings are empty ({}), message is deterministic /help,
    # binding bg_new/ctx_new is created during route resolution.
    # MUST block on first send, MUST NOT overwrite bg_new, MUST NOT enqueue into outbox,
    # and subsequent _retry_pending_wechat_reply MUST send 0 times.
    sd_b = tmp_path / "wx-r501b"
    audit_b = tmp_path / "audit-r501b.sqlite3"
    store_b = _seed_store(sd_b, {})
    sent_b: list[dict[str, Any]] = []

    class _ClientB:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_old_msg",
                        "message_id": "wx_r501b_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_b.append(dict(kw))
            return {"ret": 0, "message_id": "must_not_send_r501b"}

    def _route_create_binding_b(**_kw: Any) -> dict[str, Any]:
        _seed_store(
            sd_b,
            {"primary": _binding_entry(generation="bg_new", context_token="ctx_new", bound_at="2026-12-18T00:02:00+00:00")},
            updated_at="2026-12-18T00:02:00+00:00",
        )
        return {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": "wechat:default:primary",
            "notifications": {"wechat_clawbot_state_dir": str(sd_b)},
            "reason": "notification_route_ready",
        }

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _route_create_binding_b)
        out_b = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_b),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_b),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientB,
        )
    assert out_b["data"]["reply_count"] == 0
    assert sent_b == []
    assert out_b["data"]["results"][0]["reply"]["reason"] == "authorization_blocked"
    assert out_b["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_b["data"]["results"][0]["binding_refresh"]["updated_count"] == 0
    after_b = store_b.load_bindings()["bindings"]["primary"]
    assert after_b["binding_generation"] == "bg_new" and after_b["context_token"] == "ctx_new"
    with closing(sqlite3.connect(audit_b)) as conn:
        has_outbox = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_reply_outbox'"
        ).fetchone()
        outbox_rows_b = (
            conn.execute("SELECT status, delivery_key FROM bot_reply_outbox").fetchall()
            if has_outbox
            else []
        )
    assert outbox_rows_b == []
    retry_b = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(audit_b),
        client=_ClientB(),
        reply_enabled=True,
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(store_b.state_dir.resolve()),
    )
    assert retry_b["reason"] == "outbox_empty"
    assert sent_b == []

    # Control B: Genuinely unbound deterministic /help (empty before AND after pull) still sends cleanly.
    sd_unbound = tmp_path / "wx-r501-unbound"
    audit_unbound = tmp_path / "audit-r501-unbound.sqlite3"
    _seed_store(sd_unbound, {})
    sent_unbound: list[dict[str, Any]] = []

    class _ClientUnbound(_ClientB):
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_unbound.append(dict(kw))
            return {"ret": 0, "message_id": "sent_unbound_1"}

    with monkeypatch.context() as mp:
        mp.setattr(
            wechat_inbound,
            "_resolve_binding_refresh_route",
            lambda **_kw: {
                "ok": False,
                "provider": None,
                "target": None,
                "notifications": {},
                "reason": "notification_route_not_wechat_clawbot",
            },
        )
        out_unbound = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_unbound),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_unbound),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientUnbound,
        )
    assert out_unbound["ok"] is True and out_unbound["data"]["reply_count"] == 1 and len(sent_unbound) == 1

    # Scenario C: Cross-directory notification route (poll uses default dir A without state_dir;
    # notification config points wechat_clawbot_state_dir to dir B, which is rebound while loading route).
    # A MUST send its own reply cleanly, while B MUST NOT be overwritten with A's ctx_old_msg.
    base_c = tmp_path / "base-r501c"
    dir_a = resolve_wechat_clawbot_state_dir(base=base_c, label="default")
    dir_b = tmp_path / "wx-r501c-dir-b"
    audit_c = tmp_path / "audit-r501c.sqlite3"
    store_dir_a = _seed_store(
        dir_a,
        {"primary": _binding_entry(generation="bg_a", context_token="ctx_a_stored", bound_at="2026-12-18T00:00:00+00:00")},
    )
    store_dir_b = _seed_store(
        dir_b,
        {"primary": _binding_entry(generation="bg_b_old", context_token="ctx_b_old", bound_at="2026-12-18T00:00:00+00:00")},
    )
    cfg_c_data = json.loads(example_config_path.read_text(encoding="utf-8"))
    cfg_c_data.pop("channels", None)
    cfg_c_data["notifications"] = {
        "enabled": True,
        "provider": "wechat_clawbot",
        "target": "wechat:default:primary",
        "wechat_clawbot_state_dir": str(dir_b),
    }
    cfg_c_path = tmp_path / "config-r501c.json"
    cfg_c_path.write_text(json.dumps(cfg_c_data), encoding="utf-8")
    sent_c: list[dict[str, Any]] = []

    class _ClientC:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_old_msg",
                        "message_id": "wx_r501c_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_c.append(dict(kw))
            return {"ret": 0, "message_id": "sent_c_1"}

    orig_load_runtime_config = wechat_inbound.load_runtime_config
    rebound_b_once = False

    def _load_cfg_rebind_b(*args: Any, **kwargs: Any) -> Any:
        nonlocal rebound_b_once
        if not rebound_b_once:
            rebound_b_once = True
            _seed_store(
                dir_b,
                {"primary": _binding_entry(generation="bg_b_new", context_token="ctx_b_new", bound_at="2026-12-18T00:03:00+00:00")},
                updated_at="2026-12-18T00:03:00+00:00",
            )
        return orig_load_runtime_config(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(wechat_inbound, "load_runtime_config", _load_cfg_rebind_b)
        out_c = wechat_inbound.poll_wechat_clawbot_once(
            base=base_c,
            state_dir=None,
            config_path=str(cfg_c_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_c),
            allowed_senders="wechat:wx_u1",
            client_factory=_ClientC,
        )
    assert rebound_b_once is True
    assert out_c["ok"] is True
    assert out_c["data"]["reply_count"] == 1
    assert len(sent_c) == 1
    assert out_c["data"]["results"][0]["binding_refresh"]["updated_count"] == 0
    assert out_c["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    after_b_c = store_dir_b.load_bindings()["bindings"]["primary"]
    assert after_b_c["binding_generation"] == "bg_b_new"
    assert after_b_c["context_token"] == "ctx_b_new"
    assert store_dir_a.load_bindings()["bindings"]["primary"]["binding_generation"] == "bg_a"


def test_r5_03_sqlite_lock_wait_crossing_ttl_blocks_transmission_both_channels(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from datetime import datetime, timedelta, timezone
    from src.application.bot.control import policy as policy_mod
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _setup_feishu_pending(db_path: Path, msg_id: str) -> tuple[feishu_ws.FeishuWsSettings, str]:
        settings = feishu_ws.FeishuWsSettings(
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            app_id="app_r503",
            app_secret="sec_r503",
        )
        inbound = feishu_inbound.handle_feishu_payload(
            _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id=msg_id),
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r503"},
            execute_tool_fn=lambda tool, _args: build_response(tool_name=tool, ok=True, data={"summary": "R503_BODY"}),
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                policy_mod,
                "enforce_sender_allowed",
                lambda **_kw: (_ for _ in ()).throw(OSError(5, "transient auth EIO")),
            )
            first = feishu_ws._maybe_reply(
                inbound=inbound,
                settings=settings,
                reply_fn=lambda **_kw: {"code": 0, "data": {"message_id": "never"}},
            )
        assert first["ok"] is False and first["reason"] == "authorization_blocked"
        return settings, str(first["delivery_key"])

    def _acquire_exclusive_lock_with_timer(db_path: Path, hold_sec: float) -> tuple[threading.Event, list[BaseException]]:
        # Use a dedicated worker thread for the second SQLite connection so BEGIN/ROLLBACK run on the same thread.
        locked = threading.Event()
        released = threading.Event()
        errors: list[BaseException] = []

        def _holder() -> None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(db_path, isolation_level=None)
                conn.execute("BEGIN EXCLUSIVE")
                locked.set()
                released.wait(timeout=hold_sec)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                errors.append(exc)
                locked.set()
            finally:
                if conn is not None:
                    conn.close()
                released.set()

        t = threading.Thread(target=_holder, daemon=True)
        t.start()
        assert locked.wait(timeout=2.0), "failed to acquire exclusive SQLite lock"
        return released, errors

    # 1. Feishu recovery: real SQLite BEGIN EXCLUSIVE lock held 0.74s across a 0.42s remaining TTL.
    #    No clock, authorization, or verify_reply_claim_ready monkeypatching.
    #    MUST block with 0 transmissions and scrub row to terminal_failed/{}.
    db_fs_cross = tmp_path / "r503_feishu_lock_cross.sqlite3"
    settings_cross, key_cross = _setup_feishu_pending(db_fs_cross, "om_r503_cross")
    with closing(sqlite3.connect(db_fs_cross)) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(journal_mode).lower() == "delete"
    t0 = datetime.now(timezone.utc)
    expires_cross = t0 + timedelta(seconds=0.42)
    with closing(sqlite3.connect(db_fs_cross)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            (
                (expires_cross - timedelta(hours=1)).isoformat(),
                expires_cross.isoformat(),
                (t0 - timedelta(seconds=1)).isoformat(),
                key_cross,
            ),
        )
    transmitted_cross: list[dict[str, Any]] = []
    lock_errors_cross: list[BaseException] = []

    def _transport_fs_cross(**kw: Any) -> dict[str, Any]:
        released, errs = _acquire_exclusive_lock_with_timer(db_fs_cross, 0.74)
        try:
            kw["before_send"]()
        finally:
            released.wait(timeout=2.0)
            lock_errors_cross.extend(errs)
        transmitted_cross.append(dict(kw))
        return {"code": 0, "data": {"message_id": "must_never_send_r503"}}

    out_cross = feishu_ws._retry_pending_feishu_reply(settings=settings_cross, reply_fn=_transport_fs_cross)
    assert lock_errors_cross == []
    assert out_cross["ok"] is False
    assert transmitted_cross == []
    with closing(sqlite3.connect(db_fs_cross)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_cross,),
        ).fetchone() == ("terminal_failed", "{}")

    # 2. Feishu recovery control: real SQLite BEGIN EXCLUSIVE lock held 0.25s with 3.0s remaining TTL.
    #    MUST NOT cross TTL -> sends 1 time cleanly.
    db_fs_ok = tmp_path / "r503_feishu_lock_ok.sqlite3"
    settings_ok, key_ok = _setup_feishu_pending(db_fs_ok, "om_r503_ok")
    t1 = datetime.now(timezone.utc)
    expires_ok = t1 + timedelta(seconds=3.0)
    with closing(sqlite3.connect(db_fs_ok)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            (
                (expires_ok - timedelta(hours=1)).isoformat(),
                expires_ok.isoformat(),
                (t1 - timedelta(seconds=1)).isoformat(),
                key_ok,
            ),
        )
    transmitted_ok: list[dict[str, Any]] = []
    lock_errors_ok: list[BaseException] = []

    def _transport_fs_ok(**kw: Any) -> dict[str, Any]:
        released, errs = _acquire_exclusive_lock_with_timer(db_fs_ok, 0.25)
        try:
            kw["before_send"]()
        finally:
            released.wait(timeout=2.0)
            lock_errors_ok.extend(errs)
        transmitted_ok.append(dict(kw))
        return {"code": 0, "data": {"message_id": "sent_r503_ok"}}

    out_ok = feishu_ws._retry_pending_feishu_reply(settings=settings_ok, reply_fn=_transport_fs_ok)
    assert lock_errors_ok == []
    assert out_ok["ok"] is True and out_ok["reason"] == "sent" and len(transmitted_ok) == 1

    # 3. WeChat recovery: real SQLite BEGIN EXCLUSIVE lock held 0.74s across a 0.42s remaining TTL.
    #    MUST block before send_text_message with 0 transmissions and scrub row to terminal_failed/{}.
    sd_wx = tmp_path / "wx-r503"
    sd_wx.mkdir(parents=True, exist_ok=True)
    store_wx = WechatClawbotStateStore(sd_wx)
    store_wx.save_bindings(
        {
            "bindings": {
                "primary": {
                    "to_user_id": "wx_u1",
                    "context_token": "ctx_r503",
                    "group_id": None,
                    "chat_key": None,
                    "binding_generation": "bg_r503",
                    "bound_at_utc": "2026-12-18T00:00:00+00:00",
                    "updated_at_utc": "2026-12-18T00:00:00+00:00",
                }
            },
            "updated_at_utc": "2026-12-18T00:00:00+00:00",
        }
    )
    db_wx = tmp_path / "r503_wechat_lock_cross.sqlite3"
    wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
        {
            "from_user_id": "wx_u1",
            "context_token": "ctx_r503",
            "message_id": "wx_r503_m1",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/prompt 微信等锁跨TTL"}}],
        },
        base=tmp_path,
        state_dir=str(sd_wx),
        config_path=str(example_config_path),
        audit_db=str(db_wx),
        bot_config_path=str(bot_cfg),
    )
    wx_auth = resolve_replay_authorization(wx_req)
    BotHostStore(db_wx).enqueue_reply(
        delivery_key="wechat:r503_lock_cross",
        channel="wechat",
        payload={
            "to_user_id": "wx_u1",
            "context_token": "ctx_r503",
            "group_id": None,
            "chat_key": None,
            "text": "WX_R503_BODY",
        },
        authorization=wx_auth,
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    t_wx = datetime.now(timezone.utc)
    expires_wx = t_wx + timedelta(seconds=0.42)
    with closing(sqlite3.connect(db_wx)) as conn, conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
            (
                (expires_wx - timedelta(hours=1)).isoformat(),
                expires_wx.isoformat(),
                (t_wx - timedelta(seconds=1)).isoformat(),
                "wechat:r503_lock_cross",
            ),
        )
    sent_wx: list[dict[str, Any]] = []
    lock_errors_wx: list[BaseException] = []
    wx_lock_calls = 0
    wx_released_events: list[threading.Event] = []

    def _wx_allowlist_that_locks_on_pre_send() -> str:
        nonlocal wx_lock_calls
        wx_lock_calls += 1
        # Call #1 is inside claim_reply; call #2 is the post-claim pre-send authorize right before _verify_wechat_reply_send_ready.
        if wx_lock_calls == 2:
            rel, errs = _acquire_exclusive_lock_with_timer(db_wx, 0.74)
            wx_released_events.append(rel)
            lock_errors_wx.extend(errs)
        return "wechat:wx_u1"

    class _WxClient:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_wx.append(dict(kw))
            return {"ret": 0, "message_id": "must_never_send_wx_r503"}

    try:
        out_wx = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx),
            client=_WxClient(),
            reply_enabled=True,
            allowed_senders_fn=_wx_allowlist_that_locks_on_pre_send,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
        )
    finally:
        for rel in wx_released_events:
            rel.wait(timeout=2.0)
    assert lock_errors_wx == []
    assert wx_lock_calls == 2
    assert out_wx["ok"] is False
    assert out_wx["reason"] == "reply_payload_expired"
    assert sent_wx == []
    with closing(sqlite3.connect(db_wx)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            ("wechat:r503_lock_cross",),
        ).fetchone() == ("terminal_failed", "{}")


def test_r5_05_relative_env_file_across_cwd_preserves_acl_source_revocation_and_eio(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import os
    from src.application.settings import effective as effective_mod
    from src.interfaces.cli import main as cli_main_mod

    tmp_repo = tmp_path / "repo"
    tmp_repo.mkdir()
    other_cwd = tmp_path / "empty-cwd"
    other_cwd.mkdir()
    third_cwd = tmp_path / "third-empty-cwd"
    third_cwd.mkdir()

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    rel_env_name = "feishu-cli-acl.env"
    acl_env_file = tmp_repo / rel_env_name
    acl_env_file.write_text(
        "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_1\nOM_FEISHU_BOT_APP_ID=app_r505\n",
        encoding="utf-8",
    )
    assert not (other_cwd / rel_env_name).exists()

    def _seed_pending_analysis(db_path: Path, delivery_key: str, body: str) -> None:
        req = feishu_inbound.feishu_payload_to_inbound_request(
            _feishu_p2p_payload(text="/prompt relative env acl", message_id="om_r505_1"),
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": "app_r505"},
        )
        auth = resolve_replay_authorization(req)
        BotHostStore(db_path).enqueue_reply(
            delivery_key=delivery_key,
            channel="feishu",
            payload={"message_id": "om_r505_1", "reply_in_thread": False, "text": body},
            authorization=auth,
            reply_route=ANALYSIS_REPLY_ROUTE,
        )

    def _transport(sent_list: list[dict[str, Any]], label: str) -> Any:
        def _reply(**kw: Any) -> dict[str, Any]:
            kw["before_send"]()
            sent_list.append(dict(kw))
            return {"code": 0, "data": {"message_id": f"sent_{label}"}}

        return _reply

    # 1. Exact CLI repro: cli.main(argv, discover_local=True) run from empty other_cwd with relative
    #    --env-file feishu-cli-acl.env (resolved under repo_base). After validate_for_serve() and another
    #    cwd change to third_cwd, changing file to ou_other MUST revoke with 0 sends & scrub payload.
    db_revoke = tmp_path / "r505_revoke.sqlite3"
    _seed_pending_analysis(db_revoke, "feishu:r505_revoke", "R505_REVOKE_BODY")
    sent_revoke: list[dict[str, Any]] = []
    observed_revoke: dict[str, Any] = {}

    def _serve_revoke(settings: feishu_ws.FeishuWsSettings, **_kw: Any) -> None:
        settings.validate_for_serve()
        assert settings.current_allowed_senders() == "feishu:ou_1"
        os.chdir(third_cwd)
        acl_env_file.write_text(
            "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_other\nOM_FEISHU_BOT_APP_ID=app_r505\n",
            encoding="utf-8",
        )
        observed_revoke["after_edit"] = settings.current_allowed_senders()
        observed_revoke["retry"] = feishu_ws._retry_pending_feishu_reply(
            settings=settings,
            reply_fn=_transport(sent_revoke, "revoke"),
        )

    env_before = dict(os.environ)
    sources_before = effective_mod.snapshot_bootstrapped_env_file_sources()
    with monkeypatch.context() as mp:
        mp.chdir(other_cwd)
        mp.delenv("OM_FEISHU_BOT_ALLOWED_OPEN_IDS", raising=False)
        mp.delenv("OM_FEISHU_BOT_USER_OPEN_ID", raising=False)
        mp.delenv("OM_ENV_FILE", raising=False)
        mp.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_r505")
        mp.setattr(cli_main_mod, "repo_base", lambda: tmp_repo)
        mp.setattr(cli_main_mod, "serve_feishu_ws", _serve_revoke)
        rc = cli_main_mod.main(
            [
                "inbound",
                "feishu-ws",
                "--env-file",
                rel_env_name,
                "--config-path",
                str(example_config_path),
                "--bot-config",
                str(bot_cfg),
                "--audit-db",
                str(db_revoke),
            ],
            discover_local=True,
        )
    assert rc == 0
    assert observed_revoke["after_edit"] == "feishu:ou_other"
    assert observed_revoke["retry"]["reason"] == "authorization_blocked"
    assert sent_revoke == []
    with closing(sqlite3.connect(db_revoke)) as conn:
        assert conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r505_revoke'"
        ).fetchone() == ("terminal_failed", "authorization_revoked", "{}")
    assert dict(os.environ) == env_before
    assert effective_mod.snapshot_bootstrapped_env_file_sources() == sources_before

    # 2. Relative --env-file from different cwd with EIO on 2nd read inside build_feishu_ws_settings:
    #    - while EIO persists -> temporary_unavailable (pending, body preserved, 0 sends)
    #    - after EIO clears with ou_1 -> sends 1
    #    - after file changes to ou_other -> revoked (0 sends, scrubbed)
    acl_env_file.write_text(
        "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_1\nOM_FEISHU_BOT_APP_ID=app_r505\n",
        encoding="utf-8",
    )
    db_eio = tmp_path / "r505_eio.sqlite3"
    _seed_pending_analysis(db_eio, "feishu:r505_eio", "R505_EIO_BODY")
    orig_read_env = effective_mod._read_env_file
    read_calls = 0
    inject_eio = True
    sent_eio: list[dict[str, Any]] = []
    sent_eio_recover: list[dict[str, Any]] = []
    sent_eio_revoke: list[dict[str, Any]] = []

    def _eio_after_bootstrap(path: Path) -> Any:
        nonlocal read_calls
        if path.resolve() == acl_env_file.resolve():
            read_calls += 1
            if read_calls >= 2 and inject_eio:
                raise OSError(errno.EIO, "Input/output error", str(path))
        return orig_read_env(path)

    def _serve_eio(settings: feishu_ws.FeishuWsSettings, **_kw: Any) -> None:
        nonlocal inject_eio
        settings.validate_for_serve()
        os.chdir(third_cwd)
        # While EIO persists: MUST defer as temporary_unavailable (pending, body intact, 0 sends).
        res_defer = feishu_ws._retry_pending_feishu_reply(
            settings=settings,
            reply_fn=_transport(sent_eio, "eio"),
        )
        assert res_defer["reason"] == "authorization_blocked"
        assert sent_eio == []
        with closing(sqlite3.connect(db_eio)) as conn:
            row = conn.execute(
                "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r505_eio'"
            ).fetchone()
        assert row[0] == "pending" and row[1] != "authorization_revoked" and "R505_EIO_BODY" in row[2]

        # Clear EIO with ou_1 intact -> delivers cleanly.
        inject_eio = False
        with closing(sqlite3.connect(db_eio)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE delivery_key='feishu:r505_eio'"
            )
        assert settings.current_allowed_senders() == "feishu:ou_1"
        res_ok = feishu_ws._retry_pending_feishu_reply(
            settings=settings,
            reply_fn=_transport(sent_eio_recover, "eio_recover"),
        )
        assert res_ok["ok"] is True and res_ok["reason"] == "sent" and len(sent_eio_recover) == 1

        # Now revoke to ou_other -> 0 sends & scrubbed immediately.
        _seed_pending_analysis(db_eio, "feishu:r505_eio_revoked", "R505_EIO_REVOKED_BODY")
        acl_env_file.write_text(
            "OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_other\nOM_FEISHU_BOT_APP_ID=app_r505\n",
            encoding="utf-8",
        )
        assert settings.current_allowed_senders() == "feishu:ou_other"
        res_rev = feishu_ws._retry_pending_feishu_reply(
            settings=settings,
            reply_fn=_transport(sent_eio_revoke, "eio_revoke"),
        )
        assert res_rev["reason"] == "authorization_blocked" and sent_eio_revoke == []
        with closing(sqlite3.connect(db_eio)) as conn:
            assert conn.execute(
                "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:r505_eio_revoked'"
            ).fetchone() == ("terminal_failed", "authorization_revoked", "{}")

    with monkeypatch.context() as mp:
        mp.chdir(other_cwd)
        mp.delenv("OM_FEISHU_BOT_ALLOWED_OPEN_IDS", raising=False)
        mp.delenv("OM_FEISHU_BOT_USER_OPEN_ID", raising=False)
        mp.delenv("OM_ENV_FILE", raising=False)
        mp.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_r505")
        mp.setattr(effective_mod, "_read_env_file", _eio_after_bootstrap)
        mp.setattr(cli_main_mod, "repo_base", lambda: tmp_repo)
        mp.setattr(cli_main_mod, "serve_feishu_ws", _serve_eio)
        rc_eio = cli_main_mod.main(
            [
                "inbound",
                "feishu-ws",
                "--env-file",
                rel_env_name,
                "--config-path",
                str(example_config_path),
                "--bot-config",
                str(bot_cfg),
                "--audit-db",
                str(db_eio),
            ],
            discover_local=True,
        )
    assert rc_eio == 0 and read_calls >= 3

    # 3. Systemd control through cli.main from another cwd:
    #    Process ACL injected by systemd + unreadable ordinary OM_ENV_FILE MUST NOT bind ordinary file.
    ordinary_env = tmp_repo / "systemd-ordinary-r505.env"
    ordinary_env.write_text("OM_INBOUND_REQUIRE_ALLOWLIST=1\n", encoding="utf-8")
    ordinary_reads: list[Path] = []
    systemd_observed: dict[str, Any] = {}

    def _deny_ordinary(path: Path) -> Any:
        if path.resolve() == ordinary_env.resolve():
            ordinary_reads.append(path)
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return orig_read_env(path)

    def _serve_systemd(settings: feishu_ws.FeishuWsSettings, **_kw: Any) -> None:
        ordinary_reads.clear()
        os.chdir(third_cwd)
        systemd_observed["allowed"] = settings.current_allowed_senders()
        systemd_observed["reads_during_refresh"] = list(ordinary_reads)

    with monkeypatch.context() as mp:
        mp.chdir(other_cwd)
        mp.setattr(effective_mod, "_read_env_file", _deny_ordinary)
        mp.setenv("OM_ENV_FILE", str(ordinary_env))
        mp.setenv("OM_FEISHU_BOT_ALLOWED_OPEN_IDS", "ou_systemd")
        mp.setenv("OM_FEISHU_BOT_APP_ID", "app_r505")
        mp.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_r505")
        mp.setattr(cli_main_mod, "repo_base", lambda: tmp_repo)
        mp.setattr(cli_main_mod, "serve_feishu_ws", _serve_systemd)
        rc_sys = cli_main_mod.main(
            [
                "inbound",
                "feishu-ws",
                "--config-path",
                str(example_config_path),
                "--bot-config",
                str(bot_cfg),
                "--audit-db",
                str(tmp_path / "r505_systemd.sqlite3"),
            ],
            discover_local=True,
        )
    assert rc_sys == 0
    assert systemd_observed["allowed"] == "feishu:ou_systemd"
    assert systemd_observed["reads_during_refresh"] == []
    assert dict(os.environ) == env_before
    assert effective_mod.snapshot_bootstrapped_env_file_sources() == sources_before


# =============================================================================
# Stage 0b R6 Regression Guards (R6-01: Concurrent bindings.json Linearization)
# =============================================================================


def _seed_r6_01_store(
    state_dir: Path,
    bindings: dict[str, dict[str, Any]],
    *,
    updated_at: str = "2026-12-18T00:00:00+00:00",
    cursor: str = "0",
) -> Any:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    store = WechatClawbotStateStore(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    store.save_state(
        {
            "bot_token": "tok_r601",
            "base_url": "https://ilinkai.weixin.qq.com",
            "get_updates_buf": cursor,
        }
    )
    store.save_bindings({"bindings": bindings, "updated_at_utc": updated_at})
    return store


def test_r6_01_concurrent_rebind_vs_inbound_refresh_linearized_and_blocks_stale_send(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import threading

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    secondary_entry = {
        "to_user_id": "wx_u2",
        "context_token": "ctx_sec_keep",
        "group_id": None,
        "chat_key": None,
        "binding_generation": "bg_sec_keep",
        "bound_at_utc": "2026-12-18T00:00:00+00:00",
        "updated_at_utc": "2026-12-18T00:00:00+00:00",
    }

    def _same_dir_route(sd: Path) -> Any:
        return lambda **_kw: {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": "wechat:default:primary",
            "notifications": {"wechat_clawbot_state_dir": str(sd)},
            "reason": "notification_route_ready",
        }

    # ------------------------------------------------------------------
    # Case 1A: Two-thread race at 1st os.replace (inbound refresh).
    # Poll thread holds the bindings lock at os.replace; concurrent bind
    # thread must wait for the lock instead of interleaving, then commit
    # bg_new / ctx_new after release. Before pre-send verification runs,
    # bind completes -> stale /prompt packet MUST send 0 times, disk MUST
    # keep bg_new / ctx_new and preserve unrelated `secondary` binding.
    # ------------------------------------------------------------------
    sd_1a = tmp_path / "wx-r601-inbound-replace"
    audit_1a = tmp_path / "audit-r601-inbound-replace.sqlite3"
    store_1a = _seed_r6_01_store(
        sd_1a,
        {
            "primary": {
                "to_user_id": "wx_u1",
                "context_token": "ctx_old_stored",
                "group_id": None,
                "chat_key": None,
                "binding_generation": "bg_old",
                "bound_at_utc": "2026-12-18T00:00:00+00:00",
                "updated_at_utc": "2026-12-18T00:00:00+00:00",
            },
            "secondary": dict(secondary_entry),
        },
    )
    sent_1a: list[dict[str, Any]] = []
    bind_get_updates_done_1a = threading.Event()
    bind_done_1a = threading.Event()
    bind_result_1a: dict[str, Any] = {}
    bind_errors_1a: list[BaseException] = []
    bind_blocked_by_lock_1a: list[bool] = []
    poll_replace_count_1a = 0
    poll_tid_1a = threading.get_ident()

    class _PollClient1A:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_old_msg",
                        "message_id": "wx_r601_1a_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt 并发入站刷新旧包"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_1a.append(dict(kw))
            return {"ret": 0, "message_id": "must_not_send_r601_1a"}

    class _BindClient1A:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            bind_get_updates_done_1a.set()
            return {
                "ret": 0,
                "get_updates_buf": "2",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_new",
                        "message_id": "wx_r601_1a_bind_m2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "bind primary"}}],
                    }
                ],
            }

    def _run_concurrent_bind_1a() -> None:
        try:
            bind_result_1a["out"] = wechat_binding.bind_wechat_clawbot_target(
                base=tmp_path,
                name="primary",
                match_text="bind primary",
                from_user_id="wx_u1",
                state_dir=str(sd_1a),
                client_factory=_BindClient1A,
                bot_config_path=str(bot_cfg),
            )
        except BaseException as exc:
            bind_errors_1a.append(exc)
        finally:
            bind_done_1a.set()

    bind_thread_1a = threading.Thread(target=_run_concurrent_bind_1a, daemon=True)
    orig_replace = os.replace
    orig_maybe_reply = wechat_inbound._maybe_reply
    target_bindings_1a = store_1a.bindings_path.resolve()

    def _hooked_replace_1a(src: Any, dst: Any) -> None:
        nonlocal poll_replace_count_1a
        if threading.get_ident() == poll_tid_1a and Path(dst).resolve() == target_bindings_1a:
            poll_replace_count_1a += 1
            if poll_replace_count_1a == 1:
                bind_thread_1a.start()
                assert bind_get_updates_done_1a.wait(timeout=5.0)
                # Bind writer MUST block on the store lock until poll finishes os.replace and releases.
                bind_blocked_by_lock_1a.append(not bind_done_1a.wait(timeout=0.15))
        orig_replace(src, dst)

    def _wait_bind_before_reply_1a(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert bind_done_1a.wait(timeout=5.0)
        return orig_maybe_reply(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _hooked_replace_1a)
        mp.setattr(wechat_inbound, "_maybe_reply", _wait_bind_before_reply_1a)
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _same_dir_route(sd_1a))
        out_1a = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_1a),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_1a),
            allowed_senders="wechat:wx_u1",
            client_factory=_PollClient1A,
        )
    bind_thread_1a.join(timeout=5.0)
    assert bind_errors_1a == []
    assert bind_result_1a["out"]["ok"] is True
    assert bind_blocked_by_lock_1a == [True]
    assert poll_replace_count_1a == 1
    assert sent_1a == []
    assert out_1a["data"]["reply_count"] == 0
    assert out_1a["data"]["results"][0]["reply"]["reason"] == "authorization_blocked"
    final_1a = store_1a.load_bindings()["bindings"]
    new_gen_1a = bind_result_1a["out"]["data"]["binding"]["binding_generation"]
    assert new_gen_1a != "bg_old"
    assert final_1a["primary"]["binding_generation"] == new_gen_1a
    assert final_1a["primary"]["context_token"] == "ctx_new"
    assert final_1a["primary"]["last_text"] == "bind primary"
    assert final_1a["secondary"] == secondary_entry

    # ------------------------------------------------------------------
    # Case 1B: Concurrent bind completes BEFORE inbound refresh acquires
    # the store lock (triggered at retained_binding_last_text).
    # Inbound refresh MUST observe bg_new inside lock, return
    # binding_generation_mismatch with 0 writes, and stale send MUST block.
    # ------------------------------------------------------------------
    sd_1b = tmp_path / "wx-r601-inbound-before-lock"
    audit_1b = tmp_path / "audit-r601-inbound-before-lock.sqlite3"
    store_1b = _seed_r6_01_store(
        sd_1b,
        {
            "primary": {
                "to_user_id": "wx_u1",
                "context_token": "ctx_old_stored",
                "group_id": None,
                "chat_key": None,
                "binding_generation": "bg_old",
                "bound_at_utc": "2026-12-18T00:00:00+00:00",
                "updated_at_utc": "2026-12-18T00:00:00+00:00",
            },
            "secondary": dict(secondary_entry),
        },
    )
    sent_1b: list[dict[str, Any]] = []
    bind_result_1b: dict[str, Any] = {}
    bind_errors_1b: list[BaseException] = []
    poll_replace_count_1b = 0
    poll_tid_1b = threading.get_ident()
    triggered_1b = False

    class _PollClient1B(_PollClient1A):
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_1b.append(dict(kw))
            return {"ret": 0, "message_id": "must_not_send_r601_1b"}

    class _BindClient1B:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "2",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_new",
                        "message_id": "wx_r601_1b_bind_m2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "bind primary"}}],
                    }
                ],
            }

    orig_retained_last_text = wechat_binding.retained_binding_last_text
    target_bindings_1b = store_1b.bindings_path.resolve()

    def _hooked_retained_1b(message: dict[str, Any]) -> str:
        nonlocal triggered_1b
        if not triggered_1b and threading.get_ident() == poll_tid_1b:
            triggered_1b = True

            def _bind_worker() -> None:
                try:
                    bind_result_1b["out"] = wechat_binding.bind_wechat_clawbot_target(
                        base=tmp_path,
                        name="primary",
                        match_text="bind primary",
                        from_user_id="wx_u1",
                        state_dir=str(sd_1b),
                        client_factory=_BindClient1B,
                        bot_config_path=str(bot_cfg),
                    )
                except BaseException as exc:
                    bind_errors_1b.append(exc)

            t = threading.Thread(target=_bind_worker, daemon=True)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive()
        return orig_retained_last_text(message)

    def _count_poll_replace_1b(src: Any, dst: Any) -> None:
        nonlocal poll_replace_count_1b
        if threading.get_ident() == poll_tid_1b and Path(dst).resolve() == target_bindings_1b:
            poll_replace_count_1b += 1
        orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(wechat_binding, "retained_binding_last_text", _hooked_retained_1b)
        mp.setattr(os, "replace", _count_poll_replace_1b)
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _same_dir_route(sd_1b))
        out_1b = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_1b),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_1b),
            allowed_senders="wechat:wx_u1",
            client_factory=_PollClient1B,
        )
    assert triggered_1b is True
    assert bind_errors_1b == []
    assert bind_result_1b["out"]["ok"] is True
    assert poll_replace_count_1b == 0
    assert sent_1b == []
    assert out_1b["data"]["reply_count"] == 0
    assert out_1b["data"]["results"][0]["reply"]["reason"] == "authorization_blocked"
    assert out_1b["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_1b["data"]["results"][0]["binding_refresh"]["updated_count"] == 0
    final_1b = store_1b.load_bindings()["bindings"]
    new_gen_1b = bind_result_1b["out"]["data"]["binding"]["binding_generation"]
    assert new_gen_1b != "bg_old"
    assert final_1b["primary"]["binding_generation"] == new_gen_1b
    assert final_1b["primary"]["context_token"] == "ctx_new"
    assert final_1b["secondary"] == secondary_entry

    # ------------------------------------------------------------------
    # Control: genuinely unbound /help still sends cleanly (1 send) and
    # does not create a missing state_dir or lock file on read-only paths.
    # ------------------------------------------------------------------
    sd_unbound = tmp_path / "wx-r601-unbound"
    audit_unbound = tmp_path / "audit-r601-unbound.sqlite3"
    _seed_r6_01_store(sd_unbound, {})
    sent_unbound: list[dict[str, Any]] = []

    class _UnboundClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_help_unbound",
                        "message_id": "wx_r601_help_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_unbound.append(dict(kw))
            return {"ret": 0, "message_id": "sent_unbound_r601"}

    with monkeypatch.context() as mp:
        mp.setattr(
            wechat_inbound,
            "_resolve_binding_refresh_route",
            lambda **_kw: {
                "ok": False,
                "provider": None,
                "target": None,
                "notifications": {},
                "reason": "notification_route_not_wechat_clawbot",
            },
        )
        out_unbound = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_unbound),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_unbound),
            allowed_senders="wechat:wx_u1",
            client_factory=_UnboundClient,
        )
    assert out_unbound["ok"] is True
    assert out_unbound["data"]["reply_count"] == 1
    assert len(sent_unbound) == 1

    # Refresh on a non-existent state_dir MUST NOT create the directory or lock file.
    missing_dir = tmp_path / "wx-r601-missing-dir"
    missing_refresh = wechat_binding.refresh_wechat_clawbot_bindings_from_message(
        base=tmp_path,
        state_dir=str(missing_dir),
        message={
            "from_user_id": "wx_u1",
            "context_token": "ctx_missing",
            "message_id": "wx_r601_missing_m1",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
        },
    )
    assert missing_refresh["updated_count"] == 0
    assert missing_refresh["reason"] == "no_bindings"
    assert not missing_dir.exists()


def test_r6_01_concurrent_rebind_vs_reply_refresh_linearized_and_preserves_other_bindings(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import threading

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    secondary_entry = {
        "to_user_id": "wx_u2",
        "context_token": "ctx_sec_keep",
        "group_id": None,
        "chat_key": None,
        "binding_generation": "bg_sec_keep",
        "bound_at_utc": "2026-12-18T00:00:00+00:00",
        "updated_at_utc": "2026-12-18T00:00:00+00:00",
    }

    def _same_dir_route(sd: Path) -> Any:
        return lambda **_kw: {
            "ok": True,
            "provider": "wechat_clawbot",
            "target": "wechat:default:primary",
            "notifications": {"wechat_clawbot_state_dir": str(sd)},
            "reason": "notification_route_ready",
        }

    # ------------------------------------------------------------------
    # Case 2A: Two-thread race at 2nd os.replace (post-reply refresh).
    # Reply was already sent before rebind; concurrent bind starts while
    # reply refresh is holding the lock at os.replace. Bind MUST wait for
    # the lock and commit bg_new / ctx_new after reply refresh finishes ->
    # total sends == 1, disk MUST retain bg_new / ctx_new and `secondary`.
    # ------------------------------------------------------------------
    sd_2a = tmp_path / "wx-r601-reply-replace"
    audit_2a = tmp_path / "audit-r601-reply-replace.sqlite3"
    store_2a = _seed_r6_01_store(
        sd_2a,
        {
            "primary": {
                "to_user_id": "wx_u1",
                "context_token": "ctx_old_stored",
                "group_id": None,
                "chat_key": None,
                "binding_generation": "bg_old",
                "bound_at_utc": "2026-12-18T00:00:00+00:00",
                "updated_at_utc": "2026-12-18T00:00:00+00:00",
            },
            "secondary": dict(secondary_entry),
        },
    )
    sent_2a: list[dict[str, Any]] = []
    bind_get_updates_done_2a = threading.Event()
    bind_done_2a = threading.Event()
    bind_result_2a: dict[str, Any] = {}
    bind_errors_2a: list[BaseException] = []
    bind_blocked_by_lock_2a: list[bool] = []
    poll_replace_count_2a = 0
    poll_tid_2a = threading.get_ident()

    class _PollClient2A:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "1",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_old_msg",
                        "message_id": "wx_r601_2a_m1",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/prompt 并发回复刷新旧包"}}],
                    }
                ],
            }

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_2a.append(dict(kw))
            return {"ret": 0, "message_id": "sent_r601_2a_1"}

    class _BindClient2A:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            bind_get_updates_done_2a.set()
            return {
                "ret": 0,
                "get_updates_buf": "2",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_new",
                        "message_id": "wx_r601_2a_bind_m2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "bind primary"}}],
                    }
                ],
            }

    def _run_concurrent_bind_2a() -> None:
        try:
            bind_result_2a["out"] = wechat_binding.bind_wechat_clawbot_target(
                base=tmp_path,
                name="primary",
                match_text="bind primary",
                from_user_id="wx_u1",
                state_dir=str(sd_2a),
                client_factory=_BindClient2A,
                bot_config_path=str(bot_cfg),
            )
        except BaseException as exc:
            bind_errors_2a.append(exc)
        finally:
            bind_done_2a.set()

    bind_thread_2a = threading.Thread(target=_run_concurrent_bind_2a, daemon=True)
    orig_replace = os.replace
    target_bindings_2a = store_2a.bindings_path.resolve()

    def _hooked_replace_2a(src: Any, dst: Any) -> None:
        nonlocal poll_replace_count_2a
        if threading.get_ident() == poll_tid_2a and Path(dst).resolve() == target_bindings_2a:
            poll_replace_count_2a += 1
            if poll_replace_count_2a == 2:
                bind_thread_2a.start()
                assert bind_get_updates_done_2a.wait(timeout=5.0)
                bind_blocked_by_lock_2a.append(not bind_done_2a.wait(timeout=0.15))
        orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _hooked_replace_2a)
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _same_dir_route(sd_2a))
        out_2a = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_2a),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_2a),
            allowed_senders="wechat:wx_u1",
            client_factory=_PollClient2A,
        )
    assert bind_done_2a.wait(timeout=5.0)
    bind_thread_2a.join(timeout=5.0)
    assert bind_errors_2a == []
    assert bind_result_2a["out"]["ok"] is True
    assert bind_blocked_by_lock_2a == [True]
    assert poll_replace_count_2a == 2
    assert len(sent_2a) == 1
    assert out_2a["data"]["reply_count"] == 1
    final_2a = store_2a.load_bindings()["bindings"]
    new_gen_2a = bind_result_2a["out"]["data"]["binding"]["binding_generation"]
    assert new_gen_2a != "bg_old"
    assert final_2a["primary"]["binding_generation"] == new_gen_2a
    assert final_2a["primary"]["context_token"] == "ctx_new"
    assert final_2a["primary"]["last_text"] == "bind primary"
    assert final_2a["secondary"] == secondary_entry

    # ------------------------------------------------------------------
    # Case 2B: Concurrent bind completes AFTER reply sends and BEFORE
    # reply refresh acquires the store lock. Reply refresh MUST detect
    # binding_generation_mismatch with 0 writes and preserve bg_new.
    # ------------------------------------------------------------------
    sd_2b = tmp_path / "wx-r601-reply-before-lock"
    audit_2b = tmp_path / "audit-r601-reply-before-lock.sqlite3"
    store_2b = _seed_r6_01_store(
        sd_2b,
        {
            "primary": {
                "to_user_id": "wx_u1",
                "context_token": "ctx_old_stored",
                "group_id": None,
                "chat_key": None,
                "binding_generation": "bg_old",
                "bound_at_utc": "2026-12-18T00:00:00+00:00",
                "updated_at_utc": "2026-12-18T00:00:00+00:00",
            },
            "secondary": dict(secondary_entry),
        },
    )
    sent_2b: list[dict[str, Any]] = []
    bind_result_2b: dict[str, Any] = {}
    bind_errors_2b: list[BaseException] = []
    poll_replace_count_2b = 0
    retained_calls_2b = 0
    poll_tid_2b = threading.get_ident()

    class _PollClient2B(_PollClient2A):
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_2b.append(dict(kw))
            return {"ret": 0, "message_id": "sent_r601_2b_1"}

    class _BindClient2B:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            return {
                "ret": 0,
                "get_updates_buf": "2",
                "msgs": [
                    {
                        "from_user_id": "wx_u1",
                        "context_token": "ctx_new",
                        "message_id": "wx_r601_2b_bind_m2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "bind primary"}}],
                    }
                ],
            }

    orig_retained_last_text = wechat_binding.retained_binding_last_text
    target_bindings_2b = store_2b.bindings_path.resolve()

    def _hooked_retained_2b(message: dict[str, Any]) -> str:
        nonlocal retained_calls_2b
        if threading.get_ident() == poll_tid_2b:
            retained_calls_2b += 1
            if retained_calls_2b == 2:
                def _bind_worker() -> None:
                    try:
                        bind_result_2b["out"] = wechat_binding.bind_wechat_clawbot_target(
                            base=tmp_path,
                            name="primary",
                            match_text="bind primary",
                            from_user_id="wx_u1",
                            state_dir=str(sd_2b),
                            client_factory=_BindClient2B,
                            bot_config_path=str(bot_cfg),
                        )
                    except BaseException as exc:
                        bind_errors_2b.append(exc)

                t = threading.Thread(target=_bind_worker, daemon=True)
                t.start()
                t.join(timeout=5.0)
                assert not t.is_alive()
        return orig_retained_last_text(message)

    def _count_poll_replace_2b(src: Any, dst: Any) -> None:
        nonlocal poll_replace_count_2b
        if threading.get_ident() == poll_tid_2b and Path(dst).resolve() == target_bindings_2b:
            poll_replace_count_2b += 1
        orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(wechat_binding, "retained_binding_last_text", _hooked_retained_2b)
        mp.setattr(os, "replace", _count_poll_replace_2b)
        mp.setattr(wechat_inbound, "_resolve_binding_refresh_route", _same_dir_route(sd_2b))
        out_2b = wechat_inbound.poll_wechat_clawbot_once(
            base=tmp_path,
            state_dir=str(sd_2b),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_2b),
            allowed_senders="wechat:wx_u1",
            client_factory=_PollClient2B,
        )
    assert retained_calls_2b == 2
    assert bind_errors_2b == []
    assert bind_result_2b["out"]["ok"] is True
    assert poll_replace_count_2b == 1  # only inbound refresh wrote; reply refresh rejected cleanly
    assert len(sent_2b) == 1
    assert out_2b["data"]["reply_count"] == 1
    assert out_2b["data"]["results"][0]["binding_refresh"]["reason"] == "binding_generation_mismatch"
    assert out_2b["data"]["results"][0]["binding_refresh"]["updated_count"] == 0
    final_2b = store_2b.load_bindings()["bindings"]
    new_gen_2b = bind_result_2b["out"]["data"]["binding"]["binding_generation"]
    assert new_gen_2b != "bg_old"
    assert final_2b["primary"]["binding_generation"] == new_gen_2b
    assert final_2b["primary"]["context_token"] == "ctx_new"
    assert final_2b["secondary"] == secondary_entry

    # ------------------------------------------------------------------
    # Case 2C: Concurrent cross-binding write (`primary` inbound refresh
    # racing with `secondary` bind) MUST merge cleanly without rolling
    # back either binding.
    # ------------------------------------------------------------------
    sd_2c = tmp_path / "wx-r601-cross-key"
    store_2c = _seed_r6_01_store(
        sd_2c,
        {
            "primary": {
                "to_user_id": "wx_u1",
                "context_token": "ctx_p_old",
                "group_id": None,
                "chat_key": None,
                "binding_generation": "bg_p_old",
                "bound_at_utc": "2026-12-18T00:00:00+00:00",
                "updated_at_utc": "2026-12-18T00:00:00+00:00",
            },
            "secondary": dict(secondary_entry),
        },
    )
    gen_p_2c = store_2c.resolve_binding_generation(sender_id="wx_u1", require_private=True)
    assert gen_p_2c is not None
    sec_get_updates_done = threading.Event()
    sec_bind_done = threading.Event()
    sec_bind_result: dict[str, Any] = {}
    sec_bind_errors: list[BaseException] = []
    main_tid_2c = threading.get_ident()
    target_bindings_2c = store_2c.bindings_path.resolve()

    class _SecBindClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str) -> dict[str, Any]:
            sec_get_updates_done.set()
            return {
                "ret": 0,
                "get_updates_buf": "3",
                "msgs": [
                    {
                        "from_user_id": "wx_u2",
                        "context_token": "ctx_sec_new",
                        "message_id": "wx_r601_sec_m2",
                        "chat_type": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "bind secondary"}}],
                    }
                ],
            }

    def _run_sec_bind() -> None:
        try:
            sec_bind_result["out"] = wechat_binding.bind_wechat_clawbot_target(
                base=tmp_path,
                name="secondary",
                match_text="bind secondary",
                from_user_id="wx_u2",
                state_dir=str(sd_2c),
                client_factory=_SecBindClient,
                bot_config_path=str(bot_cfg),
            )
        except BaseException as exc:
            sec_bind_errors.append(exc)
        finally:
            sec_bind_done.set()

    sec_thread = threading.Thread(target=_run_sec_bind, daemon=True)
    hooked_once_2c = False

    def _hooked_replace_2c(src: Any, dst: Any) -> None:
        nonlocal hooked_once_2c
        if not hooked_once_2c and threading.get_ident() == main_tid_2c and Path(dst).resolve() == target_bindings_2c:
            hooked_once_2c = True
            sec_thread.start()
            assert sec_get_updates_done.wait(timeout=5.0)
            assert not sec_bind_done.wait(timeout=0.15)
        orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _hooked_replace_2c)
        refresh_2c = wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
            base=tmp_path,
            target="wechat:default:primary",
            message={
                "from_user_id": "wx_u1",
                "context_token": "ctx_p_refreshed",
                "message_id": "wx_r601_p_m2",
                "chat_type": "private",
                "item_list": [{"type": 1, "text_item": {"text": "normal update"}}],
            },
            notifications={"wechat_clawbot_state_dir": str(sd_2c)},
            expected_binding_generation=gen_p_2c,
        )
    assert sec_bind_done.wait(timeout=5.0)
    sec_thread.join(timeout=5.0)
    assert sec_bind_errors == []
    assert sec_bind_result["out"]["ok"] is True
    assert refresh_2c["updated_count"] == 1
    assert refresh_2c["reason"] == "refreshed_from_inbound"
    final_2c = store_2c.load_bindings()["bindings"]
    assert final_2c["primary"]["context_token"] == "ctx_p_refreshed"
    assert final_2c["primary"]["binding_generation"] == "bg_p_old"
    assert final_2c["secondary"]["context_token"] == "ctx_sec_new"
    assert final_2c["secondary"]["binding_generation"] == sec_bind_result["out"]["data"]["binding"]["binding_generation"]


# ---------------------------------------------------------------------------
# Stage 0b R7 Deep-Review Regression Tests (R7-01 through R7-03)
# ---------------------------------------------------------------------------


def test_r7_01_pre_send_sqlite_lock_timeout_defers_without_unknown_and_recovers_both_channels(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from datetime import datetime, timedelta, timezone
    from src.application.bot.control import policy as policy_mod
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _acquire_exclusive_lock(db_path: Path, hold_sec: float) -> tuple[threading.Event, list[BaseException]]:
        locked = threading.Event()
        released = threading.Event()
        errors: list[BaseException] = []

        def _holder() -> None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(db_path, isolation_level=None)
                conn.execute("BEGIN EXCLUSIVE")
                locked.set()
                released.wait(timeout=hold_sec)
                conn.execute("ROLLBACK")
            except BaseException as exc:
                errors.append(exc)
                locked.set()
            finally:
                if conn is not None:
                    conn.close()
                released.set()

        t = threading.Thread(target=_holder, daemon=True)
        t.start()
        assert locked.wait(timeout=2.0), "failed to acquire exclusive SQLite lock"
        return released, errors

    def _setup_feishu_pending(db_path: Path, msg_id: str) -> tuple[feishu_ws.FeishuWsSettings, str]:
        settings = feishu_ws.FeishuWsSettings(
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            app_id="app_r701",
            app_secret="sec_r701",
        )
        inbound = feishu_inbound.handle_feishu_payload(
            _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id=msg_id),
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:ou_1",
            bot_reply_options={"reply_sender_identity": "app_r701"},
            execute_tool_fn=lambda tool, _args: build_response(tool_name=tool, ok=True, data={"summary": "R701_FS_BODY"}),
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                policy_mod,
                "enforce_sender_allowed",
                lambda **_kw: (_ for _ in ()).throw(OSError(5, "transient auth EIO")),
            )
            first = feishu_ws._maybe_reply(
                inbound=inbound,
                settings=settings,
                reply_fn=lambda **_kw: {"code": 0, "data": {"message_id": "never"}},
            )
        assert first["ok"] is False and first["reason"] == "authorization_blocked"
        return settings, str(first["delivery_key"])

    def _set_expiry(db_path: Path, key: str, *, remaining_sec: float) -> None:
        now_dt = datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(seconds=remaining_sec)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=?, next_attempt_at=? WHERE delivery_key=?",
                (
                    (exp_dt - timedelta(hours=1)).isoformat(),
                    exp_dt.isoformat(),
                    (now_dt - timedelta(seconds=1)).isoformat(),
                    key,
                ),
            )

    # ------------------------------------------------------------------
    # 1. Feishu recovery: 1.4s SQLite exclusive lock (>1s read timeout),
    #    30s remaining TTL -> MUST defer with attempted=False, 0 sends,
    #    NOT delivery_unknown; after unlock -> recovery sends exactly 1x.
    # ------------------------------------------------------------------
    db_fs_rec = tmp_path / "r701_fs_recovery.sqlite3"
    settings_fs_rec, key_fs_rec = _setup_feishu_pending(db_fs_rec, "om_r701_fs_rec")
    _set_expiry(db_fs_rec, key_fs_rec, remaining_sec=30.0)
    sent_fs_rec: list[dict[str, Any]] = []
    lock_errs_fs_rec: list[BaseException] = []

    def _transport_fs_locked(**kw: Any) -> dict[str, Any]:
        released, errs = _acquire_exclusive_lock(db_fs_rec, 1.4)
        try:
            kw["before_send"]()
        finally:
            released.wait(timeout=3.0)
            lock_errs_fs_rec.extend(errs)
        sent_fs_rec.append(dict(kw))
        return {"code": 0, "data": {"message_id": "must_not_send_while_locked"}}

    out_fs_defer = feishu_ws._retry_pending_feishu_reply(
        settings=settings_fs_rec,
        reply_fn=_transport_fs_locked,
    )
    assert lock_errs_fs_rec == []
    assert sent_fs_rec == []
    assert out_fs_defer["attempted"] is False
    assert out_fs_defer["ok"] is False
    assert out_fs_defer["reason"] == "reply_claim_check_unavailable"
    with closing(sqlite3.connect(db_fs_rec)) as conn:
        row_fs = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_fs_rec,),
        ).fetchone()
    assert row_fs is not None
    assert row_fs[0] in {"pending", "retryable_failed"}
    assert row_fs[0] != "delivery_unknown" and row_fs[1] != "delivery_outcome_unknown"
    assert "OM 状态" in row_fs[2] and len(row_fs[2]) > 2

    def _transport_fs_open(**kw: Any) -> dict[str, Any]:
        kw["before_send"]()
        sent_fs_rec.append(dict(kw))
        return {"code": 0, "data": {"message_id": "sent_r701_fs_rec"}}

    out_fs_recover = feishu_ws._retry_pending_feishu_reply(
        settings=settings_fs_rec,
        reply_fn=_transport_fs_open,
    )
    assert out_fs_recover["attempted"] is True
    assert out_fs_recover["ok"] is True
    assert out_fs_recover["reason"] == "sent"
    assert len(sent_fs_rec) == 1
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings_fs_rec,
        reply_fn=_transport_fs_open,
    )["reason"] == "outbox_empty"

    # ------------------------------------------------------------------
    # 2. Feishu initial send (_maybe_reply): 1.4s lock with 30s TTL ->
    #    attempted=False, 0 sends, recovers cleanly on retry.
    # ------------------------------------------------------------------
    db_fs_init = tmp_path / "r701_fs_init.sqlite3"
    settings_fs_init = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(db_fs_init),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="app_r701",
        app_secret="sec_r701",
    )
    inbound_fs_init = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="取消当前分析，改为 /status", message_id="om_r701_fs_init"),
        config_path=str(example_config_path),
        audit_db=str(db_fs_init),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        bot_reply_options={"reply_sender_identity": "app_r701"},
        execute_tool_fn=lambda tool, _args: build_response(tool_name=tool, ok=True, data={"summary": "R701_FS_INIT"}),
    )
    sent_fs_init: list[dict[str, Any]] = []
    lock_errs_fs_init: list[BaseException] = []

    def _transport_fs_init_locked(**kw: Any) -> dict[str, Any]:
        released, errs = _acquire_exclusive_lock(db_fs_init, 1.4)
        try:
            kw["before_send"]()
        finally:
            released.wait(timeout=3.0)
            lock_errs_fs_init.extend(errs)
        sent_fs_init.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_init"}}

    out_fs_init = feishu_ws._maybe_reply(
        inbound=inbound_fs_init,
        settings=settings_fs_init,
        reply_fn=_transport_fs_init_locked,
    )
    assert lock_errs_fs_init == []
    assert sent_fs_init == []
    assert out_fs_init["attempted"] is False
    assert out_fs_init["ok"] is False
    assert out_fs_init["reason"] == "reply_claim_check_unavailable"

    def _transport_fs_init_open(**kw: Any) -> dict[str, Any]:
        kw["before_send"]()
        sent_fs_init.append(dict(kw))
        return {"code": 0, "data": {"message_id": "sent_r701_fs_init"}}

    out_fs_init_rec = feishu_ws._retry_pending_feishu_reply(
        settings=settings_fs_init,
        reply_fn=_transport_fs_init_open,
    )
    assert out_fs_init_rec["ok"] is True and out_fs_init_rec["reason"] == "sent"
    assert len(sent_fs_init) == 1

    # ------------------------------------------------------------------
    # 3. Feishu lock timeout crossing TTL (0.42s remaining, 1.4s lock) ->
    #    MUST STILL terminate & scrub to terminal_failed/{} (0 sends).
    # ------------------------------------------------------------------
    db_fs_exp = tmp_path / "r701_fs_cross_ttl.sqlite3"
    settings_fs_exp, key_fs_exp = _setup_feishu_pending(db_fs_exp, "om_r701_fs_exp")
    _set_expiry(db_fs_exp, key_fs_exp, remaining_sec=0.42)
    sent_fs_exp: list[dict[str, Any]] = []
    lock_errs_fs_exp: list[BaseException] = []

    def _transport_fs_exp(**kw: Any) -> dict[str, Any]:
        released, errs = _acquire_exclusive_lock(db_fs_exp, 1.4)
        try:
            kw["before_send"]()
        finally:
            released.wait(timeout=3.0)
            lock_errs_fs_exp.extend(errs)
        sent_fs_exp.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_exp"}}

    out_fs_exp = feishu_ws._retry_pending_feishu_reply(
        settings=settings_fs_exp,
        reply_fn=_transport_fs_exp,
    )
    assert lock_errs_fs_exp == []
    assert sent_fs_exp == []
    assert out_fs_exp["ok"] is False
    with closing(sqlite3.connect(db_fs_exp)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_fs_exp,),
        ).fetchone() == ("terminal_failed", "{}")

    # ------------------------------------------------------------------
    # 4. Feishu control: real post-guard transport exception (TimeoutError and
    #    even sqlite3.OperationalError after before_send) MUST STILL freeze
    #    delivery_unknown and NEVER auto-retry.
    # ------------------------------------------------------------------
    for post_idx, post_exc in enumerate(
        (TimeoutError("simulated post-send network timeout"), sqlite3.OperationalError("simulated post-send op err"))
    ):
        db_fs_post = tmp_path / f"r701_fs_post_guard_{post_idx}.sqlite3"
        settings_fs_post, key_fs_post = _setup_feishu_pending(db_fs_post, f"om_r701_fs_post_{post_idx}")
        _set_expiry(db_fs_post, key_fs_post, remaining_sec=30.0)
        post_calls_fs = 0

        def _transport_fs_post_error(**kw: Any) -> dict[str, Any]:
            nonlocal post_calls_fs
            kw["before_send"]()
            post_calls_fs += 1
            raise post_exc

        out_fs_post = feishu_ws._retry_pending_feishu_reply(
            settings=settings_fs_post,
            reply_fn=_transport_fs_post_error,
        )
        assert post_calls_fs == 1
        assert out_fs_post["attempted"] is True and out_fs_post["ok"] is False
        with closing(sqlite3.connect(db_fs_post)) as conn:
            assert conn.execute(
                "SELECT status, last_error FROM bot_reply_outbox WHERE delivery_key=?",
                (key_fs_post,),
            ).fetchone() == ("delivery_unknown", "delivery_outcome_unknown")
        assert feishu_ws._retry_pending_feishu_reply(
            settings=settings_fs_post,
            reply_fn=_transport_fs_open,
        )["reason"] == "outbox_empty"

    # ------------------------------------------------------------------
    # 5. WeChat recovery & initial send: 1.4s SQLite exclusive lock with
    #    30s remaining TTL -> attempted=False, 0 sends, NOT delivery_unknown;
    #    after unlock -> recovery sends exactly 1x.
    # ------------------------------------------------------------------
    sd_wx = tmp_path / "wx-r701"
    sd_wx.mkdir(parents=True, exist_ok=True)
    store_wx = WechatClawbotStateStore(sd_wx)
    store_wx.save_bindings(
        {
            "bindings": {
                "primary": {
                    "to_user_id": "wx_u1",
                    "context_token": "ctx_r701",
                    "group_id": None,
                    "chat_key": None,
                    "binding_generation": "bg_r701",
                    "bound_at_utc": "2026-12-18T00:00:00+00:00",
                    "updated_at_utc": "2026-12-18T00:00:00+00:00",
                }
            },
            "updated_at_utc": "2026-12-18T00:00:00+00:00",
        }
    )

    def _seed_wx_pending(db_path: Path, delivery_key: str, body: str) -> None:
        wx_req = wechat_inbound.wechat_clawbot_message_to_bot_request(
            {
                "from_user_id": "wx_u1",
                "context_token": "ctx_r701",
                "message_id": f"m_{delivery_key}",
                "chat_type": "private",
                "item_list": [{"type": 1, "text_item": {"text": "/prompt 微信发前等锁"}}],
            },
            base=tmp_path,
            state_dir=str(sd_wx),
            config_path=str(example_config_path),
            audit_db=str(db_path),
            bot_config_path=str(bot_cfg),
        )
        wx_auth = resolve_replay_authorization(wx_req)
        BotHostStore(db_path).enqueue_reply(
            delivery_key=delivery_key,
            channel="wechat",
            payload={
                "to_user_id": "wx_u1",
                "context_token": "ctx_r701",
                "group_id": None,
                "chat_key": None,
                "text": body,
            },
            authorization=wx_auth,
            reply_route=ANALYSIS_REPLY_ROUTE,
        )

    db_wx_rec = tmp_path / "r701_wx_recovery.sqlite3"
    key_wx_rec = "wechat:r701_wx_rec"
    _seed_wx_pending(db_wx_rec, key_wx_rec, "R701_WX_BODY")
    _set_expiry(db_wx_rec, key_wx_rec, remaining_sec=30.0)
    sent_wx_rec: list[dict[str, Any]] = []
    lock_errs_wx_rec: list[BaseException] = []
    wx_rel_events: list[threading.Event] = []
    wx_allow_calls = 0

    def _wx_allow_lock_once() -> str:
        nonlocal wx_allow_calls
        wx_allow_calls += 1
        if wx_allow_calls == 2:
            rel, errs = _acquire_exclusive_lock(db_wx_rec, 1.4)
            wx_rel_events.append(rel)
            lock_errs_wx_rec.extend(errs)
        return "wechat:wx_u1"

    class _WxClientRec:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_wx_rec.append(dict(kw))
            return {"ret": 0, "message_id": "sent_r701_wx_rec"}

    try:
        out_wx_defer = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx_rec),
            client=_WxClientRec(),
            reply_enabled=True,
            allowed_senders_fn=_wx_allow_lock_once,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
        )
    finally:
        for rel in wx_rel_events:
            rel.wait(timeout=3.0)
    assert lock_errs_wx_rec == []
    assert wx_allow_calls == 2
    assert sent_wx_rec == []
    assert out_wx_defer["attempted"] is False
    assert out_wx_defer["ok"] is False
    assert out_wx_defer["reason"] == "reply_claim_check_unavailable"
    with closing(sqlite3.connect(db_wx_rec)) as conn:
        row_wx = conn.execute(
            "SELECT status, last_error, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_wx_rec,),
        ).fetchone()
    assert row_wx is not None
    assert row_wx[0] in {"pending", "retryable_failed"}
    assert row_wx[0] != "delivery_unknown" and row_wx[1] != "delivery_outcome_unknown"
    assert "R701_WX_BODY" in row_wx[2]

    out_wx_recover = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(db_wx_rec),
        client=_WxClientRec(),
        reply_enabled=True,
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(store_wx.state_dir.resolve()),
    )
    assert out_wx_recover["attempted"] is True
    assert out_wx_recover["ok"] is True
    assert out_wx_recover["reason"] == "sent"
    assert len(sent_wx_rec) == 1
    assert wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(db_wx_rec),
        client=_WxClientRec(),
        reply_enabled=True,
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(store_wx.state_dir.resolve()),
    )["reason"] == "outbox_empty"

    # WeChat initial send (_maybe_reply) with 1.4s lock and 30s TTL ->
    # attempted=False, 0 sends, recovers cleanly on retry.
    db_wx_init = tmp_path / "r701_wx_init.sqlite3"
    wx_init_msg = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_r701",
        "message_id": "wx_r701_init_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt 微信首发等锁"}}],
    }
    wx_init_inb = wechat_inbound.handle_wechat_clawbot_message(
        wx_init_msg,
        base=tmp_path,
        state_dir=str(sd_wx),
        config_path=str(example_config_path),
        audit_db=str(db_wx_init),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
    )
    assert wx_init_inb["ok"] is True
    sent_wx_init: list[dict[str, Any]] = []
    lock_errs_wx_init: list[BaseException] = []
    wx_init_rels: list[threading.Event] = []
    wx_init_allow_calls = 0

    def _wx_init_allow_lock() -> str:
        nonlocal wx_init_allow_calls
        wx_init_allow_calls += 1
        if wx_init_allow_calls == 2:
            rel, errs = _acquire_exclusive_lock(db_wx_init, 1.4)
            wx_init_rels.append(rel)
            lock_errs_wx_init.extend(errs)
        return "wechat:wx_u1"

    class _WxClientInit:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_wx_init.append(dict(kw))
            return {"ret": 0, "message_id": "sent_r701_wx_init"}

    try:
        out_wx_init = wechat_inbound._maybe_reply(
            message=wx_init_msg,
            inbound=wx_init_inb,
            client=_WxClientInit(),
            reply_enabled=True,
            max_reply_chars=1500,
            audit_db=str(db_wx_init),
            allowed_senders_fn=_wx_init_allow_lock,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
            binding_store=store_wx,
            expected_binding_generation=store_wx.resolve_binding_generation(sender_id="wx_u1", require_private=True),
            enforce_binding_snapshot=True,
        )
    finally:
        for rel in wx_init_rels:
            rel.wait(timeout=3.0)
    assert lock_errs_wx_init == []
    assert sent_wx_init == []
    assert out_wx_init["attempted"] is False
    assert out_wx_init["ok"] is False
    assert out_wx_init["reason"] == "reply_claim_check_unavailable"

    out_wx_init_rec = wechat_inbound._retry_pending_wechat_reply(
        audit_db=str(db_wx_init),
        client=_WxClientInit(),
        reply_enabled=True,
        allowed_senders_fn=lambda: "wechat:wx_u1",
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        transport_identity=str(store_wx.state_dir.resolve()),
    )
    assert out_wx_init_rec["ok"] is True and out_wx_init_rec["reason"] == "sent"
    assert len(sent_wx_init) == 1

    # WeChat control: lock timeout crossing TTL (0.42s remaining, 1.4s lock) ->
    # MUST terminate & scrub to terminal_failed/{} (0 sends).
    db_wx_exp = tmp_path / "r701_wx_cross_ttl.sqlite3"
    key_wx_exp = "wechat:r701_wx_exp"
    _seed_wx_pending(db_wx_exp, key_wx_exp, "R701_WX_EXP")
    _set_expiry(db_wx_exp, key_wx_exp, remaining_sec=0.42)
    sent_wx_exp: list[dict[str, Any]] = []
    lock_errs_wx_exp: list[BaseException] = []
    wx_exp_rels: list[threading.Event] = []
    wx_exp_calls = 0

    def _wx_exp_allow() -> str:
        nonlocal wx_exp_calls
        wx_exp_calls += 1
        if wx_exp_calls == 2:
            rel, errs = _acquire_exclusive_lock(db_wx_exp, 1.4)
            wx_exp_rels.append(rel)
            lock_errs_wx_exp.extend(errs)
        return "wechat:wx_u1"

    class _WxClientExp:
        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            sent_wx_exp.append(dict(kw))
            return {"ret": 0, "message_id": "never_wx_exp"}

    try:
        out_wx_exp = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx_exp),
            client=_WxClientExp(),
            reply_enabled=True,
            allowed_senders_fn=_wx_exp_allow,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
        )
    finally:
        for rel in wx_exp_rels:
            rel.wait(timeout=3.0)
    assert lock_errs_wx_exp == []
    assert sent_wx_exp == []
    assert out_wx_exp["attempted"] is False and out_wx_exp["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_wx_exp)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_wx_exp,),
        ).fetchone() == ("terminal_failed", "{}")

    # WeChat control: post-guard transport exception (TimeoutError and even
    # sqlite3.OperationalError) MUST STILL freeze delivery_unknown and NEVER auto-retry.
    for post_idx, post_exc in enumerate(
        (TimeoutError("simulated post-send timeout"), sqlite3.OperationalError("simulated post-send op err"))
    ):
        db_wx_post = tmp_path / f"r701_wx_post_guard_{post_idx}.sqlite3"
        key_wx_post = f"wechat:r701_wx_post_{post_idx}"
        _seed_wx_pending(db_wx_post, key_wx_post, f"R701_WX_POST_{post_idx}")
        _set_expiry(db_wx_post, key_wx_post, remaining_sec=30.0)
        post_calls_wx = 0

        class _WxClientPostErr:
            def send_text_message(self, **_kw: Any) -> dict[str, Any]:
                nonlocal post_calls_wx
                post_calls_wx += 1
                raise post_exc

        out_wx_post = wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx_post),
            client=_WxClientPostErr(),
            reply_enabled=True,
            allowed_senders_fn=lambda: "wechat:wx_u1",
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
        )
        assert post_calls_wx == 1
        assert out_wx_post["attempted"] is True and out_wx_post["reason"] == "reply_delivery_unknown"
        with closing(sqlite3.connect(db_wx_post)) as conn:
            assert conn.execute(
                "SELECT status, last_error FROM bot_reply_outbox WHERE delivery_key=?",
                (key_wx_post,),
            ).fetchone() == ("delivery_unknown", "delivery_outcome_unknown")
        assert wechat_inbound._retry_pending_wechat_reply(
            audit_db=str(db_wx_post),
            client=_WxClientRec(),
            reply_enabled=True,
            allowed_senders_fn=lambda: "wechat:wx_u1",
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            transport_identity=str(store_wx.state_dir.resolve()),
        )["reason"] == "outbox_empty"


def test_r7_02_bindings_lstat_single_eio_propagates_and_never_creates_dir_or_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    msg = {
        "from_user_id": "wx_u1",
        "context_token": "ctx_r702",
        "message_id": "wx_r702_m1",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
    }
    orig_lstat = os.lstat

    def _inject_single_lstat_eio(mp: pytest.MonkeyPatch, target_bindings: Path) -> dict[str, int]:
        state = {"hits": 0}
        target_resolved = os.path.abspath(os.fspath(target_bindings))

        def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if state["hits"] == 0 and os.path.abspath(os.fspath(path)) == target_resolved:
                state["hits"] += 1
                raise OSError(errno.EIO, "Input/output error", os.fspath(path))
            return orig_lstat(path, *args, **kwargs)

        mp.setattr(os, "lstat", _fake_lstat)
        return state

    # 1. Missing directory + single lstat EIO -> MUST propagate error (not swallowed) and create ZERO dir/lock.
    missing_dir = tmp_path / "wx-r702-missing-dir"
    assert not missing_dir.exists()
    with monkeypatch.context() as mp:
        hits_missing = _inject_single_lstat_eio(mp, missing_dir / "bindings.json")
        with pytest.raises(AgentToolError) as exc_missing:
            wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
                base=tmp_path,
                target="wechat:default:primary",
                message=msg,
                notifications={"wechat_clawbot_state_dir": str(missing_dir)},
            )
    assert hits_missing["hits"] == 1
    assert exc_missing.value.code == "STATE_ERROR"
    assert isinstance(exc_missing.value.__cause__, ValueError)
    assert isinstance(exc_missing.value.__cause__.__cause__, OSError)
    assert exc_missing.value.__cause__.__cause__.errno == errno.EIO
    assert not missing_dir.exists()
    assert not (missing_dir / ".bindings.lock").exists()

    # 2. Existing empty directory (no bindings.json) + single lstat EIO -> MUST propagate and create ZERO lock.
    empty_dir = tmp_path / "wx-r702-empty-dir"
    empty_dir.mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as mp:
        hits_empty = _inject_single_lstat_eio(mp, empty_dir / "bindings.json")
        with pytest.raises(AgentToolError) as exc_empty:
            wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
                base=tmp_path,
                target="wechat:default:primary",
                message=msg,
                notifications={"wechat_clawbot_state_dir": str(empty_dir)},
            )
    assert hits_empty["hits"] == 1
    assert exc_empty.value.code == "STATE_ERROR"
    assert isinstance(exc_empty.value.__cause__, ValueError)
    assert isinstance(exc_empty.value.__cause__.__cause__, OSError)
    assert exc_empty.value.__cause__.__cause__.errno == errno.EIO
    assert list(empty_dir.iterdir()) == []
    assert not (empty_dir / ".bindings.lock").exists()

    # 3. Existing bindings.json + single lstat EIO -> MUST NOT swallow EIO and MUST preserve bytes & zero new lock.
    populated_dir = tmp_path / "wx-r702-populated-dir"
    populated_dir.mkdir(parents=True, exist_ok=True)
    bindings_file = populated_dir / "bindings.json"
    bindings_file.write_text(
        json.dumps(
            {
                "bindings": {
                    "primary": {
                        "to_user_id": "wx_u1",
                        "context_token": "ctx_before",
                        "group_id": None,
                        "chat_key": None,
                        "binding_generation": "bg_r702",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    before_bytes = bindings_file.read_bytes()
    with monkeypatch.context() as mp:
        hits_pop = _inject_single_lstat_eio(mp, bindings_file)
        with pytest.raises(AgentToolError) as exc_pop:
            wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
                base=tmp_path,
                target="wechat:default:primary",
                message=msg,
                notifications={"wechat_clawbot_state_dir": str(populated_dir)},
            )
    assert hits_pop["hits"] == 1
    assert exc_pop.value.code == "STATE_ERROR"
    assert bindings_file.read_bytes() == before_bytes
    assert not (populated_dir / ".bindings.lock").exists()

    # 4. Normal missing controls (no EIO): missing dir & existing empty dir return binding_not_found with zero creation.
    ctrl_missing = tmp_path / "wx-r702-ctrl-missing"
    ctrl_empty = tmp_path / "wx-r702-ctrl-empty"
    ctrl_empty.mkdir(parents=True, exist_ok=True)
    res_missing = wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
        base=tmp_path,
        target="wechat:default:primary",
        message=msg,
        notifications={"wechat_clawbot_state_dir": str(ctrl_missing)},
    )
    res_empty = wechat_binding.refresh_wechat_clawbot_binding_from_inbound_message(
        base=tmp_path,
        target="wechat:default:primary",
        message=msg,
        notifications={"wechat_clawbot_state_dir": str(ctrl_empty)},
    )
    assert res_missing["reason"] == "binding_not_found" and res_missing["updated_count"] == 0
    assert res_empty["reason"] == "binding_not_found" and res_empty["updated_count"] == 0
    assert not ctrl_missing.exists()
    assert list(ctrl_empty.iterdir()) == []

    # 5. Direct state_store.mutate_bindings(create_if_missing=False) also preserves ValueError(cause=OSError(EIO)).
    direct_dir = tmp_path / "wx-r702-direct"
    direct_store = WechatClawbotStateStore(direct_dir)
    with monkeypatch.context() as mp:
        hits_direct = _inject_single_lstat_eio(mp, direct_store.bindings_path)
        with pytest.raises(ValueError) as exc_direct:
            direct_store.mutate_bindings(lambda _cur: (None, "never"), create_if_missing=False)
    assert hits_direct["hits"] == 1
    assert isinstance(exc_direct.value.__cause__, OSError)
    assert exc_direct.value.__cause__.errno == errno.EIO
    assert not direct_dir.exists()


def test_r7_03_feishu_non_string_sender_never_gets_trusted_private_under_wildcard_allowlist(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "r7_03.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Adapter + full handle_feishu_payload: dict / int / bool / list / padded sender under wildcard feishu:*
    #    MUST NOT be classified as private or receive PROMPT_NOT_OPEN_TEXT / UNKNOWN_PRIVATE_HELP_TEXT.
    malformed_senders: list[tuple[str, Any]] = [
        ("dict_sender", {"nested": "id"}),
        ("int_sender", 123),
        ("bool_true_sender", True),
        ("list_sender", ["ou_1"]),
        ("padded_sender", " ou_1 "),
    ]
    for idx, (label, bad_sender) in enumerate(malformed_senders):
        payload = _feishu_p2p_payload(text="/prompt test", message_id=f"om_r703_bad_{idx}")
        payload["event"]["sender"]["sender_id"]["open_id"] = bad_sender
        req = feishu_inbound.feishu_payload_to_inbound_request(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
        )
        assert req.chat_kind == "unknown", label
        full_out = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:*",
        )
        assert full_out["data"]["response_text"] == "", label
        assert full_out["data"]["response_text"] != PROMPT_NOT_OPEN_TEXT, label
        assert full_out["data"]["response_text"] != UNKNOWN_PRIVATE_HELP_TEXT, label

    # Malformed open_id paired with valid user_id MUST NOT promote malformed primary sender to private.
    mixed_payload = _feishu_p2p_payload(text="/prompt test", message_id="om_r703_mixed")
    mixed_payload["event"]["sender"]["sender_id"] = {"open_id": {"nested": "id"}, "user_id": "u_alt"}
    req_mixed = feishu_inbound.feishu_payload_to_inbound_request(mixed_payload, audit_db=str(audit_db))
    assert req_mixed.chat_kind == "unknown"

    # Missing sender completely -> adapter rejects with INPUT_ERROR.
    missing_payload = _feishu_p2p_payload(text="/prompt test", message_id="om_r703_missing")
    missing_payload["event"]["sender"] = {"sender_id": {}}
    with pytest.raises(AgentToolError) as exc_missing:
        feishu_inbound.feishu_payload_to_inbound_request(missing_payload, audit_db=str(audit_db))
    assert exc_missing.value.code == "INPUT_ERROR"

    # 2. Direct handle_bot_request defense-in-depth: forged chat_kind="private" + non-string sender_id or conversation_id
    #    under wildcard feishu:* MUST NOT gain trusted private direct or private help.
    for idx, bad_val in enumerate(({"nested": "id"}, 123, True, ["ou_1"])):
        direct_bad_sender = handle_bot_request(
            BotInboundRequest(
                text="/prompt test",
                sender_id=bad_val,  # type: ignore[arg-type]
                channel="feishu",
                message_id=f"om_r703_direct_s_{idx}",
                conversation_id="feishu:oc_p2p_1:ou_1",
                config_path=str(example_config_path),
                audit_db=str(audit_db),
                bot_config_path=str(bot_cfg),
                chat_kind="private",
                origin="direct_text",
                native_text="/prompt test",
                native_message_id=f"om_r703_direct_s_{idx}",
            ),
            allowed_senders="feishu:*",
        )
        assert direct_bad_sender["data"]["response_text"] == ""
        assert direct_bad_sender["data"]["response_text"] != PROMPT_NOT_OPEN_TEXT

        direct_bad_conv = handle_bot_request(
            BotInboundRequest(
                text="/prompt test",
                sender_id="ou_1",
                channel="feishu",
                message_id=f"om_r703_direct_c_{idx}",
                conversation_id=bad_val,  # type: ignore[arg-type]
                config_path=str(example_config_path),
                audit_db=str(audit_db),
                bot_config_path=str(bot_cfg),
                chat_kind="private",
                origin="direct_text",
                native_text="/prompt test",
                native_message_id=f"om_r703_direct_c_{idx}",
            ),
            allowed_senders="feishu:*",
        )
        assert direct_bad_conv["data"]["response_text"] == ""
        assert direct_bad_conv["data"]["response_text"] != PROMPT_NOT_OPEN_TEXT

    # 3. Valid alternate sender IDs (user_id / union_id / flat open_id) and normal private ou_1 controls MUST pass.
    valid_controls: list[tuple[str, dict[str, Any]]] = [
        ("normal_open_id", {"sender_id": {"open_id": "ou_1"}}),
        ("alt_user_id", {"sender_id": {"open_id": "", "user_id": "u_valid_1"}}),
        ("alt_union_id", {"sender_id": {"union_id": "on_valid_1"}}),
        ("flat_open_id", {"open_id": "ou_flat_1"}),
    ]
    for idx, (label, sender_obj) in enumerate(valid_controls):
        ok_payload = _feishu_p2p_payload(text="/prompt test", message_id=f"om_r703_ok_{idx}")
        ok_payload["event"]["sender"] = sender_obj
        ok_req = feishu_inbound.feishu_payload_to_inbound_request(
            ok_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
        )
        assert ok_req.chat_kind == "private", label
        ok_out = feishu_inbound.handle_feishu_payload(
            ok_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:*",
        )
        assert ok_out["ok"] is True, label
        assert ok_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT, label


def test_r8_01_feishu_help_fallback_replay_and_whitespace_identity_boundary(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_db = tmp_path / "r8_01.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    settings = feishu_ws.FeishuWsSettings(
        audit_db=str(audit_db),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:*",
        app_id="cli_r801",
        app_secret="sec_r801",
    )

    # 1. Native Feishu same-ID replay of ordinary private help_fallback with
    #    padded open_id, padded chat_id, or chat_type="group" MUST stay silent & 0 sends.
    mutated_replays: list[tuple[str, dict[str, Any]]] = [
        ("padded_open_id", {"sender": " ou_1 ", "chat_id": "oc_p2p_1", "chat_type": "p2p"}),
        ("padded_chat_id", {"sender": "ou_1", "chat_id": " oc_p2p_1 ", "chat_type": "p2p"}),
        ("changed_to_group", {"sender": "ou_1", "chat_id": "oc_p2p_1", "chat_type": "group"}),
    ]
    for label, override in mutated_replays:
        mid = f"om_r801_{label}"
        first_payload = _feishu_p2p_payload(
            text="你好",
            sender="ou_1",
            chat_id="oc_p2p_1",
            chat_type="p2p",
            message_id=mid,
        )
        first_out = feishu_inbound.handle_feishu_payload(
            first_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert first_out["ok"] is True, label
        assert first_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, label

        replay_payload = _feishu_p2p_payload(
            text="你好",
            sender=override["sender"],
            chat_id=override["chat_id"],
            chat_type=override["chat_type"],
            message_id=mid,
        )
        replay_out = feishu_inbound.handle_feishu_payload(
            replay_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert replay_out["ok"] is True, label
        assert replay_out["data"]["response_text"] == "", label
        assert UNKNOWN_PRIVATE_HELP_TEXT not in json.dumps(replay_out, ensure_ascii=False), label
        assert replay_out["data"]["inbound_result"]["data"]["decision"]["reason"] == "ignored_non_private", label
        assert replay_out["data"]["inbound_result"]["meta"]["suppress_reply_delivery"] is True, label

        sent_calls: list[dict[str, Any]] = []

        def _fake_reply(**kw: Any) -> dict[str, Any]:
            if callable(kw.get("before_send")):
                kw["before_send"]()
            sent_calls.append(dict(kw))
            return {"code": 0, "data": {"message_id": f"sent_{label}"}}

        reply_status = feishu_ws._maybe_reply(
            inbound=replay_out,
            settings=settings,
            reply_fn=_fake_reply,
        )
        assert sent_calls == [], label
        assert reply_status["attempted"] is False, label
        assert reply_status["ok"] is True, label
        assert reply_status["reason"] == "ignored_non_private", label

    # Verify the second _replay_existing path (claim_message returns claimed=False after find_by_message returns None)
    # ALSO enforces current origin and suppresses help_fallback when replayed as group.
    race_mid = "om_r801_claim_race"
    race_first = _feishu_p2p_payload(text="你好", message_id=race_mid)
    race_first_out = feishu_inbound.handle_feishu_payload(
        race_first,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert race_first_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT
    with monkeypatch.context() as mp:
        mp.setattr(InboundAuditStore, "find_by_message", lambda self, **_kw: None)
        race_replay = feishu_inbound.handle_feishu_payload(
            _feishu_p2p_payload(text="你好", chat_type="group", message_id=race_mid),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
    assert race_replay["ok"] is True
    assert race_replay["data"]["response_text"] == ""
    assert UNKNOWN_PRIVATE_HELP_TEXT not in json.dumps(race_replay, ensure_ascii=False)
    race_sent: list[dict[str, Any]] = []
    race_reply_status = feishu_ws._maybe_reply(
        inbound=race_replay,
        settings=settings,
        reply_fn=lambda **kw: race_sent.append(dict(kw)) or {"code": 0, "data": {"message_id": "never"}},
    )
    assert race_sent == []
    assert race_reply_status["attempted"] is False and race_reply_status["reason"] == "ignored_non_private"

    # 2. Controls:
    # (a) Valid same-origin private help replay still delivers once, then deduplicates.
    same_origin_mid = "om_r801_valid_priv_replay"
    p_valid = _feishu_p2p_payload(text="你好", message_id=same_origin_mid)
    first_valid = feishu_inbound.handle_feishu_payload(
        p_valid,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert first_valid["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT
    replay_valid = feishu_inbound.handle_feishu_payload(
        p_valid,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert replay_valid["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT
    valid_sends: list[dict[str, Any]] = []
    valid_reply_1 = feishu_ws._maybe_reply(
        inbound=replay_valid,
        settings=settings,
        reply_fn=lambda **kw: (kw["before_send"](), valid_sends.append(dict(kw))) and {
            "code": 0,
            "data": {"message_id": "sent_valid_once"},
        },
    )
    assert valid_reply_1["attempted"] is True and valid_reply_1["ok"] is True and valid_reply_1["reason"] == "sent"
    assert len(valid_sends) == 1
    valid_reply_2 = feishu_ws._maybe_reply(
        inbound=replay_valid,
        settings=settings,
        reply_fn=lambda **kw: valid_sends.append(dict(kw)) or {"code": 0, "data": {"message_id": "never2"}},
    )
    assert valid_reply_2["attempted"] is False and valid_reply_2["reason"] == "idempotent_replay"
    assert len(valid_sends) == 1

    # (b) Sensitive /prompt replay still returns sensitive_idempotent_replay and 0 sends.
    sens_mid = "om_r801_sens_replay"
    p_sens = _feishu_p2p_payload(text="/prompt test", message_id=sens_mid)
    sens_1 = feishu_inbound.handle_feishu_payload(
        p_sens,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert sens_1["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT
    sens_2 = feishu_inbound.handle_feishu_payload(
        p_sens,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert sens_2["data"]["response_text"] == ""
    sens_reply = feishu_ws._maybe_reply(
        inbound=sens_2,
        settings=settings,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("sensitive replay must never send")),
    )
    assert sens_reply["attempted"] is False and sens_reply["reason"] == "sensitive_idempotent_replay"

    # (c) Explicit deterministic command (/help) replay is preserved even if replayed from group.
    cmd_mid = "om_r801_explicit_cmd"
    cmd_1 = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", message_id=cmd_mid),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert cmd_1["ok"] is True and bool(cmd_1["data"]["response_text"])
    cmd_2 = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", chat_type="group", message_id=cmd_mid),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert cmd_2["ok"] is True and cmd_2["data"]["response_text"] == cmd_1["data"]["response_text"]

    # 3. Direct handle_bot_request boundary: internally tagged private/direct_text with
    #    leading/trailing whitespace in sender_id or conversation_id MUST NOT gain private eligibility.
    for idx, (s_id, c_id, nm_id, txt) in enumerate(
        (
            (" ou_1 ", "feishu:oc_p2p_1:ou_1", "om_r801_ws_0", "/prompt test"),
            (" ou_1 ", "feishu:oc_p2p_1:ou_1", "om_r801_ws_1", "你好"),
            ("ou_1", " feishu:oc_p2p_1:ou_1 ", "om_r801_ws_2", "/prompt test"),
            ("ou_1", " feishu:oc_p2p_1:ou_1 ", "om_r801_ws_3", "你好"),
            ("ou_1", "feishu:oc_p2p_1:ou_1", " om_r801_ws_4 ", "/prompt test"),
        )
    ):
        direct_out = handle_bot_request(
            BotInboundRequest(
                text=txt,
                sender_id=s_id,
                channel="feishu",
                message_id=f"om_r801_direct_ws_{idx}",
                conversation_id=c_id,
                config_path=str(example_config_path),
                audit_db=str(audit_db),
                bot_config_path=str(bot_cfg),
                chat_kind="private",
                origin="direct_text",
                native_text=txt,
                native_message_id=nm_id,
            ),
            allowed_senders="feishu:*",
        )
        assert direct_out["data"]["response_text"] != PROMPT_NOT_OPEN_TEXT, (idx, s_id, c_id, nm_id)
        if nm_id == nm_id.strip():
            assert direct_out["data"]["response_text"] == "", (idx, s_id, c_id)
            assert direct_out["data"]["response_text"] != UNKNOWN_PRIVATE_HELP_TEXT, (idx, s_id, c_id)

    # Clean direct control still works.
    clean_direct = handle_bot_request(
        BotInboundRequest(
            text="/prompt test",
            sender_id="ou_1",
            channel="feishu",
            message_id="om_r801_direct_clean",
            conversation_id="feishu:oc_p2p_1:ou_1",
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            chat_kind="private",
            origin="direct_text",
            native_text="/prompt test",
            native_message_id="om_r801_direct_clean",
        ),
        allowed_senders="feishu:*",
    )
    assert clean_direct["ok"] is True and clean_direct["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT


def test_r8_02_feishu_pre_send_ttl_and_unready_block_reports_attempted_false(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.channels.feishu_reply_renderer import render_feishu_conversation_reply

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _acquire_exclusive_lock(db_path: Path, hold_sec: float) -> tuple[threading.Event, list[BaseException]]:
        acquired = threading.Event()
        released = threading.Event()
        errors: list[BaseException] = []

        def _holder() -> None:
            conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
            try:
                conn.execute("BEGIN EXCLUSIVE")
                acquired.set()
                time.sleep(hold_sec)
            except BaseException as exc:  # pragma: no cover - defensive
                errors.append(exc)
                acquired.set()
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                conn.close()
                released.set()

        threading.Thread(target=_holder, daemon=True).start()
        assert acquired.wait(timeout=3.0), "failed to acquire SQLite exclusive lock"
        return released, errors

    def _set_expiry(db_path: Path, delivery_key: str, *, remaining_sec: float) -> None:
        now = datetime.now(timezone.utc)
        exp = now + timedelta(seconds=remaining_sec)
        created = exp - timedelta(seconds=1800)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=? WHERE delivery_key=?",
                (created.isoformat(), exp.isoformat(), delivery_key),
            )

    # ------------------------------------------------------------------
    # 1. Recovery path (_retry_pending_feishu_reply): 0.42s TTL + 1.4s lock
    #    -> 0 sends, attempted=False, ok=False, reason="reply_payload_expired",
    #    outbox terminal_failed/{}.
    # ------------------------------------------------------------------
    db_rec = tmp_path / "r802_fs_rec.sqlite3"
    settings_rec = feishu_ws.FeishuWsSettings(
        audit_db=str(db_rec),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r802",
        app_secret="sec_r802",
    )
    inb_rec = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 恢复跨期", message_id="om_r802_rec"),
        config_path=str(example_config_path),
        audit_db=str(db_rec),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_rec.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_rec = inb_rec["data"]["inbound_result"]["data"]["command_id"]
    key_rec = f"feishu:{cmd_rec}"
    BotHostStore(db_rec).enqueue_reply(
        delivery_key=key_rec,
        channel="feishu",
        payload=render_feishu_conversation_reply(
            message_id="om_r802_rec",
            text=PROMPT_NOT_OPEN_TEXT,
            reply_in_thread=False,
            max_chars=3500,
            render_route="analysis_prompt_not_open",
        ),
        authorization=InboundAuditStore(str(db_rec)).replay_authorization(cmd_rec),
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    _set_expiry(db_rec, key_rec, remaining_sec=0.42)
    sent_rec: list[dict[str, Any]] = []
    lock_errs_rec: list[BaseException] = []
    rels_rec: list[threading.Event] = []

    def _transport_rec(**kw: Any) -> dict[str, Any]:
        rel, errs = _acquire_exclusive_lock(db_rec, 1.4)
        rels_rec.append(rel)
        lock_errs_rec.extend(errs)
        kw["before_send"]()
        sent_rec.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_rec"}}

    try:
        out_rec = feishu_ws._retry_pending_feishu_reply(settings=settings_rec, reply_fn=_transport_rec)
    finally:
        for rel in rels_rec:
            rel.wait(timeout=3.0)
    assert lock_errs_rec == []
    assert sent_rec == []
    assert out_rec["attempted"] is False
    assert out_rec["ok"] is False
    assert out_rec["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_rec)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_rec,),
        ).fetchone() == ("terminal_failed", "{}")
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings_rec,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("expired row must never retry")),
    )["reason"] == "outbox_empty"

    # ------------------------------------------------------------------
    # 2. Initial send path (_maybe_reply + _record_reply_receipt):
    #    adjust created_at/payload_expires_at to 0.42s immediately after enqueue_reply
    #    (before claim_reply), hold 1.4s exclusive lock before before_send ->
    #    0 sends, attempted=False, ok=False, reason="reply_payload_expired",
    #    outbox terminal_failed/{}, and audit response_json MUST NOT record attempted=True/reply_failed.
    # ------------------------------------------------------------------
    db_init = tmp_path / "r802_fs_init.sqlite3"
    settings_init = feishu_ws.FeishuWsSettings(
        audit_db=str(db_init),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r802",
        app_secret="sec_r802",
    )
    inb_init = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 首发跨期", message_id="om_r802_init"),
        config_path=str(example_config_path),
        audit_db=str(db_init),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_init.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_init = inb_init["data"]["inbound_result"]["data"]["command_id"]
    key_init = f"feishu:{cmd_init}"
    sent_init: list[dict[str, Any]] = []
    lock_errs_init: list[BaseException] = []
    rels_init: list[threading.Event] = []
    orig_enqueue = BotHostStore.enqueue_reply

    def _enqueue_then_shorten(self: BotHostStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
        row = orig_enqueue(self, *args, **kwargs)
        if kwargs.get("delivery_key") == key_init:
            _set_expiry(db_init, key_init, remaining_sec=0.42)
        return row

    def _transport_init(**kw: Any) -> dict[str, Any]:
        rel, errs = _acquire_exclusive_lock(db_init, 1.4)
        rels_init.append(rel)
        lock_errs_init.extend(errs)
        kw["before_send"]()
        sent_init.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_init"}}

    try:
        with monkeypatch.context() as mp:
            mp.setattr(BotHostStore, "enqueue_reply", _enqueue_then_shorten)
            out_init = feishu_ws._maybe_reply(
                inbound=inb_init,
                settings=settings_init,
                reply_fn=_transport_init,
            )
    finally:
        for rel in rels_init:
            rel.wait(timeout=3.0)
    feishu_ws._record_reply_receipt(inbound=inb_init, settings=settings_init, reply_status=out_init)
    assert lock_errs_init == []
    assert sent_init == []
    assert out_init["attempted"] is False
    assert out_init["ok"] is False
    assert out_init["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_init)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_init,),
        ).fetchone() == ("terminal_failed", "{}")
        audit_resp_raw = conn.execute(
            "SELECT response_json FROM inbound_command_audit WHERE command_id=?",
            (cmd_init,),
        ).fetchone()
    assert audit_resp_raw is not None
    audit_resp = json.loads(audit_resp_raw[0])
    assert "reply" not in (audit_resp.get("data") or {})

    # ------------------------------------------------------------------
    # 3. Pre-send claim-not-ready (superseded before before_send) ->
    #    0 sends, attempted=False, ok=False, reason="reply_claim_superseded".
    # ------------------------------------------------------------------
    db_sup = tmp_path / "r802_fs_superseded.sqlite3"
    settings_sup = feishu_ws.FeishuWsSettings(
        audit_db=str(db_sup),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r802",
        app_secret="sec_r802",
    )
    inb_sup = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 已被取代", message_id="om_r802_sup"),
        config_path=str(example_config_path),
        audit_db=str(db_sup),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_sup.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_sup = inb_sup["data"]["inbound_result"]["data"]["command_id"]
    key_sup = f"feishu:{cmd_sup}"
    sent_sup: list[dict[str, Any]] = []

    def _transport_sup(**kw: Any) -> dict[str, Any]:
        with closing(sqlite3.connect(db_sup)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET attempt_count = attempt_count + 1 WHERE delivery_key=?",
                (key_sup,),
            )
        kw["before_send"]()
        sent_sup.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_sup"}}

    out_sup = feishu_ws._maybe_reply(inbound=inb_sup, settings=settings_sup, reply_fn=_transport_sup)
    assert sent_sup == []
    assert out_sup["attempted"] is False
    assert out_sup["ok"] is False
    assert out_sup["reason"] == "reply_claim_superseded"

    # ------------------------------------------------------------------
    # 4. Control: fallback blocked AFTER primary actually hit provider ->
    #    attempted MUST stay True (honest fact of prior provider attempt),
    #    reason="reply_payload_expired", fallback 0 sends, terminal_failed/{}.
    # ------------------------------------------------------------------
    db_fb = tmp_path / "r802_fs_fallback_after_attempt.sqlite3"
    settings_fb = feishu_ws.FeishuWsSettings(
        audit_db=str(db_fb),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r802",
        app_secret="sec_r802",
    )
    fb_envelope = render_feishu_conversation_reply(
        message_id="om_r802_fb",
        text="| col1 | col2 |\n| --- | --- |\n| a | b |",
        reply_in_thread=False,
        max_chars=3500,
        render_route="bot",
    )
    assert fb_envelope.get("render_mode") == "card_markdown_v2"
    fb_auth = resolve_replay_authorization(
        BotInboundRequest(
            text="/status",
            channel="feishu",
            sender_id="ou_1",
            message_id="om_r802_fb",
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            reply_context={"reply_sender_identity": settings_fb.app_id},
        )
    )
    key_fb = "feishu:r802_fb"
    BotHostStore(db_fb).enqueue_reply(
        delivery_key=key_fb,
        channel="feishu",
        payload=fb_envelope,
        authorization=fb_auth,
    )
    fb_calls = 0

    def _transport_fb(**kw: Any) -> dict[str, Any]:
        nonlocal fb_calls
        kw["before_send"]()
        fb_calls += 1
        if fb_calls == 1:
            # Expire the row right before fallback's before_send runs.
            _set_expiry(db_fb, key_fb, remaining_sec=-5.0)
            raise feishu_ws.FeishuPermanentError("synthetic card rejection", code=230001)
        raise AssertionError("fallback transport must not run after expiry")

    out_fb = feishu_ws._retry_pending_feishu_reply(settings=settings_fb, reply_fn=_transport_fb)
    assert fb_calls == 1
    assert out_fb["attempted"] is True
    assert out_fb["ok"] is False
    assert out_fb["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_fb)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_fb,),
        ).fetchone() == ("terminal_failed", "{}")


def test_r8_03_wechat_mutate_bindings_create_if_missing_false_never_creates_or_double_invokes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    # 1. Missing directory + mutator attempting to write under create_if_missing=False ->
    #    MUST reject with ValueError, invoke mutator ONLY ONCE, create ZERO dir/lock/file.
    missing_dir = tmp_path / "wx-r803-missing"
    assert not missing_dir.exists()
    missing_calls = 0

    def _mutator_write_missing(_payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        nonlocal missing_calls
        missing_calls += 1
        return {"bindings": {}}, "done"

    with pytest.raises(ValueError, match="create_if_missing=False"):
        WechatClawbotStateStore(missing_dir).mutate_bindings(
            _mutator_write_missing,
            create_if_missing=False,
        )
    assert missing_calls == 1
    assert not missing_dir.exists()
    assert not (missing_dir / ".bindings.lock").exists()
    assert not (missing_dir / "bindings.json").exists()

    # 2. Existing empty directory + mutator attempting to write under create_if_missing=False ->
    #    MUST reject with ValueError, invoke mutator ONLY ONCE, create ZERO lock/file.
    empty_dir = tmp_path / "wx-r803-empty"
    empty_dir.mkdir(parents=True, exist_ok=True)
    empty_calls = 0

    def _mutator_write_empty(_payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        nonlocal empty_calls
        empty_calls += 1
        return {"bindings": {}}, "done"

    with pytest.raises(ValueError, match="create_if_missing=False"):
        WechatClawbotStateStore(empty_dir).mutate_bindings(
            _mutator_write_empty,
            create_if_missing=False,
        )
    assert empty_calls == 1
    assert list(empty_dir.iterdir()) == []
    assert not (empty_dir / ".bindings.lock").exists()
    assert not (empty_dir / "bindings.json").exists()

    # 3. No-op mutator returning (None, "empty") in both missing & empty dir ->
    #    returns "empty", invoked ONCE, ZERO creation.
    for target_dir in (tmp_path / "wx-r803-noop-missing", tmp_path / "wx-r803-noop-empty"):
        if target_dir.name.endswith("empty"):
            target_dir.mkdir(parents=True, exist_ok=True)
        noop_calls = 0

        def _mutator_noop(_payload: dict[str, Any]) -> tuple[None, str]:
            nonlocal noop_calls
            noop_calls += 1
            return None, "empty"

        res = WechatClawbotStateStore(target_dir).mutate_bindings(
            _mutator_noop,
            create_if_missing=False,
        )
        assert res == "empty"
        assert noop_calls == 1
        if target_dir.name.endswith("missing"):
            assert not target_dir.exists()
        else:
            assert list(target_dir.iterdir()) == []

    # 4. Normal creation (create_if_missing=True) + existing file update (create_if_missing=False) ->
    #    both invoke mutator ONCE and persist cleanly.
    live_dir = tmp_path / "wx-r803-live"
    live_store = WechatClawbotStateStore(live_dir)
    create_calls = 0

    def _mutator_create(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        nonlocal create_calls
        create_calls += 1
        return {
            **payload,
            "bindings": {"primary": {"to_user_id": "wx_u1", "context_token": "ctx_1"}},
        }, "created"

    assert live_store.mutate_bindings(_mutator_create, create_if_missing=True) == "created"
    assert create_calls == 1
    assert live_store.bindings_path.exists()

    update_calls = 0

    def _mutator_update(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        nonlocal update_calls
        update_calls += 1
        bindings = dict(payload.get("bindings") or {})
        bindings["primary"] = {**bindings["primary"], "context_token": "ctx_2"}
        return {**payload, "bindings": bindings}, "updated"

    assert live_store.mutate_bindings(_mutator_update, create_if_missing=False) == "updated"
    assert update_calls == 1
    assert live_store.load_bindings()["bindings"]["primary"]["context_token"] == "ctx_2"

    # 5. Preserve R7-02 single-lstat EIO propagation without creating dir or lock.
    eio_dir = tmp_path / "wx-r803-eio"
    eio_store = WechatClawbotStateStore(eio_dir)
    orig_lstat = os.lstat
    eio_hits = 0
    target_abs = os.path.abspath(os.fspath(eio_store.bindings_path))

    def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal eio_hits
        if eio_hits == 0 and os.path.abspath(os.fspath(path)) == target_abs:
            eio_hits += 1
            raise OSError(errno.EIO, "Input/output error", os.fspath(path))
        return orig_lstat(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", _fake_lstat)
        with pytest.raises(ValueError) as exc_eio:
            eio_store.mutate_bindings(lambda _cur: ({"bindings": {}}, "never"), create_if_missing=False)
    assert eio_hits == 1
    assert isinstance(exc_eio.value.__cause__, OSError)
    assert exc_eio.value.__cause__.errno == errno.EIO
    assert not eio_dir.exists()


def test_r9_01_wechat_padded_from_user_id_and_chat_key_cannot_replay_help_or_gain_private_eligibility(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Same-ID replay with padded from_user_id or padded chat_key via poll_wechat_clawbot_once
    #    MUST stay silent, send 0 messages, and NOT enqueue outbox rows; clean replay still delivers once.
    for label, override in (
        ("padded_from_user_id", {"from_user_id": " wx_u1 ", "chat_key": "wx_u1"}),
        ("padded_chat_key", {"from_user_id": "wx_u1", "chat_key": " wx_u1 "}),
        ("blank_chat_key", {"from_user_id": "wx_u1", "chat_key": "   "}),
    ):
        case_dir = tmp_path / f"r901_{label}"
        state_dir = case_dir / "state"
        audit_db = case_dir / "audit.sqlite3"
        _seed_wechat_private_binding(state_dir, user_id="wx_u1", context_token="ctx_r901")
        mid = f"wx_r901_{label}"
        clean_msg = {
            "from_user_id": "wx_u1",
            "chat_key": "wx_u1",
            "context_token": "ctx_r901",
            "message_id": mid,
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        }
        first_out = wechat_inbound.handle_wechat_clawbot_message(
            clean_msg,
            base=case_dir,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
        assert first_out["ok"] is True, label
        assert first_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, label

        mutated_msg = {**clean_msg, **override}
        assert wechat_message.wechat_message_provenance(mutated_msg).chat_kind == "unknown", label

        # Direct handle_wechat_clawbot_message path MUST suppress help delivery.
        direct_replay = wechat_inbound.handle_wechat_clawbot_message(
            mutated_msg,
            base=case_dir,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
        assert direct_replay["ok"] is True, label
        assert direct_replay["data"]["response_text"] == "", label
        assert UNKNOWN_PRIVATE_HELP_TEXT not in json.dumps(direct_replay, ensure_ascii=False), label
        assert direct_replay["data"]["inbound_result"]["data"]["decision"]["reason"] == "ignored_non_private", label
        assert direct_replay["data"]["inbound_result"]["meta"]["suppress_reply_delivery"] is True, label

        # Polling path (poll_wechat_clawbot_once) with fake get_updates MUST send 0 replies and enqueue 0 rows.
        sent_padded: list[dict[str, Any]] = []

        class _FakePaddedClient:
            def __init__(self, **_kw: Any) -> None:
                pass

            def get_updates(self, *, get_updates_buf: str = "") -> dict[str, Any]:
                return {"ret": 0, "get_updates_buf": "1", "message_list": [dict(mutated_msg)]}

            def send_text_message(self, **kw: Any) -> dict[str, Any]:
                sent_padded.append(dict(kw))
                return {"ret": 0, "message_id": f"never_{label}"}

            def get_config(self, **_kw: Any) -> dict[str, Any]:
                return {"ret": 0}

            def send_typing(self, **_kw: Any) -> dict[str, Any]:
                return {"ret": 0}

        poll_bad = wechat_inbound.poll_wechat_clawbot_once(
            base=case_dir,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
            client_factory=_FakePaddedClient,
        )
        assert poll_bad["ok"] is True, label
        assert sent_padded == [], label
        assert poll_bad["data"]["reply_count"] == 0, label
        assert poll_bad["data"]["results"][0]["reply"]["attempted"] is False, label
        assert poll_bad["data"]["results"][0]["reply"]["reason"] == "ignored_non_private", label
        assert list(BotHostStore(audit_db).list_replies()) == [], label

        # Clean identity replay via poll_wechat_clawbot_once delivers once, then deduplicates.
        sent_clean: list[dict[str, Any]] = []

        class _FakeCleanClient:
            def __init__(self, **_kw: Any) -> None:
                pass

            def get_updates(self, *, get_updates_buf: str = "") -> dict[str, Any]:
                return {"ret": 0, "get_updates_buf": "2", "message_list": [dict(clean_msg)]}

            def send_text_message(self, **kw: Any) -> dict[str, Any]:
                sent_clean.append(dict(kw))
                return {"ret": 0, "message_id": f"clean_ok_{label}"}

            def get_config(self, **_kw: Any) -> dict[str, Any]:
                return {"ret": 0}

            def send_typing(self, **_kw: Any) -> dict[str, Any]:
                return {"ret": 0}

        poll_clean_1 = wechat_inbound.poll_wechat_clawbot_once(
            base=case_dir,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
            client_factory=_FakeCleanClient,
        )
        assert poll_clean_1["ok"] is True, label
        assert len(sent_clean) == 1, label
        assert sent_clean[0]["text"] == UNKNOWN_PRIVATE_HELP_TEXT, label

        poll_clean_2 = wechat_inbound.poll_wechat_clawbot_once(
            base=case_dir,
            state_dir=str(state_dir),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
            client_factory=_FakeCleanClient,
        )
        assert poll_clean_2["ok"] is True, label
        assert len(sent_clean) == 1, label

    # 2. Fresh IDs with padded from_user_id / chat_key or nested chat_key MUST NOT get /prompt or private help.
    fresh_dir = tmp_path / "r901_fresh"
    fresh_state = fresh_dir / "state"
    fresh_db = fresh_dir / "audit.sqlite3"
    _seed_wechat_private_binding(fresh_state, user_id="wx_u1", context_token="ctx_r901_fresh")
    bad_fresh_cases: list[tuple[str, dict[str, Any]]] = [
        ("fresh_pad_uid_prompt", {"from_user_id": " wx_u1 ", "chat_key": "wx_u1", "text": "/prompt test"}),
        ("fresh_pad_ck_prompt", {"from_user_id": "wx_u1", "chat_key": " wx_u1 ", "text": "/prompt test"}),
        ("fresh_nested_ck_prompt", {"from_user_id": "wx_u1", "meta": {"chat_key": " wx_u1 "}, "text": "/prompt test"}),
        ("fresh_pad_uid_hello", {"from_user_id": " wx_u1 ", "chat_key": "wx_u1", "text": "你好"}),
        ("fresh_pad_ck_hello", {"from_user_id": "wx_u1", "chat_key": " wx_u1 ", "text": "你好"}),
    ]
    for idx, (label, spec) in enumerate(bad_fresh_cases):
        msg: dict[str, Any] = {
            "from_user_id": spec["from_user_id"],
            "context_token": "ctx_r901_fresh",
            "message_id": f"wx_r901_fresh_{idx}",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": spec["text"]}}],
        }
        if "chat_key" in spec:
            msg["chat_key"] = spec["chat_key"]
        if "meta" in spec:
            msg["meta"] = spec["meta"]
        out = wechat_inbound.handle_wechat_clawbot_message(
            msg,
            base=fresh_dir,
            state_dir=str(fresh_state),
            config_path=str(example_config_path),
            audit_db=str(fresh_db),
            bot_config_path=str(bot_cfg),
            allowed_senders="wechat:wx_u1",
        )
        assert out["ok"] is True, label
        assert out["data"]["response_text"] == "", label
        assert out["data"]["response_text"] not in {PROMPT_NOT_OPEN_TEXT, UNKNOWN_PRIVATE_HELP_TEXT}, label

    # 3. Controls: omitted chat_key (default protocol), explicit /help, and clean multi-binding still work.
    default_proto_out = wechat_inbound.handle_wechat_clawbot_message(
        {
            "from_user_id": "wx_u1",
            "context_token": "ctx_r901_fresh",
            "message_id": "wx_r901_default_proto",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/prompt test"}}],
        },
        base=fresh_dir,
        state_dir=str(fresh_state),
        config_path=str(example_config_path),
        audit_db=str(fresh_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
    )
    assert default_proto_out["ok"] is True
    assert default_proto_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT

    cmd_out = wechat_inbound.handle_wechat_clawbot_message(
        {
            "from_user_id": "wx_u1",
            "context_token": "ctx_r901_fresh",
            "message_id": "wx_r901_explicit_help",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/help"}}],
        },
        base=fresh_dir,
        state_dir=str(fresh_state),
        config_path=str(example_config_path),
        audit_db=str(fresh_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
    )
    assert cmd_out["ok"] is True and bool(cmd_out["data"]["response_text"])

    multi_dir = tmp_path / "r901_multi"
    multi_state = multi_dir / "state"
    multi_db = multi_dir / "audit.sqlite3"
    multi_store = WechatClawbotStateStore(multi_state)
    multi_store.save_state({"bot_token": "tok_m", "base_url": "https://ilinkai.weixin.qq.com", "get_updates_buf": "0"})
    multi_store.save_bindings(
        {
            "bindings": {
                "a": {
                    "to_user_id": "wx_u1",
                    "context_token": "ctx_a",
                    "group_id": None,
                    "chat_key": "chat_a",
                    "updated_at_utc": "2026-12-17T00:00:00+00:00",
                },
                "b": {
                    "to_user_id": "wx_u1",
                    "context_token": "ctx_b",
                    "group_id": None,
                    "chat_key": "chat_b",
                    "updated_at_utc": "2026-12-17T00:00:01+00:00",
                },
            },
            "updated_at_utc": "2026-12-17T00:00:01+00:00",
        }
    )
    multi_out = wechat_inbound.handle_wechat_clawbot_message(
        {
            "from_user_id": "wx_u1",
            "chat_key": "chat_b",
            "context_token": "ctx_b",
            "message_id": "wx_r901_multi_b",
            "chat_type": "private",
            "item_list": [{"type": 1, "text_item": {"text": "/prompt test"}}],
        },
        base=multi_dir,
        state_dir=str(multi_state),
        config_path=str(example_config_path),
        audit_db=str(multi_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
    )
    assert multi_out["ok"] is True
    assert multi_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT


def test_r9_02_non_private_help_replay_scope_change_stays_silent_and_preserves_delivery_key(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Feishu: same-ID replay of ordinary private help_fallback with
    #    (a) chat_type="group" + changed chat_id="oc_group"
    #    (b) all-whitespace chat_id="   "
    #    MUST stay silent, suppress_reply_delivery=True, record scope_conflict audit,
    #    enqueue 0 outbox rows, send 0 replies, and allow subsequent valid private replay once.
    audit_db = tmp_path / "r902_feishu.sqlite3"
    settings = feishu_ws.FeishuWsSettings(
        audit_db=str(audit_db),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:*",
        app_id="cli_r902",
        app_secret="sec_r902",
    )

    for label, replay_override in (
        ("group_and_changed_chat_id", {"chat_type": "group", "chat_id": "oc_group"}),
        ("whitespace_only_chat_id", {"chat_type": "p2p", "chat_id": "   "}),
    ):
        mid = f"om_r902_{label}"
        orig_payload = _feishu_p2p_payload(
            text="你好",
            sender="ou_1",
            chat_id="oc_p2p_1",
            chat_type="p2p",
            message_id=mid,
        )
        first_out = feishu_inbound.handle_feishu_payload(
            orig_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert first_out["ok"] is True, label
        assert first_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, label
        cmd_id = first_out["data"]["inbound_result"]["data"]["command_id"]
        delivery_key = f"feishu:{cmd_id}"

        mutated_payload = _feishu_p2p_payload(
            text="你好",
            sender="ou_1",
            chat_id=replay_override["chat_id"],
            chat_type=replay_override["chat_type"],
            message_id=mid,
        )
        bad_replay = feishu_inbound.handle_feishu_payload(
            mutated_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert bad_replay["ok"] is False, label
        assert bad_replay["error"]["code"] == "CHANNEL_NOT_READY", label
        assert bad_replay["data"]["response_text"] == "", label
        assert bad_replay["data"]["inbound_result"]["meta"]["suppress_reply_delivery"] is True, label
        assert bad_replay["data"]["inbound_result"]["meta"]["suppress_reply_reason"] == "ignored_non_private", label
        assert UNKNOWN_PRIVATE_HELP_TEXT not in json.dumps(bad_replay, ensure_ascii=False), label

        # Audit row retains scope_conflict duplicate record.
        with closing(sqlite3.connect(audit_db)) as conn:
            dup_decision = conn.execute(
                "SELECT last_duplicate_decision FROM inbound_command_audit WHERE command_id=?",
                (cmd_id,),
            ).fetchone()
        assert dup_decision == ("scope_conflict",), label

        bad_sends: list[dict[str, Any]] = []
        bad_reply = feishu_ws._maybe_reply(
            inbound=bad_replay,
            settings=settings,
            reply_fn=lambda **kw: (kw["before_send"](), bad_sends.append(dict(kw))) and {
                "code": 0,
                "data": {"message_id": f"never_{label}"},
            },
        )
        assert bad_sends == [], label
        assert bad_reply["attempted"] is False, label
        assert bad_reply["ok"] is True, label
        assert bad_reply["reason"] == "ignored_non_private", label
        assert [
            row for row in BotHostStore(audit_db).list_replies() if row.get("delivery_key") == delivery_key
        ] == [], label

        # Subsequent legitimate private replay delivers once with no reply_payload_conflict, then deduplicates.
        good_replay = feishu_inbound.handle_feishu_payload(
            orig_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert good_replay["ok"] is True, label
        assert good_replay["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, label
        good_sends: list[dict[str, Any]] = []
        good_reply_1 = feishu_ws._maybe_reply(
            inbound=good_replay,
            settings=settings,
            reply_fn=lambda **kw: (kw["before_send"](), good_sends.append(dict(kw))) and {
                "code": 0,
                "data": {"message_id": f"ok_{label}"},
            },
        )
        assert good_reply_1["attempted"] is True and good_reply_1["ok"] is True and good_reply_1["reason"] == "sent", label
        assert len(good_sends) == 1, label
        good_reply_2 = feishu_ws._maybe_reply(
            inbound=good_replay,
            settings=settings,
            reply_fn=lambda **kw: good_sends.append(dict(kw)) or {"code": 0, "data": {"message_id": "never2"}},
        )
        assert good_reply_2["attempted"] is False and good_reply_2["reason"] == "idempotent_replay", label
        assert len(good_sends) == 1, label

    # 2. WeChat polling: same-ID replay of ordinary private help changing only chat_type to "group"
    #    (while keeping private binding & chat_key) MUST stay silent, 0 sends, 0 outbox rows,
    #    then allow legitimate private replay once.
    wx_dir = tmp_path / "r902_wechat"
    wx_state = wx_dir / "state"
    wx_db = wx_dir / "audit.sqlite3"
    _seed_wechat_private_binding(wx_state, user_id="wx_u1", context_token="ctx_r902")
    wx_priv_msg = {
        "from_user_id": "wx_u1",
        "chat_key": "wx_u1",
        "context_token": "ctx_r902",
        "message_id": "wx_r902_grp_replay",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
    }
    wx_first = wechat_inbound.handle_wechat_clawbot_message(
        wx_priv_msg,
        base=wx_dir,
        state_dir=str(wx_state),
        config_path=str(example_config_path),
        audit_db=str(wx_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
    )
    assert wx_first["ok"] is True and wx_first["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT
    wx_cmd_id = wx_first["data"]["inbound_result"]["data"]["command_id"]

    wx_group_msg = {**wx_priv_msg, "chat_type": "group"}
    wx_sent_bad: list[dict[str, Any]] = []

    class _WxGroupReplayClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str = "") -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "1", "message_list": [dict(wx_group_msg)]}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            wx_sent_bad.append(dict(kw))
            return {"ret": 0, "message_id": "never_wx_group"}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_typing(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

    wx_poll_bad = wechat_inbound.poll_wechat_clawbot_once(
        base=wx_dir,
        state_dir=str(wx_state),
        config_path=str(example_config_path),
        audit_db=str(wx_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
        client_factory=_WxGroupReplayClient,
    )
    assert wx_poll_bad["ok"] is False
    assert wx_sent_bad == []
    assert wx_poll_bad["data"]["reply_count"] == 0
    assert wx_poll_bad["data"]["results"][0]["inbound"]["error_code"] == "CHANNEL_NOT_READY"
    assert wx_poll_bad["data"]["results"][0]["reply"]["attempted"] is False
    assert wx_poll_bad["data"]["results"][0]["reply"]["ok"] is True
    assert wx_poll_bad["data"]["results"][0]["reply"]["reason"] == "ignored_non_private"
    assert list(BotHostStore(wx_db).list_replies()) == []
    with closing(sqlite3.connect(wx_db)) as conn:
        assert conn.execute(
            "SELECT last_duplicate_decision FROM inbound_command_audit WHERE command_id=?",
            (wx_cmd_id,),
        ).fetchone() == ("scope_conflict",)

    wx_sent_good: list[dict[str, Any]] = []

    class _WxPrivateReplayClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str = "") -> dict[str, Any]:
            return {"ret": 0, "get_updates_buf": "2", "message_list": [dict(wx_priv_msg)]}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            wx_sent_good.append(dict(kw))
            return {"ret": 0, "message_id": "ok_wx_priv"}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_typing(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

    wx_poll_good = wechat_inbound.poll_wechat_clawbot_once(
        base=wx_dir,
        state_dir=str(wx_state),
        config_path=str(example_config_path),
        audit_db=str(wx_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
        client_factory=_WxPrivateReplayClient,
    )
    assert wx_poll_good["ok"] is True
    assert len(wx_sent_good) == 1
    assert wx_sent_good[0]["text"] == UNKNOWN_PRIVATE_HELP_TEXT

    # 3. Controls: deterministic command (/help) scope conflict still returns CHANNEL_NOT_READY,
    #    and outbox payload conflict protection remains intact.
    cmd_mid = "om_r902_det_cmd"
    cmd_first = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", chat_id="oc_p2p_1", chat_type="p2p", message_id=cmd_mid),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert cmd_first["ok"] is True and bool(cmd_first["data"]["response_text"])
    for label, override in (
        ("det_group_changed_chat", {"chat_type": "group", "chat_id": "oc_group"}),
        ("det_blank_chat", {"chat_type": "p2p", "chat_id": "   "}),
    ):
        cmd_conflict = feishu_inbound.handle_feishu_payload(
            _feishu_p2p_payload(
                text="/help",
                chat_id=override["chat_id"],
                chat_type=override["chat_type"],
                message_id=cmd_mid,
            ),
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert cmd_conflict["ok"] is False, label
        assert cmd_conflict["error"]["code"] == "CHANNEL_NOT_READY", label
        assert bool(cmd_conflict["data"]["response_text"]), label
        assert cmd_conflict["data"]["inbound_result"]["meta"].get("suppress_reply_delivery") is not True, label

    # Outbox payload conflict protection remains enforced on mismatched payload for same delivery_key.
    conflict_store = BotHostStore(audit_db)
    conflict_store.enqueue_reply(delivery_key="feishu:r902_conflict_check", channel="feishu", payload={"text": "v1"})
    with pytest.raises(ReplyPayloadConflictError):
        conflict_store.enqueue_reply(delivery_key="feishu:r902_conflict_check", channel="feishu", payload={"text": "v2"})


def test_r9_03_feishu_auth_retry_expiry_records_attempted_true_on_initial_and_recovery(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.channels.feishu_reply_renderer import render_feishu_conversation_reply
    from src.infrastructure import feishu_bitable, feishu_bot

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    def _set_expiry(db_path: Path, delivery_key: str, *, remaining_sec: float) -> None:
        now = datetime.now(timezone.utc)
        exp = now + timedelta(seconds=remaining_sec)
        created = exp - timedelta(seconds=1800)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "UPDATE bot_reply_outbox SET created_at=?, payload_expires_at=? WHERE delivery_key=?",
                (created.isoformat(), exp.isoformat(), delivery_key),
            )

    # ------------------------------------------------------------------
    # 1. Initial send (_maybe_reply + _record_reply_receipt) using real feishu_bot.reply_message
    #    and real feishu-channel plugin: 0.65s TTL, first POST sleeps 0.9s and raises FeishuAuthError,
    #    token refreshes, second pre-send guard blocks expiry ->
    #    token_calls=2, post_calls=1, attempted=True, ok=False, reason="reply_payload_expired",
    #    outbox terminal_failed/{}, audit writes data.reply receipt with attempted=True.
    # ------------------------------------------------------------------
    db_init = tmp_path / "r903_init.sqlite3"
    settings_init = feishu_ws.FeishuWsSettings(
        audit_db=str(db_init),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r903",
        app_secret="sec_r903",
    )
    inb_init = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 首发认证重试跨期", message_id="om_r903_init"),
        config_path=str(example_config_path),
        audit_db=str(db_init),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_init.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_init = inb_init["data"]["inbound_result"]["data"]["command_id"]
    key_init = f"feishu:{cmd_init}"
    orig_enqueue = BotHostStore.enqueue_reply

    def _enqueue_shorten_init(self: BotHostStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
        row = orig_enqueue(self, *args, **kwargs)
        if kwargs.get("delivery_key") == key_init:
            _set_expiry(db_init, key_init, remaining_sec=0.65)
        return row

    init_token_calls = 0
    init_post_calls = 0

    def _fake_token_init(_app_id: str, _app_secret: str, **_kw: Any) -> str:
        nonlocal init_token_calls
        init_token_calls += 1
        return f"tok_init_{init_token_calls}"

    def _fake_http_init(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal init_post_calls
        init_post_calls += 1
        if init_post_calls == 1:
            time.sleep(0.9)
            raise feishu_bitable.FeishuAuthError("synthetic auth rejected", code=99991663)
        raise AssertionError("second POST must not run after TTL expiry")

    with monkeypatch.context() as mp:
        mp.setattr(BotHostStore, "enqueue_reply", _enqueue_shorten_init)
        mp.setattr(feishu_bitable, "get_tenant_access_token", _fake_token_init)
        out_init = feishu_ws._maybe_reply(
            inbound=inb_init,
            settings=settings_init,
            reply_fn=lambda **kw: feishu_bot.reply_message(**kw, http_json_fn=_fake_http_init),
        )
    feishu_ws._record_reply_receipt(inbound=inb_init, settings=settings_init, reply_status=out_init)
    assert init_token_calls == 2
    assert init_post_calls == 1
    assert out_init["attempted"] is True
    assert out_init["ok"] is False
    assert out_init["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_init)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_init,),
        ).fetchone() == ("terminal_failed", "{}")
        audit_row = conn.execute(
            "SELECT response_json FROM inbound_command_audit WHERE command_id=?",
            (cmd_init,),
        ).fetchone()
    assert audit_row is not None
    audit_reply = (json.loads(audit_row[0]).get("data") or {}).get("reply")
    assert isinstance(audit_reply, dict)
    assert audit_reply["attempted"] is True
    assert audit_reply["ok"] is False
    assert audit_reply["reason"] == "reply_payload_expired"

    # ------------------------------------------------------------------
    # 2. Recovery path (_retry_pending_feishu_reply): first POST expires the row
    #    and raises FeishuAuthError -> token refreshes, second guard blocks ->
    #    token_calls=2, post_calls=1, attempted=True, ok=False, reason="reply_payload_expired",
    #    outbox terminal_failed/{}, next recovery returns outbox_empty.
    # ------------------------------------------------------------------
    db_rec = tmp_path / "r903_rec.sqlite3"
    settings_rec = feishu_ws.FeishuWsSettings(
        audit_db=str(db_rec),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r903",
        app_secret="sec_r903",
    )
    inb_rec = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 恢复认证重试跨期", message_id="om_r903_rec"),
        config_path=str(example_config_path),
        audit_db=str(db_rec),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_rec.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_rec = inb_rec["data"]["inbound_result"]["data"]["command_id"]
    key_rec = f"feishu:{cmd_rec}"
    BotHostStore(db_rec).enqueue_reply(
        delivery_key=key_rec,
        channel="feishu",
        payload=render_feishu_conversation_reply(
            message_id="om_r903_rec",
            text=PROMPT_NOT_OPEN_TEXT,
            reply_in_thread=False,
            max_chars=3500,
            render_route="analysis_prompt_not_open",
        ),
        authorization=InboundAuditStore(str(db_rec)).replay_authorization(cmd_rec),
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    _set_expiry(db_rec, key_rec, remaining_sec=0.65)
    rec_token_calls = 0
    rec_post_calls = 0

    def _fake_token_rec(_app_id: str, _app_secret: str, **_kw: Any) -> str:
        nonlocal rec_token_calls
        rec_token_calls += 1
        return f"tok_rec_{rec_token_calls}"

    def _fake_http_rec(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal rec_post_calls
        rec_post_calls += 1
        if rec_post_calls == 1:
            _set_expiry(db_rec, key_rec, remaining_sec=-5.0)
            raise feishu_bitable.FeishuAuthError("synthetic auth rejected", code=99991663)
        raise AssertionError("second POST must not run after expiry")

    with monkeypatch.context() as mp:
        mp.setattr(feishu_bitable, "get_tenant_access_token", _fake_token_rec)
        out_rec = feishu_ws._retry_pending_feishu_reply(
            settings=settings_rec,
            reply_fn=lambda **kw: feishu_bot.reply_message(**kw, http_json_fn=_fake_http_rec),
        )
    assert rec_token_calls == 2
    assert rec_post_calls == 1
    assert out_rec["attempted"] is True
    assert out_rec["ok"] is False
    assert out_rec["reason"] == "reply_payload_expired"
    with closing(sqlite3.connect(db_rec)) as conn:
        assert conn.execute(
            "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key=?",
            (key_rec,),
        ).fetchone() == ("terminal_failed", "{}")
    assert feishu_ws._retry_pending_feishu_reply(
        settings=settings_rec,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("terminal expired row must never retry")),
    )["reason"] == "outbox_empty"

    # ------------------------------------------------------------------
    # 3. Control A (non-expired auth retry): first POST raises FeishuAuthError,
    #    refresh succeeds within TTL, second POST succeeds ->
    #    token_calls=2, post_calls=2, attempted=True, ok=True, reason="sent", receipt recorded.
    # ------------------------------------------------------------------
    db_ok = tmp_path / "r903_ok.sqlite3"
    settings_ok = feishu_ws.FeishuWsSettings(
        audit_db=str(db_ok),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r903",
        app_secret="sec_r903",
    )
    inb_ok = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 未跨期认证重试成功", message_id="om_r903_ok"),
        config_path=str(example_config_path),
        audit_db=str(db_ok),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_ok.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_ok = inb_ok["data"]["inbound_result"]["data"]["command_id"]
    ok_token_calls = 0
    ok_post_calls = 0

    def _fake_token_ok(_app_id: str, _app_secret: str, **_kw: Any) -> str:
        nonlocal ok_token_calls
        ok_token_calls += 1
        return f"tok_ok_{ok_token_calls}"

    def _fake_http_ok(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal ok_post_calls
        ok_post_calls += 1
        if ok_post_calls == 1:
            raise feishu_bitable.FeishuAuthError("synthetic first auth rejected", code=99991663)
        return {"code": 0, "data": {"message_id": "sent_r903_ok"}}

    with monkeypatch.context() as mp:
        mp.setattr(feishu_bitable, "get_tenant_access_token", _fake_token_ok)
        out_ok = feishu_ws._maybe_reply(
            inbound=inb_ok,
            settings=settings_ok,
            reply_fn=lambda **kw: feishu_bot.reply_message(**kw, http_json_fn=_fake_http_ok),
        )
    feishu_ws._record_reply_receipt(inbound=inb_ok, settings=settings_ok, reply_status=out_ok)
    assert ok_token_calls == 2
    assert ok_post_calls == 2
    assert out_ok["attempted"] is True
    assert out_ok["ok"] is True
    assert out_ok["reason"] == "sent"
    with closing(sqlite3.connect(db_ok)) as conn:
        audit_ok = conn.execute(
            "SELECT response_json FROM inbound_command_audit WHERE command_id=?",
            (cmd_ok,),
        ).fetchone()
    assert audit_ok is not None
    ok_reply = (json.loads(audit_ok[0]).get("data") or {}).get("reply")
    assert isinstance(ok_reply, dict)
    assert ok_reply["attempted"] is True and ok_reply["ok"] is True and ok_reply["reason"] == "sent"

    # ------------------------------------------------------------------
    # 4. Control B (0-POST pre-send expiry during initial token fetch):
    #    token fetch expires row BEFORE first POST -> token_calls=1, post_calls=0,
    #    attempted MUST remain False, reason="reply_payload_expired".
    # ------------------------------------------------------------------
    db_zero = tmp_path / "r903_zero.sqlite3"
    settings_zero = feishu_ws.FeishuWsSettings(
        audit_db=str(db_zero),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1",
        app_id="cli_r903",
        app_secret="sec_r903",
    )
    inb_zero = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/prompt 零传输跨期", message_id="om_r903_zero"),
        config_path=str(example_config_path),
        audit_db=str(db_zero),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings_zero.app_id},
        allowed_senders="feishu:ou_1",
    )
    cmd_zero = inb_zero["data"]["inbound_result"]["data"]["command_id"]
    key_zero = f"feishu:{cmd_zero}"
    BotHostStore(db_zero).enqueue_reply(
        delivery_key=key_zero,
        channel="feishu",
        payload=render_feishu_conversation_reply(
            message_id="om_r903_zero",
            text=PROMPT_NOT_OPEN_TEXT,
            reply_in_thread=False,
            max_chars=3500,
            render_route="analysis_prompt_not_open",
        ),
        authorization=InboundAuditStore(str(db_zero)).replay_authorization(cmd_zero),
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    zero_token_calls = 0
    zero_post_calls = 0

    def _fake_token_zero(_app_id: str, _app_secret: str, **_kw: Any) -> str:
        nonlocal zero_token_calls
        zero_token_calls += 1
        _set_expiry(db_zero, key_zero, remaining_sec=-5.0)
        return "tok_zero_1"

    def _fake_http_zero(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal zero_post_calls
        zero_post_calls += 1
        raise AssertionError("0-POST expired row must never POST")

    with monkeypatch.context() as mp:
        mp.setattr(feishu_bitable, "get_tenant_access_token", _fake_token_zero)
        out_zero = feishu_ws._retry_pending_feishu_reply(
            settings=settings_zero,
            reply_fn=lambda **kw: feishu_bot.reply_message(**kw, http_json_fn=_fake_http_zero),
        )
    assert zero_token_calls == 1
    assert zero_post_calls == 0
    assert out_zero["attempted"] is False
    assert out_zero["ok"] is False
    assert out_zero["reason"] == "reply_payload_expired"


def test_r10_01_private_help_replay_p2p_scope_conflict_and_eio_preserve_delivery_key(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot import config_scope

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    audit_db = tmp_path / "r1001_feishu.sqlite3"
    settings = feishu_ws.FeishuWsSettings(
        audit_db=str(audit_db),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:*",
        app_id="cli_r1001",
        app_secret="sec_r1001",
    )

    orig_load_runtime_config = config_scope.load_runtime_config

    for label, mode in (
        ("p2p_changed_chat_id", "changed_p2p_chat"),
        ("p2p_single_eio", "single_eio"),
    ):
        mid = f"om_r1001_{label}"
        orig_payload = _feishu_p2p_payload(
            text="你好",
            sender="ou_1",
            chat_id="oc_p2p_1",
            chat_type="p2p",
            message_id=mid,
        )
        # First call: audited, NOT enqueued into outbox.
        first_out = feishu_inbound.handle_feishu_payload(
            orig_payload,
            config_path=str(example_config_path),
            audit_db=str(audit_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": settings.app_id},
            allowed_senders="feishu:*",
        )
        assert first_out["ok"] is True, label
        assert first_out["data"]["response_text"] == UNKNOWN_PRIVATE_HELP_TEXT, label
        cmd_id = first_out["data"]["inbound_result"]["data"]["command_id"]
        delivery_key = f"feishu:{cmd_id}"

        sends: list[dict[str, Any]] = []

        def _fake_reply(**kw: Any) -> dict[str, Any]:
            kw["before_send"]()
            sends.append(dict(kw))
            return {"code": 0, "data": {"message_id": f"sent_{label}_{len(sends)}"}}

        if mode == "changed_p2p_chat":
            conflict_payload = _feishu_p2p_payload(
                text="你好",
                sender="ou_1",
                chat_id="oc_p2p_2",
                chat_type="p2p",
                message_id=mid,
            )
            conflict_event = feishu_ws.handle_feishu_ws_event(
                conflict_payload,
                settings=settings,
                reply_fn=_fake_reply,
                react_in_handler=False,
            )
        else:
            eio_calls = 0

            def _flaky_load_runtime_config(*args: Any, **kwargs: Any) -> Any:
                nonlocal eio_calls
                eio_calls += 1
                if eio_calls == 1:
                    raise OSError(5, "Input/output error")
                return orig_load_runtime_config(*args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(config_scope, "load_runtime_config", _flaky_load_runtime_config)
                conflict_event = feishu_ws.handle_feishu_ws_event(
                    orig_payload,
                    settings=settings,
                    reply_fn=_fake_reply,
                    react_in_handler=False,
                )
            assert eio_calls == 1, label

        assert conflict_event["ok"] is False, label
        assert conflict_event["error"]["code"] == "CHANNEL_NOT_READY", label
        assert conflict_event["data"]["reply"]["attempted"] is False, label
        assert conflict_event["data"]["reply"]["ok"] is True, label
        assert conflict_event["data"]["reply"]["reason"] == "scope_conflict", label
        assert sends == [], label
        assert [
            row for row in BotHostStore(audit_db).list_replies() if row.get("delivery_key") == delivery_key
        ] == [], label
        with closing(sqlite3.connect(audit_db)) as conn:
            assert conn.execute(
                "SELECT last_duplicate_decision FROM inbound_command_audit WHERE command_id=?",
                (cmd_id,),
            ).fetchone() == ("scope_conflict",), label

        # Subsequent legitimate original-chat replay succeeds once with NO reply_payload_conflict.
        recover_1 = feishu_ws.handle_feishu_ws_event(
            orig_payload,
            settings=settings,
            reply_fn=_fake_reply,
            react_in_handler=False,
        )
        assert recover_1["ok"] is True, label
        assert recover_1["data"]["reply"]["attempted"] is True, label
        assert recover_1["data"]["reply"]["ok"] is True, label
        assert recover_1["data"]["reply"]["reason"] == "sent", label
        assert len(sends) == 1, label
        outbox_rows = [
            row for row in BotHostStore(audit_db).list_replies() if row.get("delivery_key") == delivery_key
        ]
        assert len(outbox_rows) == 1 and outbox_rows[0]["status"] == "delivered", label

        # Second legitimate replay deduplicates cleanly with zero extra sends.
        recover_2 = feishu_ws.handle_feishu_ws_event(
            orig_payload,
            settings=settings,
            reply_fn=_fake_reply,
            react_in_handler=False,
        )
        assert recover_2["ok"] is True, label
        assert recover_2["data"]["reply"]["attempted"] is False, label
        assert recover_2["data"]["reply"]["ok"] is True, label
        assert recover_2["data"]["reply"]["reason"] == "idempotent_replay", label
        assert len(sends) == 1, label

    # Control: explicit deterministic /help retains non-suppressed CHANNEL_NOT_READY under p2p scope conflict & EIO.
    cmd_mid = "om_r1001_det_help"
    cmd_orig = _feishu_p2p_payload(
        text="/help",
        sender="ou_1",
        chat_id="oc_p2p_1",
        chat_type="p2p",
        message_id=cmd_mid,
    )
    cmd_first = feishu_inbound.handle_feishu_payload(
        cmd_orig,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert cmd_first["ok"] is True and bool(cmd_first["data"]["response_text"])
    cmd_changed = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(
            text="/help",
            sender="ou_1",
            chat_id="oc_p2p_2",
            chat_type="p2p",
            message_id=cmd_mid,
        ),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": settings.app_id},
        allowed_senders="feishu:*",
    )
    assert cmd_changed["ok"] is False
    assert cmd_changed["error"]["code"] == "CHANNEL_NOT_READY"
    assert bool(cmd_changed["data"]["response_text"])
    assert cmd_changed["data"]["inbound_result"]["meta"].get("suppress_reply_delivery") is not True

    # Control: outbox payload digest conflict protection remains intact.
    conflict_store = BotHostStore(audit_db)
    conflict_store.enqueue_reply(delivery_key="feishu:r1001_conflict_check", channel="feishu", payload={"text": "v1"})
    with pytest.raises(ReplyPayloadConflictError):
        conflict_store.enqueue_reply(delivery_key="feishu:r1001_conflict_check", channel="feishu", payload={"text": "v2"})


def test_r10_02_silent_group_and_completed_sensitive_replays_stay_silent_under_eio_and_scope_conflict(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot import config_scope

    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    orig_load_runtime_config = config_scope.load_runtime_config

    # 1. Group "你好" and group "/prompt test": round 1 silent, round 2 identical replay + single EIO stays silent
    #    with 0 sends / 0 outbox rows (never deterministic), round 3 normal replay stays silent.
    for label, text, expected_decision, expected_r2_reason, expected_r3_reason in (
        ("group_hello", "你好", "ignored_non_private", "ignored_non_private", "empty_response"),
        ("group_prompt", "/prompt test", "analysis_ignored", "analysis_ignored", "sensitive_idempotent_replay"),
    ):
        db_path = tmp_path / f"r1002_{label}.sqlite3"
        settings = feishu_ws.FeishuWsSettings(
            audit_db=str(db_path),
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            allowed_senders="feishu:*",
            app_id="cli_r1002",
            app_secret="sec_r1002",
        )
        group_payload = _feishu_p2p_payload(
            text=text,
            sender="ou_1",
            chat_id="oc_group",
            chat_type="group",
            message_id=f"om_r1002_{label}",
        )
        sends: list[dict[str, Any]] = []

        def _fake_reply(**kw: Any) -> dict[str, Any]:
            kw["before_send"]()
            sends.append(dict(kw))
            return {"code": 0, "data": {"message_id": f"never_{label}"}}

        round1 = feishu_ws.handle_feishu_ws_event(
            group_payload,
            settings=settings,
            reply_fn=_fake_reply,
            react_in_handler=False,
        )
        assert round1["ok"] is True, label
        assert round1["data"]["reply"]["attempted"] is False, label
        assert round1["data"]["reply"]["reason"] == "empty_response", label
        assert sends == [], label
        assert list(BotHostStore(db_path).list_replies()) == [], label

        eio_calls = 0

        def _flaky_load(*args: Any, **kwargs: Any) -> Any:
            nonlocal eio_calls
            eio_calls += 1
            if eio_calls == 1:
                raise OSError(5, "Input/output error")
            return orig_load_runtime_config(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(config_scope, "load_runtime_config", _flaky_load)
            round2 = feishu_ws.handle_feishu_ws_event(
                group_payload,
                settings=settings,
                reply_fn=_fake_reply,
                react_in_handler=False,
            )
        assert eio_calls == 1, label
        assert round2["ok"] is False, label
        assert round2["error"]["code"] == "CHANNEL_NOT_READY", label
        assert round2["data"]["reply"]["attempted"] is False, label
        assert round2["data"]["reply"]["ok"] is True, label
        assert round2["data"]["reply"]["reason"] == expected_r2_reason, label
        assert sends == [], label
        assert list(BotHostStore(db_path).list_replies()) == [], label
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT decision, execution_state, last_duplicate_decision FROM inbound_command_audit"
            ).fetchone()
        assert row == (expected_decision, "completed", "scope_conflict"), label

        round3 = feishu_ws.handle_feishu_ws_event(
            group_payload,
            settings=settings,
            reply_fn=_fake_reply,
            react_in_handler=False,
        )
        assert round3["ok"] is True, label
        assert round3["data"]["reply"]["attempted"] is False, label
        assert round3["data"]["reply"]["ok"] is True, label
        assert round3["data"]["reply"]["reason"] == expected_r3_reason, label
        assert sends == [], label
        assert list(BotHostStore(db_path).list_replies()) == [], label

        if label == "group_prompt":
            # Different-text replay after recovery still rejects with PERMISSION_DENIED (payload_conflict).
            mutated = _feishu_p2p_payload(
                text="/prompt different",
                sender="ou_1",
                chat_id="oc_group",
                chat_type="group",
                message_id=f"om_r1002_{label}",
            )
            diff_out = feishu_inbound.handle_feishu_payload(
                mutated,
                config_path=str(example_config_path),
                audit_db=str(db_path),
                bot_config_path=str(bot_cfg),
                bot_reply_options={"reply_sender_identity": settings.app_id},
                allowed_senders="feishu:*",
            )
            assert diff_out["ok"] is False and diff_out["error"]["code"] == "PERMISSION_DENIED"
            with closing(sqlite3.connect(db_path)) as conn:
                assert conn.execute(
                    "SELECT last_duplicate_decision FROM inbound_command_audit"
                ).fetchone() == ("payload_conflict",)

    # 2. Audited-but-not-enqueued private "/prompt test" replayed as group, blank chat_id, or single EIO
    #    MUST remain silent with 0 sends / 0 outbox rows and preserve scope_conflict audit.
    priv_db = tmp_path / "r1002_priv_prompt.sqlite3"
    priv_settings = feishu_ws.FeishuWsSettings(
        audit_db=str(priv_db),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:*",
        app_id="cli_r1002",
        app_secret="sec_r1002",
    )
    priv_mid = "om_r1002_priv_prompt"
    priv_orig = _feishu_p2p_payload(
        text="/prompt test",
        sender="ou_1",
        chat_id="oc_p2p_1",
        chat_type="p2p",
        message_id=priv_mid,
    )
    priv_first = feishu_inbound.handle_feishu_payload(
        priv_orig,
        config_path=str(example_config_path),
        audit_db=str(priv_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": priv_settings.app_id},
        allowed_senders="feishu:*",
    )
    assert priv_first["ok"] is True and priv_first["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT
    priv_sends: list[dict[str, Any]] = []

    def _priv_fake_reply(**kw: Any) -> dict[str, Any]:
        kw["before_send"]()
        priv_sends.append(dict(kw))
        return {"code": 0, "data": {"message_id": "never_priv"}}

    for label, override in (
        ("priv_prompt_to_group", {"chat_type": "group", "chat_id": "oc_group"}),
        ("priv_prompt_blank_chat", {"chat_type": "p2p", "chat_id": "   "}),
    ):
        bad_evt = feishu_ws.handle_feishu_ws_event(
            _feishu_p2p_payload(
                text="/prompt test",
                sender="ou_1",
                chat_id=override["chat_id"],
                chat_type=override["chat_type"],
                message_id=priv_mid,
            ),
            settings=priv_settings,
            reply_fn=_priv_fake_reply,
            react_in_handler=False,
        )
        assert bad_evt["ok"] is False, label
        assert bad_evt["error"]["code"] == "CHANNEL_NOT_READY", label
        assert bad_evt["data"]["reply"]["attempted"] is False, label
        assert bad_evt["data"]["reply"]["ok"] is True, label
        assert bad_evt["data"]["reply"]["reason"] == "sensitive_idempotent_replay", label
        assert priv_sends == [], label
        assert list(BotHostStore(priv_db).list_replies()) == [], label

    # Control: explicit deterministic /help in group under EIO still rejects scope conflict without silent suppression.
    det_db = tmp_path / "r1002_det_group.sqlite3"
    det_payload = _feishu_p2p_payload(
        text="/help",
        sender="ou_1",
        chat_id="oc_group",
        chat_type="group",
        message_id="om_r1002_det_group_help",
    )
    det_first = feishu_inbound.handle_feishu_payload(
        det_payload,
        config_path=str(example_config_path),
        audit_db=str(det_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": priv_settings.app_id},
        allowed_senders="feishu:*",
    )
    assert det_first["ok"] is True and bool(det_first["data"]["response_text"])
    det_eio_calls = 0

    def _det_flaky_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal det_eio_calls
        det_eio_calls += 1
        if det_eio_calls == 1:
            raise OSError(5, "Input/output error")
        return orig_load_runtime_config(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(config_scope, "load_runtime_config", _det_flaky_load)
        det_replay = feishu_inbound.handle_feishu_payload(
            det_payload,
            config_path=str(example_config_path),
            audit_db=str(det_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": priv_settings.app_id},
            allowed_senders="feishu:*",
        )
    assert det_eio_calls == 1
    assert det_replay["ok"] is False
    assert det_replay["error"]["code"] == "CHANNEL_NOT_READY"
    assert bool(det_replay["data"]["response_text"])
    assert det_replay["data"]["inbound_result"]["meta"].get("suppress_reply_delivery") is not True


def test_r11_01_sensitive_payload_and_sender_conflicts_suppress_outbox_delivery(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Feishu WS: group & private "/prompt test" -> same-ID payload_conflict ("/prompt different")
    #    and same-ID allowed sender_conflict (ou_1 -> ou_2) MUST preserve PERMISSION_DENIED + audit,
    #    suppress reply delivery before outbox enqueue (0 new rows, no pending/deterministic, no recovery work),
    #    and keep subsequent legitimate original replay as sensitive_idempotent_replay with no extra send.
    for chat_label, chat_type, chat_id, expected_r1_sends in (
        ("group", "group", "oc_r11_group", 0),
        ("private", "p2p", "oc_r11_p2p", 1),
    ):
        for conflict_kind in ("payload_conflict", "sender_conflict"):
            case_label = f"{chat_label}_{conflict_kind}"
            db_path = tmp_path / f"r1101_feishu_{case_label}.sqlite3"
            settings = feishu_ws.FeishuWsSettings(
                audit_db=str(db_path),
                config_path=str(example_config_path),
                bot_config_path=str(bot_cfg),
                allowed_senders="feishu:*",
                app_id="cli_r1101",
                app_secret="sec_r1101",
            )
            mid = f"om_r1101_{case_label}"
            orig_payload = _feishu_p2p_payload(
                text="/prompt test",
                sender="ou_1",
                chat_id=chat_id,
                chat_type=chat_type,
                message_id=mid,
            )
            sends: list[dict[str, Any]] = []

            def _fake_reply(**kw: Any) -> dict[str, Any]:
                kw["before_send"]()
                sends.append(dict(kw))
                return {"code": 0, "data": {"message_id": f"sent_{case_label}_{len(sends)}"}}

            round1 = feishu_ws.handle_feishu_ws_event(
                orig_payload,
                settings=settings,
                reply_fn=_fake_reply,
                react_in_handler=False,
            )
            assert round1["ok"] is True, case_label
            assert len(sends) == expected_r1_sends, case_label
            outbox_before = list(BotHostStore(db_path).list_replies())
            keys_before = [row["delivery_key"] for row in outbox_before]
            assert len(keys_before) == expected_r1_sends, case_label
            if expected_r1_sends == 1:
                assert outbox_before[0]["status"] == "delivered", case_label
                assert outbox_before[0]["reply_route"] == ANALYSIS_REPLY_ROUTE, case_label

            if conflict_kind == "payload_conflict":
                conflict_payload = _feishu_p2p_payload(
                    text="/prompt different",
                    sender="ou_1",
                    chat_id=chat_id,
                    chat_type=chat_type,
                    message_id=mid,
                )
                expected_dup_sender = "ou_1"
            else:
                conflict_payload = _feishu_p2p_payload(
                    text="/prompt test",
                    sender="ou_2",
                    chat_id=chat_id,
                    chat_type=chat_type,
                    message_id=mid,
                )
                expected_dup_sender = "ou_2"

            round2 = feishu_ws.handle_feishu_ws_event(
                conflict_payload,
                settings=settings,
                reply_fn=_fake_reply,
                react_in_handler=False,
            )
            assert round2["ok"] is False, case_label
            assert round2["error"]["code"] == "PERMISSION_DENIED", case_label
            assert round2["data"]["reply"] == {
                "attempted": False,
                "ok": True,
                "reason": conflict_kind,
            }, case_label
            assert len(sends) == expected_r1_sends, case_label

            outbox_after = list(BotHostStore(db_path).list_replies())
            assert [row["delivery_key"] for row in outbox_after] == keys_before, case_label
            assert all(row["status"] != "pending" for row in outbox_after), case_label
            assert BotHostStore(db_path).has_reply_recovery_work() is False, case_label
            retry_out = feishu_ws._retry_pending_feishu_reply(
                settings=settings,
                reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("conflict must not enqueue recovery work")),
            )
            assert retry_out["reason"] == "outbox_empty", case_label

            with closing(sqlite3.connect(db_path)) as conn:
                audit_rows = conn.execute(
                    "SELECT sender_id, execution_state, last_duplicate_sender_id, last_duplicate_decision "
                    "FROM inbound_command_audit"
                ).fetchall()
            assert audit_rows == [("ou_1", "completed", expected_dup_sender, conflict_kind)], case_label

            # Legitimate original replay still deduplicates cleanly with no extra send or outbox row.
            round3 = feishu_ws.handle_feishu_ws_event(
                orig_payload,
                settings=settings,
                reply_fn=_fake_reply,
                react_in_handler=False,
            )
            assert round3["ok"] is True, case_label
            assert round3["data"]["reply"]["attempted"] is False, case_label
            assert round3["data"]["reply"]["ok"] is True, case_label
            assert round3["data"]["reply"]["reason"] == "sensitive_idempotent_replay", case_label
            assert len(sends) == expected_r1_sends, case_label
            assert [row["delivery_key"] for row in BotHostStore(db_path).list_replies()] == keys_before, case_label

    # Direct inbound meta check: sensitive sender_conflict & payload_conflict suppress delivery
    # without mislabeling conflict as idempotent_replay or leaking original_command_id.
    direct_db = tmp_path / "r1101_direct_meta.sqlite3"
    direct_orig = _feishu_p2p_payload(
        text="/prompt test",
        sender="ou_1",
        chat_id="oc_r11_direct",
        chat_type="p2p",
        message_id="om_r11_direct_1",
    )
    first_direct = feishu_inbound.handle_feishu_payload(
        direct_orig,
        config_path=str(example_config_path),
        audit_db=str(direct_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": "cli_r1101"},
        allowed_senders="feishu:*",
    )
    assert first_direct["ok"] is True
    for label, payload, expected_reason in (
        (
            "direct_sender_conflict",
            _feishu_p2p_payload(
                text="/prompt test",
                sender="ou_2",
                chat_id="oc_r11_direct",
                chat_type="p2p",
                message_id="om_r11_direct_1",
            ),
            "sender_conflict",
        ),
        (
            "direct_payload_conflict",
            _feishu_p2p_payload(
                text="/prompt different",
                sender="ou_1",
                chat_id="oc_r11_direct",
                chat_type="p2p",
                message_id="om_r11_direct_1",
            ),
            "payload_conflict",
        ),
    ):
        res = feishu_inbound.handle_feishu_payload(
            payload,
            config_path=str(example_config_path),
            audit_db=str(direct_db),
            bot_config_path=str(bot_cfg),
            bot_reply_options={"reply_sender_identity": "cli_r1101"},
            allowed_senders="feishu:*",
        )
        assert res["ok"] is False and res["error"]["code"] == "PERMISSION_DENIED", label
        assert res["data"]["response_text"] == "", label
        meta = res["data"]["inbound_result"]["meta"]
        assert meta["suppress_reply_delivery"] is True, label
        assert meta["suppress_reply_reason"] == expected_reason, label
        assert meta["reply_route"] == ANALYSIS_REPLY_ROUTE, label
        assert meta.get("idempotent_replay") is not True, label
        assert "original_command_id" not in meta, label

    # 2. WeChat polling: same-ID original -> mutated "/prompt different" (with distinct context_token)
    #    -> original. Mutated poll MUST reject with PERMISSION_DENIED + payload_conflict audit,
    #    insert 0 new outbox rows (no pending/deterministic, no context_token retention),
    #    and keep total sends == 1 across all 3 polls.
    wx_dir = tmp_path / "r1101_wechat"
    wx_state = wx_dir / "state"
    wx_db = wx_dir / "audit.sqlite3"
    _seed_wechat_private_binding(wx_state, user_id="wx_u1", context_token="ctx_r11_orig")
    wx_orig_msg = {
        "from_user_id": "wx_u1",
        "chat_key": "wx_u1",
        "context_token": "ctx_r11_orig",
        "message_id": "wx_r1101_prompt",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt test"}}],
    }
    wx_diff_msg = {
        "from_user_id": "wx_u1",
        "chat_key": "wx_u1",
        "context_token": "ctx_r11_conflict_probe",
        "message_id": "wx_r1101_prompt",
        "chat_type": "private",
        "item_list": [{"type": 1, "text_item": {"text": "/prompt different"}}],
    }
    wx_sends: list[dict[str, Any]] = []
    wx_batches = [
        ("1", [dict(wx_orig_msg)]),
        ("2", [dict(wx_diff_msg)]),
        ("3", [dict(wx_orig_msg)]),
    ]

    class _WxPollClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_updates(self, *, get_updates_buf: str = "") -> dict[str, Any]:
            next_buf, msgs = wx_batches.pop(0)
            return {"ret": 0, "get_updates_buf": next_buf, "message_list": msgs}

        def send_text_message(self, **kw: Any) -> dict[str, Any]:
            wx_sends.append(dict(kw))
            return {"ret": 0, "message_id": f"wx_sent_{len(wx_sends)}"}

        def get_config(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

        def send_typing(self, **_kw: Any) -> dict[str, Any]:
            return {"ret": 0}

    poll_kwargs = dict(
        base=wx_dir,
        state_dir=str(wx_state),
        config_path=str(example_config_path),
        audit_db=str(wx_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="wechat:wx_u1",
        client_factory=_WxPollClient,
    )
    wx_p1 = wechat_inbound.poll_wechat_clawbot_once(**poll_kwargs)
    assert wx_p1["ok"] is True
    assert len(wx_sends) == 1
    assert wx_sends[0]["text"] == PROMPT_NOT_OPEN_TEXT
    wx_outbox_1 = list(BotHostStore(wx_db).list_replies())
    assert len(wx_outbox_1) == 1
    wx_orig_key = wx_outbox_1[0]["delivery_key"]
    assert wx_outbox_1[0]["status"] == "delivered"
    assert wx_outbox_1[0]["reply_route"] == ANALYSIS_REPLY_ROUTE

    wx_p2 = wechat_inbound.poll_wechat_clawbot_once(**poll_kwargs)
    assert wx_p2["ok"] is False
    assert wx_p2["data"]["reply_count"] == 0
    assert wx_p2["data"]["results"][0]["inbound"]["error_code"] == "PERMISSION_DENIED"
    assert wx_p2["data"]["results"][0]["reply"] == {
        "attempted": False,
        "ok": True,
        "reason": "payload_conflict",
    }
    assert len(wx_sends) == 1
    wx_outbox_2 = list(BotHostStore(wx_db).list_replies())
    assert [row["delivery_key"] for row in wx_outbox_2] == [wx_orig_key]
    assert all(row["status"] != "pending" for row in wx_outbox_2)
    assert BotHostStore(wx_db).has_reply_recovery_work() is False
    with closing(sqlite3.connect(wx_db)) as conn:
        raw_outbox_payloads = [row[0] for row in conn.execute("SELECT payload_json FROM bot_reply_outbox").fetchall()]
        assert all("ctx_r11_conflict_probe" not in str(p or "") for p in raw_outbox_payloads)
        assert conn.execute(
            "SELECT last_duplicate_decision FROM inbound_command_audit"
        ).fetchone() == ("payload_conflict",)

    wx_p3 = wechat_inbound.poll_wechat_clawbot_once(**poll_kwargs)
    assert wx_p3["ok"] is True
    assert wx_p3["data"]["reply_count"] == 0
    assert wx_p3["data"]["results"][0]["reply"]["attempted"] is False
    assert wx_p3["data"]["results"][0]["reply"]["ok"] is True
    assert wx_p3["data"]["results"][0]["reply"]["reason"] == "sensitive_idempotent_replay"
    assert len(wx_sends) == 1
    assert [row["delivery_key"] for row in BotHostStore(wx_db).list_replies()] == [wx_orig_key]

    # 3. Controls:
    #    (a) Non-sensitive existing /help + current sensitive sender_conflict suppresses outbox delivery;
    #    (b) Non-sensitive existing /help + non-sensitive allowed sender_conflict preserves original behavior.
    ctrl_db = tmp_path / "r1101_controls.sqlite3"
    ctrl_settings = feishu_ws.FeishuWsSettings(
        audit_db=str(ctrl_db),
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:*",
        app_id="cli_r1101",
        app_secret="sec_r1101",
    )
    ctrl_mid = "om_r1101_ctrl_help"
    ctrl_first = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", sender="ou_1", chat_id="oc_r11_ctrl", chat_type="p2p", message_id=ctrl_mid),
        config_path=str(example_config_path),
        audit_db=str(ctrl_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": ctrl_settings.app_id},
        allowed_senders="feishu:*",
    )
    assert ctrl_first["ok"] is True and bool(ctrl_first["data"]["response_text"])

    sens_on_det = feishu_ws.handle_feishu_ws_event(
        _feishu_p2p_payload(
            text="/prompt secret_probe",
            sender="ou_2",
            chat_id="oc_r11_ctrl",
            chat_type="p2p",
            message_id=ctrl_mid,
        ),
        settings=ctrl_settings,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("sensitive sender_conflict must not send")),
        react_in_handler=False,
    )
    assert sens_on_det["ok"] is False and sens_on_det["error"]["code"] == "PERMISSION_DENIED"
    assert sens_on_det["data"]["reply"] == {"attempted": False, "ok": True, "reason": "sender_conflict"}
    assert list(BotHostStore(ctrl_db).list_replies()) == []

    det_on_det = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", sender="ou_2", chat_id="oc_r11_ctrl", chat_type="p2p", message_id=ctrl_mid),
        config_path=str(example_config_path),
        audit_db=str(ctrl_db),
        bot_config_path=str(bot_cfg),
        bot_reply_options={"reply_sender_identity": ctrl_settings.app_id},
        allowed_senders="feishu:*",
    )
    assert det_on_det["ok"] is False and det_on_det["error"]["code"] == "PERMISSION_DENIED"
    assert bool(det_on_det["data"]["response_text"])
    assert det_on_det["data"]["inbound_result"]["meta"].get("suppress_reply_delivery") is not True


def test_finding_05_channel_plugin_not_installed_is_temporary_not_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot.control import policy as bot_policy

    def _missing_plugin(channel: str, bot_config_path: str | None = None) -> None:
        del channel, bot_config_path
        raise AgentToolError(
            code="CHANNEL_PLUGIN_NOT_INSTALLED",
            message="channel plugin temporarily unavailable",
        )

    monkeypatch.setattr(bot_policy, "require_inbound_channel", _missing_plugin)

    db_path = tmp_path / "f05_outbox.sqlite3"
    store = BotHostStore(db_path)
    payload = {"message_id": "om_f05", "text": "analysis answer to preserve"}
    store.enqueue_reply(
        delivery_key="feishu:f05_analysis",
        channel="feishu",
        payload=payload,
        authorization={"channel": "feishu", "sender_id": "ou_1"},
        reply_route=ANALYSIS_REPLY_ROUTE,
    )
    record = store.list_replies()[0]

    with pytest.raises(bot_policy.ReplyAuthorizationError) as exc_info:
        bot_policy.check_reply_authorization(
            record,
            channel="feishu",
            current_allowed_senders=lambda: "feishu:ou_1",
            config_key=None,
            config_path=None,
            bot_config_path=None,
        )
    assert exc_info.value.revoked is False
    assert exc_info.value.error_code == "CHANNEL_PLUGIN_NOT_INSTALLED"

    predicate = bot_policy.reply_authorization_predicate(
        lambda rec: bot_policy.check_reply_authorization(
            rec,
            channel="feishu",
            current_allowed_senders=lambda: "feishu:ou_1",
            config_key=None,
            config_path=None,
            bot_config_path=None,
        )
    )
    assert predicate(record) == "temporary_unavailable"

    claimed = store.claim_reply(delivery_key="feishu:f05_analysis", authorize=predicate)
    assert claimed == {"delivery_key": "feishu:f05_analysis", "authorization_blocked": True}
    after = store.list_replies()[0]
    assert after["status"] == "pending"
    assert json.loads(after["payload_json"]) == payload


def test_finding_08_claim_message_analysis_control_conflict_suppressed_and_early_sensitive_errors_tagged(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_db = tmp_path / "f08.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    # 1. Seed feishu:analysis_control subrow, then send conflicting /help via feishu_ws -> suppressed & zero outbox rows.
    orig_payload = _feishu_p2p_payload(text="取消当前分析，改为 /prompt F08", message_id="om_f08_conflict")
    pre = feishu_inbound.prepare_feishu_analysis_control(
        orig_payload,
        allowed_senders="feishu:ou_1",
        config_key=None,
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        received_monotonic=time.monotonic(),
        bot_config_path=str(bot_cfg),
    )
    assert pre is not None and pre["status"] == "no_active_run"

    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1,feishu:ou_2",
        app_id="app_f08",
        app_secret="sec_f08",
    )
    swapped_inbound = feishu_inbound.handle_feishu_payload(
        _feishu_p2p_payload(text="/help", message_id="om_f08_conflict"),
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        allowed_senders="feishu:ou_1,feishu:ou_2",
    )
    assert swapped_inbound["ok"] is False and swapped_inbound["error"]["code"] == "PERMISSION_DENIED"
    inbound_res = swapped_inbound["data"]["inbound_result"]
    assert inbound_res["meta"]["suppress_reply_delivery"] is True
    assert inbound_res["meta"]["suppress_reply_reason"] == "analysis_control_conflict"
    assert inbound_res["meta"]["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert inbound_res["data"]["response_text"] == ""

    swapped_ws = feishu_ws.handle_feishu_ws_event(
        _feishu_p2p_payload(text="/help", message_id="om_f08_conflict"),
        settings=settings,
        reply_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("analysis_control conflict must be silent")),
        react_in_handler=False,
    )
    assert swapped_ws["ok"] is False and swapped_ws["error"]["code"] == "PERMISSION_DENIED"
    assert swapped_ws["data"]["reply"] == {"attempted": False, "ok": True, "reason": "analysis_control_conflict"}
    assert list(BotHostStore(audit_db).list_replies()) == []

    # 2. Early timeout and find_by_message error on sensitive /prompt still attach analysis route metadata.
    expired_req = replace(
        _private_req(
            "/prompt F08_EXPIRED",
            "om_f08_exp",
            sender_id="ou_evil",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        received_monotonic=time.monotonic() - 300.0,
    )
    exp_out = handle_bot_request(expired_req, allowed_senders="feishu:ou_1")
    assert exp_out["ok"] is False
    assert exp_out["meta"]["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert exp_out["meta"]["sensitivity"] == "analysis_prompt"

    def _boom_find(self: InboundAuditStore, **_kw: Any) -> Any:
        raise AgentToolError(code="STORAGE_BUSY", message="db busy")

    monkeypatch.setattr(InboundAuditStore, "find_by_message", _boom_find)
    find_err_out = handle_bot_request(
        _private_req(
            "/prompt F08_DB_BUSY",
            "om_f08_busy",
            audit_db=audit_db,
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
        ),
        allowed_senders="feishu:ou_1",
    )
    assert find_err_out["ok"] is False
    assert find_err_out["meta"]["reply_route"] == ANALYSIS_REPLY_ROUTE
    assert find_err_out["meta"]["sensitivity"] == "analysis_prompt"

