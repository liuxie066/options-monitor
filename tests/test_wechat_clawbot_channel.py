from __future__ import annotations

import json
import multiprocessing
import pytest
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import src.application.channels.wechat_clawbot.inbound as inbound
import src.interfaces.cli.main as cli
import time
from src.application.agent_tool_contracts import build_response
from src.application.bot.control.audit import InboundAuditStore
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.host_store import BotHostStore
from src.application.channels.status import build_channel_status
from src.application.channels.wechat_clawbot.binding import (
    bind_wechat_clawbot_target,
    check_wechat_clawbot_qrcode,
    connect_wechat_clawbot_target,
    refresh_wechat_clawbot_binding_from_inbound_message,
    refresh_wechat_clawbot_binding_from_reply,
    refresh_wechat_clawbot_bindings_from_message,
    start_wechat_clawbot_qrcode,
)
from src.application.channels.wechat_clawbot.inbound import (
    _outbox_client_id,
    _prepare_reply_outbox,
    _retry_pending_wechat_reply,
    build_wechat_clawbot_serve_settings,
    check_wechat_clawbot_serve_settings,
    poll_wechat_clawbot_once,
    serve_wechat_clawbot,
    wechat_clawbot_message_to_bot_request,
)
from src.application.channels.wechat_clawbot.message import (
    extract_first_string,
    extract_messages,
    message_chat_key,
    message_context_token,
    message_group_id,
    message_id,
    response_code,
    response_message_id,
    response_success,
)
from src.application.channels.wechat_clawbot.reply import reply_wechat_clawbot_text
from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore
from src.application.secret_store import SecretStatus, use_secret_provider
from src.interfaces.cli.channel_ops import handle_channel_command


@pytest.fixture(autouse=True)
def isolated_default_audit_path(tmp_path, monkeypatch):
    monkeypatch.setattr("src.application.bot.control.audit.default_audit_db_path", lambda: tmp_path / "default-audit.sqlite3")


def test_wechat_clawbot_response_parsers_preserve_precedence_and_traversal() -> None:
    assert response_success({}) is True
    assert response_success({"ok": True, "ret": -2}) is True
    assert response_success({"ret": 0}) is True
    assert response_success({"ret": 2}) is False
    assert response_success({"ret": " -0 "}) is True
    assert response_success({"ret": " -2 "}) is False
    assert response_code({"ret": -2, "errcode": 0}) == -2
    assert response_code({"ret": "invalid", "errcode": " -2 ", "code": 0}) == -2
    assert response_code({"data": {"ret": -2}}) is None

    assert response_message_id({"message_id": "first", "messageId": "second"}) == "first"
    assert response_message_id({"message_id": "", "messageId": 17, "id": "later"}) == "17"
    assert response_message_id({"data": {"client_msg_id": 42}}) == "42"
    assert response_message_id({"result": {"message_id": "result-id"}}) == "result-id"
    assert response_message_id({"data": {}, "result": {"message_id": "result-id"}}) is None


@pytest.mark.parametrize("branch", ["quote", "ref_msg", "forward", "history", "item_list"])
@pytest.mark.parametrize("empty_top_level", [False, True], ids=["missing", "empty"])
def test_wechat_clawbot_adapter_does_not_promote_nested_metadata(
    tmp_path: Path, branch: str, empty_top_level: bool,
) -> None:
    historical = {
        "message_id": "historical-message",
        "context_token": "historical-context",
        "group_id": "historical-group",
        "chat_key": "historical-chat",
    }
    message: dict[str, Any] = {
        "from_user_id": "user_1",
        "text_item": {"text": "状态"},
        branch: [historical] if branch in {"history", "item_list"} else historical,
    }
    if empty_top_level:
        message.update({key: "" for key in historical})

    messages = extract_messages({"data": {"message_list": [message]}})
    assert len(messages) == 1
    assert messages[0] is message
    request = wechat_clawbot_message_to_bot_request(
        messages[0], base=tmp_path, state_dir=str(tmp_path / "wechat-state"),
        binding_snapshot=(True, None),
    )

    assert request.text == "状态"
    assert (
        request.message_id,
        request.native_message_id,
        request.reply_context.get("context_token"),
        request.reply_context.get("group_id"),
        request.reply_context.get("chat_key"),
        request.conversation_id,
    ) == (None, None, None, None, "user_1", "wechat:user_1")


def test_wechat_clawbot_adapter_does_not_use_text_item_id_as_message_id(tmp_path: Path) -> None:
    messages = extract_messages({"msgs": [
        {
            "from_user_id": "user_1",
            "context_token": "current-context",
            "item_list": [{"id": "1", "type": 1, "text_item": {"text": text}}],
        }
        for text in ("状态", "帮助")
    ]})
    requests = [
        wechat_clawbot_message_to_bot_request(
            message, base=tmp_path, state_dir=str(tmp_path / "wechat-state"),
            binding_snapshot=(True, None),
        )
        for message in messages
    ]

    assert [request.text for request in requests] == ["状态", "帮助"]
    assert [request.native_message_id for request in requests] == [None, None]
    assert [request.message_id for request in requests] == [None, None]


@pytest.mark.parametrize("empty_top_level", [False, True], ids=["missing", "empty"])
def test_wechat_clawbot_binding_refresh_does_not_use_quoted_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_top_level: bool,
) -> None:
    writes: list[dict[str, Any]] = []

    def record_mutation(self, mutator, *, create_if_missing=True):
        assert self.state_dir == tmp_path / "wechat-state"
        assert create_if_missing is False
        next_payload, result = mutator({"bindings": {"ops": {
            "to_user_id": "user_1",
            "context_token": "bound-context",
            "chat_key": "user_1",
            "group_id": None,
        }}})
        if next_payload is not None:
            writes.append(next_payload)
        return result

    monkeypatch.setattr(WechatClawbotStateStore, "mutate_bindings", record_mutation)
    message = {
        "from_user_id": "user_1",
        "message_id": "current-message",
        "text_item": {"text": "状态"},
        "quote": {"context_token": "historical-context"},
    }
    if empty_top_level:
        message["context_token"] = ""

    result = refresh_wechat_clawbot_bindings_from_message(
        base=tmp_path, label="ops", state_dir=str(tmp_path / "wechat-state"), message=message,
    )

    assert (result, [payload["bindings"]["ops"]["context_token"] for payload in writes]) == (
        {"attempted": False, "updated_count": 0, "reason": "missing_context"}, [],
    )


@pytest.mark.parametrize("extractor,aliases", [
    (message_id, ("message_id", "messageId", "msg_id", "msgId", "id")),
    (message_context_token, ("context_token", "contextToken", "reply_context_token")),
    (message_group_id, ("group_id", "groupId", "room_id", "roomId")),
    (message_chat_key, ("chat_key", "chatKey", "conversation_id", "conversationId")),
], ids=["message-id", "context-token", "group-id", "chat-key"])
def test_wechat_clawbot_metadata_keeps_top_level_scalar_aliases(extractor, aliases) -> None:
    for alias in aliases:
        for value, expected in ((" current ", "current"), (0, "0"), (17, "17")):
            assert extractor({alias: value, "quote": {alias: "historical"}}) == expected


def test_wechat_clawbot_chat_key_falls_back_to_current_group_before_user() -> None:
    assert message_chat_key({
        "from_user_id": "user_1", "group_id": "current-group",
        "quote": {"chat_key": "historical-chat"},
    }) == "current-group"


def test_wechat_clawbot_shared_string_parser_keeps_nested_response_support() -> None:
    assert extract_first_string({"data": {"qrcode": "qr_1"}}, ("qrcode",)) == "qr_1"
    assert extract_first_string({"result": {"bot_token": "bot_1"}}, ("bot_token",)) == "bot_1"


def _write_minimal_bot_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.bot.json"
    config_path.write_text(
        json.dumps({"bot": {'enabled': True, 'default_market_scope': 'us'}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return config_path


def _wechat_state_dir(tmp_path: Path, *, buf: str | None = "buf_1") -> Path:
    """Write the wechat_clawbot state dir the channel tests share."""
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    state = {"bot_token": "bot_1", "base_url": "https://example.invalid"}
    if buf is not None:
        state["get_updates_buf"] = buf
    (state_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False),
        encoding="utf-8",
    )
    return state_dir


def _wechat_config_path(tmp_path: Path) -> Path:
    """Write the channel config that targets ``wechat:ops``."""
    config_path = tmp_path / "config.us.json"
    config_path.write_text(
        json.dumps({"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "wechat:ops"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return config_path


def _write_wechat_bindings(state_dir: Path, bindings: dict) -> None:
    (state_dir / "bindings.json").write_text(
        json.dumps({"bindings": bindings}, ensure_ascii=False),
        encoding="utf-8",
    )


def _wechat_binding(
    state_dir: Path,
    *,
    to_user_id: str,
    context_token: str,
    **extra: object,
) -> None:
    """Write ``bindings.json`` holding a single ``ops`` binding."""
    binding: dict[str, object] = {
        "to_user_id": to_user_id,
        "context_token": context_token,
    }
    binding.update(extra)
    _write_wechat_bindings(state_dir, {"ops": binding})


def _wechat_inbound_message(text: str = "/status") -> dict:
    """``msgs`` entry the poll tests feed through ``get_updates``."""
    return {
        "from_user_id": "user_1",
        "group_id": "group_1",
        "context_token": "ctx_1",
        "message_id": "msg_1",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def _wechat_flat_inbound_message(text: str) -> dict:
    """``msgs`` entry carrying a top-level ``text_item`` and no ``group_id``."""
    return {
        "from_user_id": "user_1",
        "context_token": "ctx_1",
        "message_id": "msg_1",
        "text_item": {"text": text},
    }


def _wechat_bind_updates(*, group_id: str | None = "group_1") -> dict:
    """``get_updates`` payload carrying the ``bind ops`` instruction."""
    message: dict[str, object] = {"from_user_id": "user_1"}
    if group_id is not None:
        message["group_id"] = group_id
    message.update(
        {
            "context_token": "ctx_1",
            "message_id": "msg_1",
            "text_item": {"text": "bind ops"},
        }
    )
    return {"data": {"get_updates_buf": "buf_2", "message_list": [message]}}


def _wechat_execute(tool_name: str, payload: dict) -> dict:
    """Tool executor the poll tests inject; ignores the inbound payload."""
    del payload
    return build_response(tool_name=tool_name, ok=True, data={"status": "ok"})


def _wechat_reply_receipt(tmp_path: Path) -> dict:
    """Read the audited reply receipt the poll tests assert against."""
    audited = InboundAuditStore(str(tmp_path / "audit.sqlite3")).find_by_message(
        channel="wechat",
        message_id="msg_1",
    )
    assert audited is not None
    stored = json.loads(str(audited["response_json"] or "{}"))
    return stored["data"]["reply"]


class _PollClient:
    """Client double for the ``poll_once`` tests.

    Subclasses override only the response hooks that differ; every default
    reproduces the canned payload of the inline fake it replaced.
    """

    def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
        assert bot_token == "bot_1"
        assert base_url == "https://example.invalid"
        del timeout

    def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
        assert get_updates_buf == "buf_1"
        return {"ret": 0, "get_updates_buf": "buf_2", "msgs": []}


class _PollReplyClient(_PollClient):
    """``_PollClient`` that also answers the typing/reply surface."""

    def get_config(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return {"ret": 0, "typing_ticket": "typing_ticket_1"}

    def send_typing(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return {"ret": 0}

    def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return {"ret": 0, "data": {"message_id": "reply_1"}}


def test_wechat_clawbot_qrcode_writes_pending_login(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *, bot_token, base_url: str, timeout: int) -> None:  # type: ignore[no-untyped-def]
            captured["bot_token"] = bot_token
            captured["base_url"] = base_url
            captured["timeout"] = timeout

        def get_bot_qrcode(self, *, bot_type: int):  # type: ignore[no-untyped-def]
            captured["bot_type"] = bot_type
            return {"data": {"qrcode": "qr_1", "qrcode_img_content": "https://example.invalid/qr.png"}}

    out = start_wechat_clawbot_qrcode(
        base=tmp_path,
        label="ops",
        state_dir=str(tmp_path / "wechat-state"),
        base_url="https://example.invalid",
        timeout_sec=7,
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["data"]["qrcode"] == "qr_1"
    assert out["data"]["qrcode_artifact_path"].endswith("login_qrcode.html")
    assert out["data"]["qrcode_artifact_open_command"].endswith("login_qrcode.html'")
    assert (tmp_path / "wechat-state" / "login_qrcode.html").exists()
    assert captured == {"bot_token": None, "base_url": "https://example.invalid", "timeout": 7, "bot_type": 3}
    pending = json.loads((tmp_path / "wechat-state" / "pending_login.json").read_text(encoding="utf-8"))
    assert pending["qrcode"] == "qr_1"
    assert pending["qrcode_artifact_path"].endswith("login_qrcode.html")
    assert pending["qrcode_artifact_open_command"].endswith("login_qrcode.html'")
    assert "response_json" not in pending
    assert stat.S_IMODE((tmp_path / "wechat-state").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "wechat-state" / "pending_login.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "wechat-state" / "login_qrcode.html").stat().st_mode) == 0o600


def test_wechat_clawbot_state_store_lists_safe_bindings(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    store = WechatClawbotStateStore(state_dir)
    store.save_bindings(
        {
            "bindings": {
                "ops": {
                    "to_user_id": "user_1",
                    "context_token": "ctx_1",
                    "group_id": "group_1",
                }
            }
        }
    )

    safe = store.safe_bindings()

    assert safe["ops"]["to_user_id"] == "user_1"
    assert safe["ops"]["group_id"] == "group_1"
    assert "context_token" not in safe["ops"]


def test_wechat_clawbot_qr_status_persists_bot_token(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    (state_dir / "pending_login.json").write_text(
        json.dumps({"qrcode": "qr_1", "base_url": "https://example.invalid"}, ensure_ascii=False),
        encoding="utf-8",
    )

    class FakeClient:
        def __init__(self, *, bot_token, base_url: str, timeout: int) -> None:  # type: ignore[no-untyped-def]
            assert bot_token is None
            assert base_url == "https://example.invalid"

        def get_qrcode_status(self, *, qrcode: str):  # type: ignore[no-untyped-def]
            assert qrcode == "qr_1"
            return {"data": {"status": "confirmed", "bot_token": "bot_1", "get_updates_buf": "buf_1"}}

    out = check_wechat_clawbot_qrcode(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["data"]["bound"] is True
    assert out["meta"] == {"token_present": True}
    assert "bot_1" not in json.dumps(out, ensure_ascii=False)
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["bot_token"] == "bot_1"
    assert state["get_updates_buf"] == "buf_1"
    assert "login_response_json" not in state
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((state_dir / "state.json").stat().st_mode) == 0o600


def test_wechat_clawbot_bind_persists_context_token(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            assert bot_token == "bot_1"
            assert base_url == "https://example.invalid"

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return _wechat_bind_updates()

    out = bind_wechat_clawbot_target(
        base=tmp_path,
        label="ops",
        name="prod",
        match_text="bind ops",
        state_dir=str(state_dir),
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["data"]["target"] == "wechat:ops:prod"
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["prod"]["to_user_id"] == "user_1"
    assert bindings["prod"]["context_token"] == "ctx_1"
    assert bindings["prod"]["group_id"] == "group_1"
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["get_updates_buf"] == "buf_2"


def test_wechat_clawbot_refreshes_matching_binding_from_inbound_message(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    _write_wechat_bindings(state_dir, {
            "ops": {
                "to_user_id": "user_1",
                "context_token": "ctx_old",
                "group_id": None,
                "chat_key": "user_1",
                "last_message_id": "msg_old",
                "last_text": "bind ops",
                "updated_at_utc": "2026-06-10T00:00:00+00:00",
            },
            "other": {
                "to_user_id": "user_2",
                "context_token": "ctx_other",
                "group_id": None,
            },
        })

    out = refresh_wechat_clawbot_bindings_from_message(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        message={
            "from_user_id": "user_1",
            "context_token": "ctx_new",
            "message_id": "msg_new",
            "item_list": [{"type": 1, "text_item": {"text": "状态"}}],
        },
    )

    assert out["reason"] == "refreshed"
    assert out["updated_bindings"] == ["ops"]
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["context_token"] == "ctx_new"
    assert bindings["ops"]["last_message_id"] == "msg_new"
    assert bindings["ops"]["last_text"] == "状态"
    assert bindings["ops"]["refreshed_from_inbound_at_utc"]
    assert bindings["other"]["context_token"] == "ctx_other"


def test_wechat_clawbot_refreshes_notification_binding_from_inbound_message(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    _write_wechat_bindings(state_dir, {
            "ops": {
                "to_user_id": "user_1",
                "context_token": "stale_ctx",
                "group_id": "group_1",
                "chat_key": "group_1",
                "last_message_id": "msg_old",
            },
            "other": {
                "to_user_id": "stale_other",
                "context_token": "other_ctx",
            },
        })

    out = refresh_wechat_clawbot_binding_from_inbound_message(
        base=tmp_path,
        target="wechat:ops",
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        message=_wechat_inbound_message(),
    )

    assert out["reason"] == "refreshed_from_inbound"
    assert out["updated_bindings"] == ["ops"]
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"
    assert bindings["ops"]["context_token"] == "ctx_1"
    assert bindings["ops"]["group_id"] == "group_1"
    assert bindings["ops"]["chat_key"] == "group_1"
    assert bindings["ops"]["last_message_id"] == "msg_1"
    assert bindings["ops"]["last_text"] == "/status"
    assert bindings["ops"]["refreshed_from_inbound_at_utc"]
    assert bindings["ops"]["last_inbound_message_id"] == "msg_1"
    assert bindings["other"]["context_token"] == "other_ctx"


def test_wechat_clawbot_refreshes_notification_binding_from_successful_reply(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    _wechat_binding(
        state_dir,
        to_user_id="user_1",
        context_token="stale_ctx",
        group_id="group_1",
        chat_key="group_1",
        last_message_id="msg_old",
    )

    out = refresh_wechat_clawbot_binding_from_reply(
        base=tmp_path,
        target="wechat:ops",
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        message=_wechat_inbound_message(),
        reply_status={"attempted": True, "ok": True, "outbound_message_id": "reply_1"},
    )

    assert out["reason"] == "refreshed_from_reply"
    assert out["updated_bindings"] == ["ops"]
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"
    assert bindings["ops"]["context_token"] == "ctx_1"
    assert bindings["ops"]["group_id"] == "group_1"
    assert bindings["ops"]["chat_key"] == "group_1"
    assert bindings["ops"]["last_message_id"] == "msg_1"
    assert bindings["ops"]["last_text"] == "/status"
    assert bindings["ops"]["refreshed_from_reply_at_utc"]
    assert bindings["ops"]["last_inbound_message_id"] == "msg_1"
    assert bindings["ops"]["reply_message_id"] == "reply_1"


def test_wechat_clawbot_message_adapter_builds_bot_request(tmp_path: Path) -> None:
    request = wechat_clawbot_message_to_bot_request(
        _wechat_inbound_message("状态"),
        config_key="us",
        received_monotonic=123.25,
        audit_db=str(tmp_path / "audit.sqlite3"),
    )

    assert request == BotInboundRequest(
        text="状态",
        sender_id="user_1",
        channel="wechat",
        message_id="msg_1",
        conversation_id="wechat:group_1",
        config_key="us",
        received_monotonic=123.25,
        audit_db=str(tmp_path / "audit.sqlite3"),
        reply_context={
            "provider": "wechat_clawbot",
            "reply_sender_identity": str((Path.cwd() / "output_shared" / "state" / "channels" / "wechat_clawbot" / "default").resolve()),
            "base": str(Path.cwd()),
            "label": "default",
            "state_dir": str((Path.cwd() / "output_shared" / "state" / "channels" / "wechat_clawbot" / "default").resolve()),
            "to_user_id": "user_1",
            "context_token": "ctx_1",
            "group_id": "group_1",
            "chat_key": "group_1",
        },
        chat_kind="group",
        native_text="状态",
        native_message_id="msg_1",
        origin="direct_text",
    )


def _wechat_receipt_process(state_dir, name, results, first_read=None, release_first=None, progress=None):
    import fcntl

    sends = []
    load_receipts = WechatClawbotStateStore.load_outbound_receipts
    flock = fcntl.flock

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def send_text_message(self, **kwargs):
            sends.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": f"reply_{name}"}}

    def paused_load(store, *args, **kwargs):
        payload = load_receipts(store, *args, **kwargs)
        # Pause only the save-phase read, after the synthetic send succeeded.
        if name == "a" and sends and first_read is not None:
            first_read.set()
            assert release_first.wait(20), "first receipt writer was not released"
        return payload

    def observed_flock(descriptor, operation):
        # Let A finish if B is waiting for a real lock; without locking B saves
        # first, forcing A's already-read snapshot to overwrite B deterministically.
        if name == "b" and progress is not None and operation & fcntl.LOCK_EX:
            progress.put("lock_attempt")
        return flock(descriptor, operation)

    WechatClawbotStateStore.load_outbound_receipts = paused_load
    fcntl.flock = observed_flock
    try:
        receipt = reply_wechat_clawbot_text(
            base=Path(state_dir).parent, state_dir=str(state_dir), to_user_id="user_fixture",
            context_token="context_fixture", text=f"completed {name}",
            idempotency_key=f"in_receipt_{name}:upgrade-final", client_factory=FakeClient,
        )
        results.put((name, receipt, len(sends)))
        if name == "b" and progress is not None:
            progress.put("saved")
    finally:
        WechatClawbotStateStore.load_outbound_receipts = load_receipts
        fcntl.flock = flock


def test_wechat_receipts_keep_concurrent_operation_results_and_replay(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path, buf=None)
    store = WechatClawbotStateStore(state_dir)
    seed = {"ok": True, "message_id": "seed_reply"}
    store.save_outbound_receipts({"receipts": {"seed": seed}})
    context = multiprocessing.get_context("spawn")
    first_read, release_first = context.Event(), context.Event()
    progress, results = context.Queue(), context.Queue()
    workers = [
        context.Process(target=_wechat_receipt_process,
                        args=(state_dir, name, results, first_read, release_first, progress))
        for name in ("a", "b")
    ]
    try:
        workers[0].start()
        assert first_read.wait(20), "first writer did not read the receipt snapshot"
        workers[1].start()
        assert progress.get(timeout=20) in {"saved", "lock_attempt"}
        release_first.set()
        for worker in workers:
            worker.join(20)
            assert worker.exitcode == 0
        outcomes = {name: (receipt, sends) for name, receipt, sends in (
            results.get(timeout=5), results.get(timeout=5),
        )}
    finally:
        release_first.set()
        for worker in workers:
            if worker.pid is not None:
                if worker.is_alive():
                    worker.terminate()
                worker.join(5)
        progress.close()
        results.close()
    assert set(outcomes) == {"a", "b"}
    assert all(receipt["ok"] and sends == 1 for receipt, sends in outcomes.values())
    persisted = store.load_outbound_receipts()["receipts"]
    assert set(persisted) == {"seed", "in_receipt_a:upgrade-final", "in_receipt_b:upgrade-final"}
    assert persisted["seed"] == seed
    attempted_clients = []

    def forbidden_client(**kwargs):
        attempted_clients.append(kwargs)
        raise AssertionError("persisted receipts must replay before client creation")

    for name in ("a", "b"):
        replay = reply_wechat_clawbot_text(
            base=tmp_path, state_dir=str(state_dir), to_user_id="user_fixture",
            context_token="context_fixture", text=f"completed {name}",
            idempotency_key=f"in_receipt_{name}:upgrade-final", client_factory=forbidden_client,
        )
        assert replay["reason"] == "idempotent_replay"
        assert replay["message_id"] == f"reply_{name}"
    assert attempted_clients == []


def test_wechat_receipt_write_failure_releases_other_process(tmp_path: Path, monkeypatch) -> None:
    state_dir = _wechat_state_dir(tmp_path, buf=None)
    sends = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def send_text_message(self, **kwargs):
            sends.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": "reply_failed_save"}}

    def fail_save(*args, **kwargs):
        raise OSError("fixture receipt write failure")

    with monkeypatch.context() as patch:
        patch.setattr(WechatClawbotStateStore, "save_outbound_receipts", fail_save)
        receipt = reply_wechat_clawbot_text(
            base=tmp_path, state_dir=str(state_dir), to_user_id="user_fixture",
            context_token="context_fixture", text="completed before persistence failure",
            idempotency_key="in_failed_save:upgrade-final", client_factory=FakeClient,
        )
    assert receipt["ok"] is True and receipt["receipt_store_warning_code"] == "OSError"
    assert len(sends) == 1
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    worker = context.Process(target=_wechat_receipt_process, args=(state_dir, "b", results))
    try:
        worker.start()
        worker.join(20)
        assert worker.exitcode == 0
        name, saved, send_count = results.get(timeout=5)
        assert (name, saved["ok"], send_count) == ("b", True, 1)
    finally:
        if worker.is_alive():
            worker.terminate()
        worker.join(5)
        results.close()
    persisted = WechatClawbotStateStore(state_dir).load_outbound_receipts()["receipts"]
    assert set(persisted) == {"in_receipt_b:upgrade-final"}
    assert persisted["in_receipt_b:upgrade-final"]["message_id"] == "reply_b"


def test_reply_wechat_clawbot_text_reuses_idempotent_receipt(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path, buf=None)
    sends: list[dict[str, object]] = []
    client_inits: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            client_inits.append({"bot_token": bot_token, "base_url": base_url, "timeout": timeout})

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            sends.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": "reply_1"}}

    first = reply_wechat_clawbot_text(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        to_user_id="user_1",
        context_token="ctx_1",
        group_id="group_1",
        text="升级执行完成。",
        idempotency_key="in_123:upgrade-final",
        client_factory=FakeClient,
    )
    second = reply_wechat_clawbot_text(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        to_user_id="user_1",
        context_token="ctx_1",
        group_id="group_1",
        text="升级执行完成。",
        idempotency_key="in_123:upgrade-final",
        client_factory=FakeClient,
    )

    assert first["ok"] is True
    assert first["reason"] == "sent"
    assert first["client_id"] == sends[0]["client_id"]
    assert second["ok"] is True
    assert second["reason"] == "idempotent_replay"
    assert second["replayed"] is True
    assert second["message_id"] == "reply_1"
    assert len(sends) == 1
    assert len(client_inits) == 1
    receipts = json.loads((state_dir / "outbound_receipts.json").read_text(encoding="utf-8"))
    assert receipts["receipts"]["in_123:upgrade-final"]["message_id"] == "reply_1"


def test_wechat_clawbot_poll_once_routes_inbound_and_replies(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)
    config_path = _wechat_config_path(tmp_path)
    _wechat_binding(
        state_dir,
        to_user_id="user_1",
        context_token="ctx_old",
        group_id="group_1",
        chat_key="group_1",
    )
    calls: list[tuple[str, dict]] = []
    replies: list[dict[str, object]] = []
    typing_calls: list[dict[str, object]] = []
    events: list[str] = []

    class FakeClient(_PollReplyClient):
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            assert bot_token == "bot_1"
            assert base_url == "https://example.invalid"
            assert timeout == 9

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return {
                "ret": 0,
                "get_updates_buf": "buf_2",
                "msgs": [_wechat_inbound_message()],
            }

        def get_config(self, **kwargs):  # type: ignore[no-untyped-def]
            events.append("get_config")
            typing_calls.append({"method": "get_config", **dict(kwargs)})
            return {"ret": 0, "typing_ticket": "typing_ticket_1"}

        def send_typing(self, **kwargs):  # type: ignore[no-untyped-def]
            events.append(f"typing:{kwargs.get('status')}")
            typing_calls.append({"method": "send_typing", **dict(kwargs)})
            return {"ret": 0}

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            events.append("reply")
            replies.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": "reply_1"}}

    def _execute(tool_name: str, payload: dict) -> dict:
        calls.append((tool_name, payload))
        return build_response(tool_name=tool_name, ok=True, data={"status": "ok"})

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_path=str(config_path),
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        timeout_sec=9,
        client_factory=FakeClient,
        execute_tool_fn=_execute,
    )

    assert out["ok"] is True
    assert out["data"]["processed_count"] == 1
    assert out["data"]["reply_count"] == 1
    assert calls == [("runtime_status", {"config_path": str(config_path)})]
    assert replies[0]["to_user_id"] == "user_1"
    assert replies[0]["context_token"] == "ctx_1"
    assert replies[0]["group_id"] == "group_1"
    assert str(replies[0]["text"]).strip()
    assert out["data"]["results"][0]["inbound"]["ok"] is True
    assert typing_calls == [
        {"method": "get_config", "ilink_user_id": "user_1", "context_token": "ctx_1"},
        {"method": "send_typing", "ilink_user_id": "user_1", "typing_ticket": "typing_ticket_1", "status": 1},
        {"method": "send_typing", "ilink_user_id": "user_1", "typing_ticket": "typing_ticket_1", "status": 2},
    ]
    assert events == ["get_config", "typing:1", "reply", "typing:2"]
    assert out["data"]["results"][0]["typing"]["reason"] == "typing_started"
    assert out["data"]["results"][0]["typing"]["stop"]["reason"] == "typing_cancelled"
    assert "typing_ticket" not in out["data"]["results"][0]["typing"]
    assert out["data"]["results"][0]["binding_refresh"]["reason"] == "refreshed_from_reply"
    public_serialized = json.dumps(out, ensure_ascii=False)
    assert "user_1" not in public_serialized
    assert "ctx_1" not in public_serialized
    assert "msg_1" not in public_serialized
    assert "typing_ticket_1" not in public_serialized
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["get_updates_buf"] == "buf_2"
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"
    assert bindings["ops"]["context_token"] == "ctx_1"
    assert bindings["ops"]["last_message_id"] == "msg_1"
    assert bindings["ops"]["refreshed_from_reply_at_utc"]
    assert bindings["ops"]["last_inbound_message_id"] == "msg_1"
    assert bindings["ops"]["reply_message_id"] == "reply_1"
    receipt = _wechat_reply_receipt(tmp_path)
    assert receipt["schema_version"] == "wechat-clawbot-reply-receipt-v1"
    assert receipt["attempted"] is True
    assert receipt["ok"] is True
    assert receipt["reason"] == "sent"
    assert receipt["provider"] == "wechat_clawbot"
    assert receipt["message_id"] == "reply_1"
    assert receipt["outbound_message_id"] == "reply_1"
    assert receipt["delivery_confirmed"] is True
    assert receipt["provider_response_code"] == 0
    assert "sender_id" not in receipt
    assert "inbound_message_id" not in receipt
    assert "api_response" not in receipt


def test_wechat_clawbot_poll_once_persists_failed_reply_receipt(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)
    config_path = _wechat_config_path(tmp_path)
    _wechat_binding(
        state_dir,
        to_user_id="user_1",
        context_token="ctx_old",
        group_id="group_1",
    )

    class FakeClient(_PollReplyClient):
        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return {
                "ret": 0,
                "get_updates_buf": "buf_2",
                "msgs": [_wechat_inbound_message()],
            }

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            del kwargs
            return {"ret": 91, "errmsg": "context expired"}

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_path=str(config_path),
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        client_factory=FakeClient,
        execute_tool_fn=_wechat_execute,
    )

    assert out["ok"] is False
    assert out["data"]["processed_count"] == 1
    assert out["data"]["reply_count"] == 0
    assert out["data"]["results"][0]["reply"]["reason"] == "reply_failed"
    assert out["data"]["results"][0]["binding_refresh"]["reason"] == "refreshed_from_inbound"
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"
    assert bindings["ops"]["context_token"] == "ctx_1"
    assert bindings["ops"]["last_message_id"] == "msg_1"
    assert bindings["ops"]["refreshed_from_inbound_at_utc"]
    assert bindings["ops"]["last_inbound_message_id"] == "msg_1"
    assert "refreshed_from_reply_at_utc" not in bindings["ops"]
    receipt = _wechat_reply_receipt(tmp_path)
    assert receipt["attempted"] is True
    assert receipt["ok"] is False
    assert receipt["reason"] == "reply_failed"
    assert receipt["provider"] == "wechat_clawbot"
    assert "delivery_confirmed" not in receipt
    assert receipt["provider_response_code"] == 91
    assert "inbound_message_id" not in receipt
    assert "api_response" not in receipt


@pytest.mark.parametrize("entry", ["retry", "fresh"])
@pytest.mark.parametrize("settle_order", ["old_first", "new_first"])
@pytest.mark.parametrize(("old_result", "new_result"), [
    ("failure", "success"), ("success", "success"), ("success", "failure"),
    ("failure", "failure"), ("exception", "success"), ("success", "exception"),
])
def test_wechat_poll_reply_settlement_is_owned_by_claim_generation(
    tmp_path, monkeypatch, example_config_path, entry, settle_order, old_result, new_result,
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone
    import socket
    from threading import Event
    import src.application.bot.host_store as host_module
    from src.application.bot.config_scope import resolve_replay_authorization

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    state_dir = _wechat_state_dir(tmp_path)
    bot_config = _write_minimal_bot_config(tmp_path)
    database = tmp_path / "reply-audit.sqlite3"
    store = BotHostStore(database)
    started, release = [Event(), Event()], [Event(), Event()]
    clients, sends, tool_calls, forbidden_calls = [], [], [], []
    origin = datetime.now(timezone.utc)
    clock = [origin]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(host_module, "datetime", Clock)
    monkeypatch.setattr(host_module, "utc_now_iso", lambda: clock[0].isoformat())
    if entry == "retry":
        request = BotInboundRequest(
            text="/status", sender_id="user_1", channel="wechat", conversation_id="wechat:group_1",
            message_id="msg_1", config_key="us", bot_config_path=str(bot_config),
            reply_context={"reply_sender_identity": str(state_dir.resolve())},
        )
        store.enqueue_reply(delivery_key="wechat:cmd_1", channel="wechat",
                            authorization=resolve_replay_authorization(request),
                            payload={"to_user_id": "user_1", "context_token": "ctx_1",
                                     "group_id": "group_1", "text": "synthetic frozen reply"})

    def forbidden(*_args, **_kwargs):
        forbidden_calls.append(True)
        raise AssertionError("unexpected real network or subprocess")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)

    class Client(_PollReplyClient):
        def __init__(self, **kwargs):
            assert kwargs["timeout"] == 600
            super().__init__(**kwargs)
            self.index = len(clients)
            clients.append(self)

        def get_updates(self, *, get_updates_buf):
            return {"ret": 0, "get_updates_buf": get_updates_buf,
                    "msgs": [_wechat_inbound_message()] if entry == "fresh" and self.index == 0 else []}

        def send_text_message(self, **kwargs):
            sends.append((self.index, kwargs))
            started[self.index].set()
            assert release[self.index].wait(10), "test did not release synthetic sender"
            result = old_result if self.index == 0 else new_result
            if result == "exception":
                raise TimeoutError("synthetic client timeout")
            return {"ret": 0 if result == "success" else 91,
                    "data": {"message_id": f"reply_{self.index}"}}

    def execute(tool_name, payload):
        tool_calls.append(tool_name)
        return _wechat_execute(tool_name, payload)

    def poll():
        return poll_wechat_clawbot_once(
            base=tmp_path, state_dir=str(state_dir), config_key="us", bot_config_path=str(bot_config),
            audit_db=str(database), allowed_senders="wechat:user_1", timeout_sec=600,
            client_factory=Client, execute_tool_fn=execute,
        )

    def row(key):
        return next(record for record in store.list_replies() if record["delivery_key"] == key)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(poll)
        try:
            assert started[0].wait(10), first.result() if first.done() else "first sender did not start"
            initial = next(record for record in store.list_replies() if record["status"] == "delivering")
            key = initial["delivery_key"]
            assert initial["attempt_count"] == 1
            clock[0] = origin + timedelta(seconds=299)
            assert store.claim_reply(delivery_key=key) is None
            clock[0] = origin + timedelta(seconds=301)
            second = workers.submit(poll)
            assert started[1].wait(10), second.result() if second.done() else "second sender did not start"
            current = row(key)
            assert current["attempt_count"] == 2 and current["status"] == "delivering"
            unrelated = store.enqueue_reply(delivery_key="wechat:unrelated", channel="wechat",
                                             payload={"text": "unrelated frozen reply"})
            unrelated = row(unrelated["delivery_key"])
            if settle_order == "new_first":
                release[1].set()
                new_poll = second.result(timeout=10)
                current = row(key)
            release[0].set()
            old_poll = first.result(timeout=10)
            after_old = row(key)
        finally:
            release[0].set()
            release[1].set()
        if settle_order == "old_first":
            new_poll = second.result(timeout=10)

    old_status = (old_poll["data"]["results"][0]["reply"] if entry == "fresh"
                  else old_poll["data"]["outbox_retry"])
    new_status = new_poll["data"]["outbox_retry"]
    final = row(key)
    assert len(sends) == 2 and [index for index, _ in sends] == [0, 1]
    assert all(arguments["client_id"] == _outbox_client_id(key) for _, arguments in sends)
    assert sends[0][1] == sends[1][1]
    assert after_old == current  # A stale success or failure cannot mutate B's generation.
    assert old_status["ok"] is False and old_status["reason"] == "claim_superseded"
    assert old_status["send_ok"] is (old_result == "success")
    if entry == "fresh":
        audit = InboundAuditStore(str(database)).find_by_message(channel="wechat", message_id="msg_1")
        receipt = json.loads(audit["response_json"])["data"]["reply"]
        assert receipt["ok"] is False and receipt["send_ok"] is (old_result == "success")
        assert not receipt.get("delivery_confirmed")
    assert new_status["ok"] is (new_result == "success")
    assert new_status["reason"] == ("sent" if new_result == "success" else "reply_failed")
    assert final["attempt_count"] == 2
    assert final["status"] == ("delivered" if new_result == "success" else "retryable_failed")
    assert bool(final["delivered_at"]) is (new_result == "success")
    assert final["payload_json"] == ("{}" if new_result == "success" else initial["payload_json"])
    assert row("wechat:unrelated") == unrelated
    assert len(tool_calls) == (1 if entry == "fresh" else 0)
    assert forbidden_calls == []


@pytest.mark.parametrize("explicit_db", [True, False])
def test_wechat_reply_outbox_retries_with_stable_client_id(tmp_path: Path, explicit_db: bool, monkeypatch, example_config_path) -> None:
    from src.application.bot.config_scope import resolve_replay_authorization
    from src.application.bot.control.policy import check_reply_authorization
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    database = tmp_path / ("audit.sqlite3" if explicit_db else "default-audit.sqlite3")
    audit_argument = str(database) if explicit_db else None
    message = {
        "from_user_id": "user_1",
        "group_id": "group_1",
        "context_token": "ctx_1",
        "message_id": "msg_1",
    }
    request = BotInboundRequest(text="", sender_id="user_1", channel="wechat",
        conversation_id="wechat:group_1", message_id="msg_1", config_key="us")
    InboundAuditStore(audit_argument).record_result({"command_id": "cmd_1", "channel": "wechat", "sender_id": "user_1",
        "conversation_id": request.conversation_id, "message_id": "msg_1", "decision": "fixture",
        "replay_authorization": resolve_replay_authorization(request)})
    def authorize(record, live=False):
        check_reply_authorization(record, channel="wechat", current_allowed_senders=lambda: "wechat:user_1",
            config_key="us", config_path=None, bot_config_path=None)
    store, delivery_key, state, claimed = _prepare_reply_outbox(
        audit_db=audit_argument,
        command_id="cmd_1",
        message=message,
        text="结论：运行正常。", authorization_check=authorize,
    )
    assert store is not None
    assert delivery_key == "wechat:cmd_1"
    assert state is None
    assert store.mark_reply_failed(delivery_key, error="temporary", retryable=True, retry_after_seconds=0)
    with store._connect() as conn:
        conn.execute(
            "UPDATE bot_reply_outbox SET next_attempt_at = '2000-01-01T00:00:00+00:00' WHERE delivery_key = ?",
            (delivery_key,),
        )

    sends: list[dict[str, object]] = []

    class FakeClient:
        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            sends.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": "reply_1"}}

    first_retry = _retry_pending_wechat_reply(audit_db=audit_argument, client=FakeClient(),
        config_key="us", allowed_senders_fn=lambda: "wechat:user_1")
    second_retry = _retry_pending_wechat_reply(audit_db=audit_argument, client=FakeClient(),
        config_key="us", allowed_senders_fn=lambda: "wechat:user_1")

    assert first_retry["ok"] is True
    assert first_retry["delivery_key"] == delivery_key
    assert second_retry == {"attempted": False, "reason": "outbox_empty"}
    assert sends == [
        {
            "to_user_id": "user_1",
            "context_token": "ctx_1",
            "text": "结论：运行正常。",
            "group_id": "group_1",
            "client_id": _outbox_client_id(delivery_key),
        }
    ]
    record = BotHostStore(database).list_replies()[0]
    assert record["status"] == "delivered"
    assert record["attempt_count"] == 2


@pytest.mark.parametrize("explicit_db", [False, True])
@pytest.mark.parametrize("initial_status", ["pending", "retryable_failed"])
def test_wechat_no_reply_preserves_pending_until_reenabled(
    tmp_path, monkeypatch, example_config_path, explicit_db, initial_status,
):
    import argparse
    from src.application.bot.config_scope import resolve_replay_authorization
    from src.interfaces.cli.channel_ops import add_channel_commands

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    state_dir = _wechat_state_dir(tmp_path)
    state_before = (state_dir / "state.json").read_bytes()
    audit_argument = str(tmp_path / "audit.sqlite3") if explicit_db else None
    store = BotHostStore(InboundAuditStore(audit_argument).path)
    request = BotInboundRequest(
        text="/status", sender_id="synthetic-sender", channel="wechat",
        message_id="synthetic-message", conversation_id="synthetic-conversation",
        config_path=str(example_config_path), audit_db=audit_argument,
        reply_context={"reply_sender_identity": str(state_dir.resolve())},
    )
    delivery_key = "wechat:synthetic-pending"
    payload = {"to_user_id": "synthetic-sender", "context_token": "synthetic-context",
               "group_id": None, "text": "合成待发回复"}
    store.enqueue_reply(delivery_key=delivery_key, channel="wechat", payload=payload,
                        authorization=resolve_replay_authorization(request))
    if initial_status == "retryable_failed":
        assert store.claim_reply(delivery_key=delivery_key)
        assert store.mark_reply_failed(delivery_key, error="synthetic failure", retryable=True)
    with store._connect() as conn:
        conn.execute("UPDATE bot_reply_outbox SET next_attempt_at=? WHERE delivery_key=?",
                     ("2000-01-01T00:00:00+00:00", delivery_key))
    before = store.list_replies()[0]
    assert before["status"] == initial_status
    sends = []
    flags = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def get_updates(self, **kwargs):
            return {"ret": 0, "msgs": []}

        def send_text_message(self, **kwargs):
            sends.append(kwargs)
            return {"ret": 0, "data": {"message_id": "synthetic-receipt"}}

    def actual_poll(**kwargs):
        flags.append(kwargs["reply_enabled"])
        return poll_wechat_clawbot_once(**kwargs, client_factory=FakeClient)

    parser = argparse.ArgumentParser()
    add_channel_commands(parser.add_subparsers(dest="command", required=True))
    argv = ["channel", "wechat-clawbot", "poll-once", "--state-dir", str(state_dir),
            "--config-path", str(example_config_path), "--allowed-senders", "wechat:synthetic-sender"]
    if explicit_db:
        argv.extend(["--audit-db", audit_argument])

    def poll(*extra):
        return handle_channel_command(parser.parse_args([*argv, *extra]),
                                      repo_base_fn=lambda: tmp_path, poll_once_fn=actual_poll)

    disabled = poll("--no-reply")
    assert disabled["ok"] is True
    assert disabled["data"]["outbox_retry"] == {"attempted": False, "ok": True, "reason": "reply_disabled"}
    assert flags == [False] and sends == []
    assert store.list_replies()[0] == before
    assert (state_dir / "state.json").read_bytes() == state_before

    enabled = poll()
    assert enabled["data"]["outbox_retry"]["reason"] == "sent"
    assert sends == [{**payload, "client_id": _outbox_client_id(delivery_key)}]
    delivered = store.list_replies()[0]
    assert delivered["delivery_key"] == before["delivery_key"]
    assert delivered["authorization_json"] == before["authorization_json"]
    assert delivered["status"] == "delivered" and delivered["payload_json"] == "{}"
    assert delivered["attempt_count"] == before["attempt_count"] + 1
    assert poll()["data"]["outbox_retry"] == {"attempted": False, "reason": "outbox_empty"}
    assert flags == [False, True, True] and len(sends) == 1
    assert store.list_replies()[0] == delivered


@pytest.mark.parametrize("explicit_db", [False, True])
def test_wechat_disabled_retry_does_not_initialize_or_authorize(tmp_path, monkeypatch, explicit_db):
    database = tmp_path / "missing" / "audit.sqlite3" if explicit_db else tmp_path / "default-audit.sqlite3"

    def forbidden(*args, **kwargs):
        raise AssertionError("disabled retry must not initialize, authorize, claim or send")

    monkeypatch.setattr(inbound, "InboundAuditStore", forbidden)
    monkeypatch.setattr(inbound, "BotHostStore", forbidden)
    monkeypatch.setattr(inbound, "check_reply_authorization", forbidden)
    result = _retry_pending_wechat_reply(
        audit_db=str(database) if explicit_db else None,
        client=SimpleNamespace(send_text_message=forbidden), reply_enabled=False,
        allowed_senders_fn=forbidden,
    )
    assert result == {"attempted": False, "ok": True, "reason": "reply_disabled"}
    assert not database.exists()
    if explicit_db:
        assert not database.parent.exists()


def test_wechat_clawbot_poll_once_accepts_empty_sendmessage_response(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)

    class FakeClient(_PollReplyClient):
        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return {
                "ret": 0,
                "get_updates_buf": "buf_2",
                "msgs": [_wechat_inbound_message()],
            }

        def send_typing(self, **kwargs):  # type: ignore[no-untyped-def]
            del kwargs
            return {}

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            del kwargs
            return {}

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_key="us",
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        client_factory=FakeClient,
        execute_tool_fn=_wechat_execute,
    )

    assert out["ok"] is True
    assert out["data"]["reply_count"] == 1
    assert out["data"]["results"][0]["reply"]["reason"] == "sent"
    receipt = _wechat_reply_receipt(tmp_path)
    assert receipt["attempted"] is True
    assert receipt["ok"] is True
    assert "api_response" not in receipt
    assert "delivery_confirmed" not in receipt


def test_wechat_clawbot_poll_once_keepalives_bound_context_without_messages(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)
    _wechat_binding(state_dir, to_user_id="user_1", context_token="ctx_1")
    get_config_calls: list[dict[str, object]] = []

    class FakeClient(_PollClient):
        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return {"ret": 0, "get_updates_buf": "buf_2", "msgs": [], "private": "provider-secret"}

        def get_config(self, **kwargs):  # type: ignore[no-untyped-def]
            get_config_calls.append(dict(kwargs))
            return {"ret": 0, "typing_ticket": "typing_ticket_1"}

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        keepalive_interval_sec=1,
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["data"]["processed_count"] == 0
    assert out["data"]["keepalive"]["reason"] == "ok"
    assert out["data"]["keepalive"]["binding_count"] == 1
    assert out["meta"] == {"provider_response_code": 0}
    assert "provider-secret" not in json.dumps(out, ensure_ascii=False)
    assert get_config_calls == [{"ilink_user_id": "user_1", "context_token": "ctx_1"}]
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["get_updates_buf"] == "buf_2"
    assert state["keepalive"]["last_ok"] is True
    assert state["keepalive"]["last_success_at_utc"]


def test_wechat_clawbot_poll_once_stays_silent_for_unauthorized_sender(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)
    config_path = _wechat_config_path(tmp_path)
    _wechat_binding(state_dir, to_user_id="stale_user", context_token="ctx_old")
    replies: list[dict[str, object]] = []

    class FakeClient(_PollClient):
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            del bot_token, base_url, timeout

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            del get_updates_buf
            return {
                "ret": 0,
                "get_updates_buf": "buf_2",
                "msgs": [_wechat_flat_inbound_message("状态")],
            }

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            replies.append(dict(kwargs))
            return {"ret": 0}

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        state_dir=str(state_dir),
        config_path=str(config_path),
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        allowed_senders="wechat:user_2",
        client_factory=FakeClient,
    )

    assert out["ok"] is False
    assert out["data"]["processed_count"] == 1
    assert out["data"]["reply_count"] == 0
    assert out["data"]["results"][0]["reply"]["reason"] == "permission_denied"
    assert out["data"]["results"][0]["binding_refresh"]["reason"] == "sender_not_allowed"
    assert replies == []
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "stale_user"
    assert bindings["ops"]["context_token"] == "ctx_old"
    assert "refreshed_from_reply_at_utc" not in bindings["ops"]


def test_wechat_clawbot_poll_once_replies_to_non_silent_permission_denied(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)
    config_path = _wechat_config_path(tmp_path)
    _wechat_binding(state_dir, to_user_id="user_1", context_token="ctx_old")
    replies: list[dict[str, object]] = []

    class FakeClient(_PollReplyClient):
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            del bot_token, base_url, timeout

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            del get_updates_buf
            return {
                "ret": 0,
                "get_updates_buf": "buf_2",
                "msgs": [_wechat_flat_inbound_message("买入 NVDA")],
            }

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            replies.append(dict(kwargs))
            return {"ret": 0, "data": {"message_id": "reply_1"}}

    def handle_inbound(channel, payload, **kwargs):
        from dataclasses import replace
        from src.application.bot.control.runtime import handle_bot_turn
        from src.application.bot.control.settings import BotSettings
        request = wechat_clawbot_message_to_bot_request(payload, base=kwargs["base"], state_dir=kwargs["state_dir"],
            config_path=kwargs["config_path"], audit_db=kwargs["audit_db"], bot_reply_options=kwargs["bot_reply_options"])
        turn = handle_bot_turn(replace(request, text="/status"), allowed_senders=kwargs["allowed_senders"],
            settings=BotSettings(enabled=True), execute_tool_fn=lambda name, args: build_response(tool_name=name,
                ok=False, error={"code": "PERMISSION_DENIED", "message": "写入权限未开启", "hint": "请先确认。"}))
        return build_response(tool_name="inbound.wechat", ok=False, data={"kind": "message",
            "request": request.public_payload(), "response_text": "", "inbound_result": turn.public_payload()})
    channel_service = SimpleNamespace(handle_inbound=handle_inbound)

    out = poll_wechat_clawbot_once(
        base=tmp_path,
        state_dir=str(state_dir),
        config_path=str(config_path),
        allowed_senders="wechat:user_1",
        client_factory=FakeClient,
        channel_service=channel_service,
    )

    assert out["ok"] is False
    assert out["data"]["reply_count"] == 1
    assert out["data"]["results"][0]["reply"]["reason"] == "permission_denied_sent"
    assert out["data"]["results"][0]["binding_refresh"]["reason"] == "refreshed_from_inbound"
    assert replies[0]["text"] == "写入权限未开启 请先确认。"
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"
    assert bindings["ops"]["context_token"] == "ctx_1"
    assert bindings["ops"]["last_message_id"] == "msg_1"
    assert bindings["ops"]["refreshed_from_inbound_at_utc"]
    assert bindings["ops"]["last_inbound_message_id"] == "msg_1"
    assert "refreshed_from_reply_at_utc" not in bindings["ops"]


def test_wechat_clawbot_bind_failure_does_not_advance_cursor(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path)

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            assert bot_token == "bot_1"

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert get_updates_buf == "buf_1"
            return _wechat_bind_updates(group_id=None)

    out = bind_wechat_clawbot_target(
        base=tmp_path,
        label="ops",
        name="prod",
        match_text="missing text",
        state_dir=str(state_dir),
        client_factory=FakeClient,
    )

    assert out["ok"] is False
    assert out["error"]["code"] == "BINDING_MESSAGE_NOT_FOUND"
    assert out["data"]["candidate_count"] == 1
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["get_updates_buf"] == "buf_1"
    assert not (state_dir / "bindings.json").exists()


def test_wechat_clawbot_connect_logs_in_and_binds_target(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    progress_events: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, *, bot_token, base_url: str, timeout: int) -> None:  # type: ignore[no-untyped-def]
            self.bot_token = bot_token
            self.base_url = base_url
            self.timeout = timeout

        def get_bot_qrcode(self, *, bot_type: int):  # type: ignore[no-untyped-def]
            assert bot_type == 3
            return {"data": {"qrcode": "qr_1"}}

        def get_qrcode_status(self, *, qrcode: str):  # type: ignore[no-untyped-def]
            assert qrcode == "qr_1"
            return {"data": {"status": "confirmed", "bot_token": "bot_1", "get_updates_buf": "buf_1"}}

        def get_updates(self, *, get_updates_buf: str):  # type: ignore[no-untyped-def]
            assert self.bot_token == "bot_1"
            assert get_updates_buf == "buf_1"
            return _wechat_bind_updates()

    out = connect_wechat_clawbot_target(
        base=tmp_path,
        label="default",
        name="ops",
        state_dir=str(state_dir),
        base_url="https://example.invalid",
        client_factory=FakeClient,
        progress_fn=progress_events.append,
        sleep_fn=lambda _seconds: None,
    )

    assert out["ok"] is True
    assert out["data"]["target"] == "wechat:default:ops"
    assert [event["event"] for event in progress_events] == [
        "qrcode",
        "login_confirmed",
        "bind_instruction",
        "bound",
    ]
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["bot_token"] == "bot_1"
    assert state["get_updates_buf"] == "buf_2"
    bindings = json.loads((state_dir / "bindings.json").read_text(encoding="utf-8"))["bindings"]
    assert bindings["ops"]["to_user_id"] == "user_1"


def test_wechat_clawbot_connect_times_out_when_qr_not_confirmed(tmp_path: Path) -> None:
    class FakeClient:
        def __init__(self, *, bot_token, base_url: str, timeout: int) -> None:  # type: ignore[no-untyped-def]
            del bot_token, base_url, timeout

        def get_bot_qrcode(self, *, bot_type: int):  # type: ignore[no-untyped-def]
            del bot_type
            return {"data": {"qrcode": "qr_1"}}

        def get_qrcode_status(self, *, qrcode: str):  # type: ignore[no-untyped-def]
            del qrcode
            return {"data": {"status": "pending"}}

    out = connect_wechat_clawbot_target(
        base=tmp_path,
        name="ops",
        state_dir=str(tmp_path / "wechat-state"),
        login_timeout_sec=0,
        poll_interval_sec=0,
        client_factory=FakeClient,
        sleep_fn=lambda _seconds: None,
    )

    assert out["ok"] is False
    assert out["error"]["code"] == "QRCODE_LOGIN_TIMEOUT"
    assert not (tmp_path / "wechat-state" / "state.json").exists()
    assert not (tmp_path / "wechat-state" / "bindings.json").exists()


def test_cli_channel_wechat_clawbot_connect_routes_to_connect_handler(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_connect(**kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return {"ok": True, "data": {"target": "wechat:default:ops"}}

    args = SimpleNamespace(
        channel_command="wechat-clawbot",
        wechat_clawbot_command="connect",
        label="default",
        state_dir=str(tmp_path / "wechat-state"),
        name="ops",
        match_text=None,
        from_user_id=None,
        base_url="https://example.invalid",
        timeout_sec=7,
        login_timeout_sec=11,
        bind_timeout_sec=13,
        poll_interval_sec=0.5,
    )

    out = handle_channel_command(
        args,
        repo_base_fn=lambda: tmp_path,
        connect_target_fn=fake_connect,
    )

    assert out["ok"] is True
    assert captured["base"] == tmp_path
    assert captured["name"] == "ops"
    assert captured["state_dir"] == str(tmp_path / "wechat-state")
    assert captured["login_timeout_sec"] == 11
    assert captured["bind_timeout_sec"] == 13


def test_cli_channel_wechat_clawbot_poll_once_routes_to_handler(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_poll_once(**kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return {"ok": True, "data": {"processed_count": 0}}

    args = SimpleNamespace(
        channel_command="wechat-clawbot",
        wechat_clawbot_command="poll-once",
        label="default",
        state_dir=str(tmp_path / "wechat-state"),
        config_key="us",
        config_path=None,
        bot_config=str(tmp_path / "config.bot.json"),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        no_reply=True,
        max_reply_chars=88,
        timeout_sec=7,
    )

    out = handle_channel_command(
        args,
        repo_base_fn=lambda: tmp_path,
        poll_once_fn=fake_poll_once,
    )

    assert out["ok"] is True
    assert captured["base"] == tmp_path
    assert captured["state_dir"] == str(tmp_path / "wechat-state")
    assert captured["config_key"] == "us"
    assert captured["bot_config_path"] == str(tmp_path / "config.bot.json")
    assert captured["audit_db"] == str(tmp_path / "audit.sqlite3")
    assert captured["allowed_senders"] == "wechat:user_1"
    assert captured["reply_enabled"] is False
    assert captured["max_reply_chars"] == 88
    assert captured["timeout_sec"] == 7


def test_wechat_clawbot_serve_check_reports_redacted_settings(tmp_path: Path) -> None:
    state_dir = _wechat_state_dir(tmp_path, buf=None)

    settings = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_key="us",
        allowed_senders="wechat:user_1",
        poll_interval_sec=0.25,
    )

    out = check_wechat_clawbot_serve_settings(settings)

    assert out["ok"] is True
    assert out["data"]["settings"]["label"] == "ops"
    assert out["data"]["settings"]["allowed_senders_configured"] is True
    assert out["data"]["settings"]["bot_token_configured"] is True
    assert "bot_1" not in json.dumps(out, ensure_ascii=False)


def test_wechat_clawbot_serve_check_requires_allowed_senders(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(json.dumps({"bot_token": "bot_1"}, ensure_ascii=False), encoding="utf-8")

    settings = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        state_dir=str(state_dir),
        config_key="us",
    )

    out = check_wechat_clawbot_serve_settings(settings)

    assert out["ok"] is False
    assert out["error"]["code"] == "CONFIG_ERROR"
    assert "sender allowlist" in out["error"]["message"]


def test_wechat_clawbot_serve_check_suggests_connect_when_bot_token_missing(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()

    settings = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_key="us",
        allowed_senders="wechat:user_1",
    )

    out = check_wechat_clawbot_serve_settings(settings)

    assert out["ok"] is False
    assert out["error"]["code"] == "STATE_ERROR"
    assert "./om channel wechat-clawbot connect --label ops --name ops --state-dir" in out["error"]["hint"]
    assert out["data"]["settings"]["connect_command_template"].startswith("./om channel wechat-clawbot connect")


def test_wechat_clawbot_serve_settings_reads_behavior_from_bot_config(tmp_path: Path) -> None:
    bot_config = tmp_path / "config.bot.json"
    bot_config.write_text(
        json.dumps(
            {
                "bot": {'enabled': False, 'default_market_scope': 'us'},
                "inbound": {
                    "wechat_clawbot": {
                        "label": "ops",
                        "state_dir": str(tmp_path / "wechat-state"),
                        "allowed_senders": "wechat:user_1",
                        "reply_enabled": False,
                        "max_reply_chars": 1200,
                        "poll_interval_sec": 0.75,
                        "keepalive_interval_sec": 60,
                        "timeout_sec": 9,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    settings = build_wechat_clawbot_serve_settings(base=tmp_path, bot_config_path=str(bot_config))

    assert settings.label == "ops"
    assert settings.state_dir == str(tmp_path / "wechat-state")
    assert settings.config_key == "us"
    assert settings.allowed_senders == "wechat:user_1"
    assert settings.reply_enabled is False
    assert settings.max_reply_chars == 1200
    assert settings.poll_interval_sec == 0.75
    assert settings.keepalive_interval_sec == 60
    assert settings.timeout_sec == 9

    path_scoped = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        config_path=str(tmp_path / "config.us.json"),
        bot_config_path=str(bot_config),
    )

    assert path_scoped.config_key is None
    assert path_scoped.config_path == str(tmp_path / "config.us.json")

    overridden = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        label="cli",
        bot_config_path=str(bot_config),
        allowed_senders="wechat:user_2",
        reply_enabled=True,
        max_reply_chars=88,
        poll_interval_sec=0.25,
        keepalive_interval_sec=30,
        timeout_sec=7,
    )

    assert overridden.label == "cli"
    assert overridden.allowed_senders == "wechat:user_2"
    assert overridden.reply_enabled is True
    assert overridden.max_reply_chars == 88
    assert overridden.poll_interval_sec == 0.25
    assert overridden.keepalive_interval_sec == 30
    assert overridden.timeout_sec == 7


def test_wechat_clawbot_serve_polls_until_stop_condition(tmp_path: Path) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(json.dumps({"bot_token": "bot_1"}, ensure_ascii=False), encoding="utf-8")
    calls: list[dict[str, Any]] = []
    sleeps: list[float] = []

    settings = build_wechat_clawbot_serve_settings(
        base=tmp_path,
        label="ops",
        state_dir=str(state_dir),
        config_key="us",
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        reply_enabled=False,
        max_reply_chars=88,
        poll_interval_sec=0.25,
        keepalive_interval_sec=30,
        timeout_sec=7,
    )

    def _poll_once(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {"ok": True, "data": {"processed_count": 0}}

    serve_wechat_clawbot(
        settings,
        poll_once_fn=_poll_once,
        sleep_fn=sleeps.append,
        lock_path=tmp_path / "wechat-clawbot.lock",
        stop_after_batches=2,
    )

    assert len(calls) == 2
    assert sleeps == [0.25]
    assert calls[0]["base"] == tmp_path
    assert calls[0]["label"] == "ops"
    assert calls[0]["state_dir"] == str(state_dir)
    assert calls[0]["config_key"] == "us"
    assert calls[0]["audit_db"] == str(tmp_path / "audit.sqlite3")
    assert calls[0]["allowed_senders"] == "wechat:user_1"
    assert all(call["reply_enabled"] is False for call in calls)
    assert calls[0]["max_reply_chars"] == 88
    assert calls[0]["keepalive_interval_sec"] == 30
    assert calls[0]["timeout_sec"] == 7


def test_cli_channel_wechat_clawbot_serve_routes_to_handler(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_build_settings(**kwargs: Any) -> str:
        captured["build"] = kwargs
        return "settings"

    def fake_serve(settings: Any, *, lock_path: str | None = None) -> dict[str, Any]:
        captured["settings"] = settings
        captured["lock_path"] = lock_path
        return {"ok": True, "data": {"served": True}}

    args = SimpleNamespace(
        channel_command="wechat-clawbot",
        wechat_clawbot_command="serve",
        label="default",
        state_dir=str(tmp_path / "wechat-state"),
        config_key="us",
        config_path=None,
        bot_config=str(tmp_path / "config.bot.json"),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_1",
        no_reply=True,
        max_reply_chars=88,
        timeout_sec=7,
        poll_interval_sec=0.25,
        lock_path=str(tmp_path / "wechat-clawbot.lock"),
        check=False,
    )

    out = handle_channel_command(
        args,
        repo_base_fn=lambda: tmp_path,
        build_serve_settings_fn=fake_build_settings,
        serve_fn=fake_serve,
    )

    build_kwargs = captured["build"]
    assert out["ok"] is True
    assert isinstance(build_kwargs, dict)
    assert build_kwargs["base"] == tmp_path
    assert build_kwargs["state_dir"] == str(tmp_path / "wechat-state")
    assert build_kwargs["config_key"] == "us"
    assert build_kwargs["bot_config_path"] == str(tmp_path / "config.bot.json")
    assert build_kwargs["audit_db"] == str(tmp_path / "audit.sqlite3")
    assert build_kwargs["allowed_senders"] == "wechat:user_1"
    assert build_kwargs["reply_enabled"] is False
    assert build_kwargs["max_reply_chars"] == 88
    assert build_kwargs["poll_interval_sec"] == 0.25
    assert build_kwargs["timeout_sec"] == 7
    assert captured["settings"] == "settings"
    assert captured["lock_path"] == str(tmp_path / "wechat-clawbot.lock")


def test_cli_channel_wechat_clawbot_list_reads_local_state(tmp_path: Path, capsys) -> None:
    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir()
    _wechat_binding(state_dir, to_user_id="user_1", context_token="ctx_1")

    rc = cli.main(["channel", "wechat-clawbot", "list", "--state-dir", str(state_dir)])
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["ok"] is True
    assert payload["data"]["binding_count"] == 1
    assert payload["data"]["allowed_sender_hints"] == ["wechat:user_1"]
    assert payload["data"]["bindings"]["ops"]["inbound_sender_id_hint"] == "wechat:user_1"
    assert "context_token" not in payload["data"]["bindings"]["ops"]


def test_cli_channel_status_reports_feishu_and_wechat_without_secrets(tmp_path: Path, capsys) -> None:
    runtime = tmp_path / "runtime"
    bot_config = runtime / "resolved" / "config.bot.json"
    state_dir = runtime / "output_shared" / "state" / "channels" / "wechat_clawbot" / "ops"
    bot_config.parent.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    bot_config.write_text(
        json.dumps(
            {
                "inbound": {
                    "wechat_clawbot": {
                        "label": "ops",
                        "allowed_senders": "wechat:user_1",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (state_dir / "state.json").write_text(
        json.dumps({"bot_token": "bot_secret_1", "base_url": "https://example.invalid"}, ensure_ascii=False),
        encoding="utf-8",
    )
    _wechat_binding(
        state_dir,
        to_user_id="wx_user_1",
        context_token="ctx_secret_1",
        group_id="group_1",
        chat_key="chat_secret_1",
        last_message_id="msg_1",
        last_text="private bind text",
        updated_at_utc="2026-06-18T01:00:00+00:00",
    )
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "service_provider": "systemd",
                "runtime_root": str(runtime),
                "bot_config_path": str(bot_config),
                "feishu_ws": {
                    "enabled": True,
                    "bot_config_path": str(bot_config),
                },
                "wechat_clawbot": {
                    "enabled": True,
                    "label": "ops",
                    "state_dir": str(state_dir),
                    "bot_config_path": str(bot_config),
                    "allowed_senders_configured": True,
                    "allowed_senders_source": "config_yaml",
                },
                "services": [
                    {"name": "options-monitor-feishu-ws.service"},
                    {"name": "options-monitor-wechat-clawbot.service"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    env_file = runtime / "options-monitor.env"
    env_file.write_text(
        "\n".join(
            [
                "OM_FEISHU_BOT_APP_ID=cli_1",
                "OM_FEISHU_BOT_APP_SECRET=secret_1",
                "OM_FEISHU_BOT_USER_OPEN_ID=ou_1",
                "",
            ]
        ),
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "channel",
            "status",
            "--runtime-root",
            str(runtime),
            "--profile-path",
            str(profile_path),
            "--env-file",
            str(env_file),
        ]
    )
    rendered = capsys.readouterr().out
    payload = json.loads(rendered)

    assert rc == 0
    assert payload["ok"] is True
    assert payload["data"]["channels"]["feishu"]["available"] is True
    assert payload["data"]["channels"]["wechat_clawbot"]["available"] is True
    assert payload["data"]["channels"]["wechat_clawbot"]["allowed_senders_configured"] is True
    assert payload["data"]["channels"]["wechat_clawbot"]["binding_count"] == 1
    assert payload["data"]["channels"]["wechat_clawbot"]["bindings"]["ops"]["has_context_token"] is True
    assert payload["data"]["channels"]["wechat_clawbot"]["bindings"]["ops"]["last_text_present"] is True
    assert payload["data"]["summary"]["available_channels"] == ["feishu", "wechat_clawbot"]
    assert "bot_secret_1" not in rendered
    assert "ctx_secret_1" not in rendered
    assert "private bind text" not in rendered
    assert "chat_secret_1" not in rendered
    assert "wechat:user_1" not in rendered


def test_channel_status_reports_wechat_cursor_and_service_state(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    state_dir = runtime / "output_shared" / "state" / "channels" / "wechat_clawbot" / "ops"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text(
        json.dumps(
            {
                "bot_token": "bot_secret_1",
                "base_url": "https://example.invalid",
                "get_updates_buf": "cursor_1",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _wechat_binding(
        state_dir,
        to_user_id="wx_user_1",
        context_token="ctx_secret_1",
        group_id="group_1",
        last_message_id="msg_1",
        last_text="private bind text",
        updated_at_utc="2026-06-18T01:00:00+00:00",
    )
    calls: list[list[str]] = []

    def _run_cmd(command, **_kwargs):  # type: ignore[no-untyped-def]
        cmd = list(command)
        calls.append(cmd)
        assert cmd == [
            "systemctl",
            "show",
            "--property=Id,ActiveState,UnitFileState,Result,ExecMainStatus",
            "--",
            "options-monitor-wechat-clawbot.service",
        ]
        stdout = (
            "Id=options-monitor-wechat-clawbot.service\n"
            "ActiveState=active\n"
            "UnitFileState=enabled\n"
            "Result=success\n"
            "ExecMainStatus=0\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    out = build_channel_status(
        base=tmp_path,
        runtime_root=runtime,
        payload={
            "service_provider": "systemd",
            "wechat_clawbot": {
                "enabled": True,
                "label": "ops",
                "state_dir": str(state_dir),
                "allowed_senders_configured": True,
                "allowed_senders_source": "config_yaml",
            },
            "services": [{"name": "options-monitor-wechat-clawbot.service"}],
        },
        include_service_status=True,
        run_cmd=_run_cmd,
    )

    health = out["channels"]["wechat_clawbot"]
    assert health["available"] is True
    assert health["cursor_configured"] is True
    assert health["cursor_length"] == len("cursor_1")
    assert health["binding_count"] == 1
    assert health["binding_names"] == ["ops"]
    assert health["bindings"]["ops"]["target"] == "wechat:ops:ops"
    assert health["bindings"]["ops"]["has_to_user_id"] is True
    assert health["bindings"]["ops"]["has_context_token"] is True
    assert health["bindings"]["ops"]["has_group_id"] is True
    assert health["bindings"]["ops"]["last_message_id"] == "msg_1"
    assert health["bindings"]["ops"]["last_text_present"] is True
    assert isinstance(health["bindings"]["ops"]["age_seconds"], int)
    assert "ctx_secret_1" not in json.dumps(health, ensure_ascii=False)
    assert "private bind text" not in json.dumps(health, ensure_ascii=False)
    assert health["service_present"] is True
    assert health["service_status_checked"] is True
    assert health["service_active"] is True
    assert health["service_enabled"] is True
    assert calls == [
        [
            "systemctl",
            "show",
            "--property=Id,ActiveState,UnitFileState,Result,ExecMainStatus",
            "--",
            "options-monitor-wechat-clawbot.service",
        ],
    ]


def test_channel_status_checks_secret_metadata_without_reading_value(tmp_path: Path) -> None:
    class MetadataOnlyProvider:
        backend_name = "test"

        def get(self, logical_name: str, *, legacy_env_name: str | None = None) -> str | None:
            del logical_name, legacy_env_name
            raise AssertionError("diagnostics must not read secret values")

        def status(self, logical_name: str, *, legacy_env_name: str | None = None) -> SecretStatus:
            del legacy_env_name
            return SecretStatus(
                logical_name=logical_name,
                configured=True,
                backend=self.backend_name,
                source="test_metadata",
            )

    with use_secret_provider(MetadataOnlyProvider()):
        out = build_channel_status(
            base=tmp_path,
            runtime_root=tmp_path,
            payload={"feishu_ws": {"enabled": True}},
            environ={
                "OM_FEISHU_BOT_APP_ID": "cli_1",
                "OM_FEISHU_BOT_USER_OPEN_ID": "ou_1",
            },
        )

    health = out["channels"]["feishu"]
    assert health["credentials_configured"] is True
    assert health["allowed_senders_configured"] is True
    assert health["available"] is True


@pytest.mark.parametrize('explicit_db', [False, True])
@pytest.mark.parametrize('access', ['allowed', 'unauthorized', 'disabled'])
@pytest.mark.parametrize('text', ['调查账户问题', '/income sy ytd'])
def test_expired_wechat_batch_terminal_reply_uses_existing_outbox(tmp_path, monkeypatch, explicit_db, access, text, example_config_path):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(example_config_path.parent))
    state_dir = tmp_path / 'wechat-state'
    state_dir.mkdir()
    (state_dir / 'state.json').write_text(json.dumps({'bot_token': 'fixture'}))
    received = time.monotonic() - 181
    # Receipt time precedes processing by one exhausted batch budget.
    clock_values = iter([received, time.monotonic(), time.monotonic()])
    monkeypatch.setattr(inbound, 'time', SimpleNamespace(monotonic=lambda: next(clock_values)))
    def forbidden(*args, **kwargs):
        raise AssertionError('expired message must not parse, prepare, execute or invoke a model')
    monkeypatch.setattr('src.application.bot.control.inbound_service._parse_command', forbidden)
    replies = []
    class Client:
        def __init__(self, **kwargs):
            pass
        def get_updates(self, **kwargs):
            message = {'from_user_id': 'user_1', 'context_token': 'ctx_1', 'message_id': 'expired',
                       'item_list': [{'type': 1, 'text_item': {'text': text}}]}
            return {'ret': 0, 'get_updates_buf': 'after', 'msgs': [message, dict(message)]}
        def get_config(self, **kwargs):
            return forbidden()
        def send_text_message(self, **kwargs):
            replies.append(kwargs)
            return {'ret': 0, 'message_id': 'terminal'}
    audit_db = str(tmp_path / 'explicit.sqlite3') if explicit_db else None
    out = inbound.poll_wechat_clawbot_once(base=tmp_path, state_dir=str(state_dir), audit_db=audit_db,
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        allowed_senders='wechat:user_1' if access != 'unauthorized' else 'wechat:other',
        reply_enabled=access != 'disabled', execute_tool_fn=forbidden, client_factory=Client)
    results = out['data']['results']
    assert out['ok'] is False and out['data']['processed_count'] == 2
    assert all(item['inbound']['error_code'] == ('PERMISSION_DENIED' if access == 'unauthorized' else 'BUDGET_EXHAUSTED') for item in results)
    assert json.loads((state_dir / 'state.json').read_text())['get_updates_buf'] == 'after'
    if access == 'allowed':
        assert len(replies) == 1 and '本次未完成' in replies[0]['text'] and '请重新发起请求' in replies[0]['text']
        assert results[1]['reply']['reason'] == 'idempotent_replay'
        host = BotHostStore(InboundAuditStore(audit_db).path)
        with host._connect() as conn:
            assert conn.execute('SELECT count(*) FROM bot_runs').fetchone()[0] == 0
            assert conn.execute('SELECT status,run_id FROM bot_reply_outbox').fetchone() == ('delivered', None)
    else:
        assert replies == []
        assert results[0]['reply']['reason'] == ('permission_denied' if access == 'unauthorized' else 'reply_disabled')


@pytest.fixture(autouse=True)
def _enabled_bot_fixture(tmp_path, monkeypatch):
    path = tmp_path / "test-bot-default.json"
    path.write_text('{"bot":{"enabled":true}}')
    monkeypatch.setattr("src.application.bot.control.config_loader.default_bot_config_path", lambda **kwargs: path)


@pytest.mark.parametrize("refresh", ["inbound", "reply", "all"])
@pytest.mark.parametrize("incoming", [
    {"from_user_id": "user_b", "group_id": "group_a"},
    {"from_user_id": "user_a", "group_id": "group_b"},
    {"from_user_id": "user_a"},
    {"from_user_id": "user_a", "group_id": "group_a", "chat_key": "different"},
])
def test_context_refresh_preserves_bound_recipient(tmp_path, refresh, incoming):
    state_dir = _wechat_state_dir(tmp_path)
    _wechat_binding(state_dir, to_user_id="user_a", context_token="ctx_a",
                    group_id="group_a", chat_key="group_a")
    before = (state_dir / "bindings.json").read_bytes()
    message = {**incoming, "context_token": "ctx_b", "message_id": "msg_b"}
    notifications = {"wechat_clawbot_state_dir": str(state_dir)}
    if refresh == "all":
        result = refresh_wechat_clawbot_bindings_from_message(
            base=tmp_path, label="ops", state_dir=str(state_dir), message=message)
    else:
        fn = (refresh_wechat_clawbot_binding_from_reply if refresh == "reply"
              else refresh_wechat_clawbot_binding_from_inbound_message)
        extra = {"reply_status": {"attempted": True, "ok": True}} if refresh == "reply" else {}
        result = fn(base=tmp_path, target="wechat:ops", message=message,
                    notifications=notifications, **extra)
    assert result["updated_count"] == 0
    assert (state_dir / "bindings.json").read_bytes() == before
    from src.application.channels.wechat_clawbot.notification import send_wechat_clawbot_message
    calls = []
    class Client:
        def __init__(self, **kwargs): pass
        def send_text_message(self, **kwargs):
            calls.append(kwargs)
            return {"ret": 0, "message_id": "notification_1"}
    sent = send_wechat_clawbot_message(base=tmp_path, channel="wechat_clawbot",
        target="wechat:ops", message="fixture", notifications=notifications, client_factory=Client)
    assert sent["ok"]
    assert calls[0]["to_user_id"] == "user_a"
    assert calls[0]["group_id"] == "group_a"
    assert calls[0]["context_token"] == "ctx_a"


def test_allowed_other_sender_cannot_redirect_scheduled_notifications(tmp_path):
    from src.application.channels.wechat_clawbot.notification import send_wechat_clawbot_message
    state_dir = _wechat_state_dir(tmp_path)
    _wechat_binding(state_dir, to_user_id="user_a", context_token="ctx_a")
    before = (state_dir / "bindings.json").read_bytes()
    sent = []

    class Client(_PollReplyClient):
        def get_updates(self, **kwargs):
            return {"ret": 0, "get_updates_buf": "buf_2",
                    "msgs": [_wechat_flat_inbound_message("/status")]}
        def send_text_message(self, **kwargs):
            sent.append(kwargs)
            return {"ret": 0, "message_id": "sent"}

    out = poll_wechat_clawbot_once(
        base=tmp_path, label="ops", state_dir=str(state_dir),
        config_path=str(_wechat_config_path(tmp_path)),
        bot_config_path=str(_write_minimal_bot_config(tmp_path)),
        audit_db=str(tmp_path / "audit.sqlite3"),
        allowed_senders="wechat:user_a,wechat:user_1", client_factory=Client,
        execute_tool_fn=_wechat_execute)
    assert out["data"]["reply_count"] == 1
    assert sent[0]["to_user_id"] == "user_1"
    assert (state_dir / "bindings.json").read_bytes() == before
    result = send_wechat_clawbot_message(
        base=tmp_path, channel="wechat_clawbot", target="wechat:ops", message="fixture",
        notifications={"wechat_clawbot_state_dir": str(state_dir)}, client_factory=Client)
    assert result["ok"]
    assert sent[-1]["to_user_id"] == "user_a"
    assert sent[-1]["context_token"] == "ctx_a"
