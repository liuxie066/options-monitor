from __future__ import annotations

import pytest

from src.application.notification_delivery_adapter import build_notification_transport_key

import hashlib
import json
from pathlib import Path


def _normalize(**overrides):
    """Normalize one Feishu app-send result built from the shared success shape."""
    from src.application.notification_delivery_adapter import normalize_feishu_app_send_output

    send_result = {
        "http_status": 200,
        "request_path": "/open-apis/im/v1/messages?receive_id_type=open_id",
        "response_json": {"code": 0, "msg": "success", "data": {"message_id": "om_123"}},
        "response_tail": '{"code":0}',
    }
    send_result.update(overrides)
    return normalize_feishu_app_send_output(send_result=send_result)


def _bind_feishu_bot(monkeypatch, open_id: str = "ou_1") -> None:
    monkeypatch.setenv("OM_FEISHU_BOT_APP_ID", "cli_1")
    monkeypatch.setenv("OM_FEISHU_BOT_APP_SECRET", "sec_1")
    monkeypatch.setenv("OM_FEISHU_BOT_USER_OPEN_ID", open_id)


def _wechat_state(tmp_path: Path, **binding_overrides) -> Path:
    """Write the wechat state/bindings pair these cases read."""
    state_dir = tmp_path / "wechat"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(
        json.dumps({"bot_token": "bot_1", "base_url": "https://example.invalid"}, ensure_ascii=False),
        encoding="utf-8",
    )
    binding = {"to_user_id": "wx_user_1", "context_token": "ctx_1"}
    binding.update(binding_overrides)
    (state_dir / "bindings.json").write_text(
        json.dumps({"bindings": {"ops": binding}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return state_dir


def _fallback_envelope():
    """The rendered rich card plus the plain-text fallback these cases share."""
    from src.application.channels.feishu_notification_renderer import render_feishu_notification_card

    fallback_text = "# 决策简报\n\n候选｜NVDA"
    return fallback_text, render_feishu_notification_card(
        markdown="# 决策简报\n\n| 标的 | 建议 |\n|---|---|\n| NVDA | CSP |",
        fallback_text=fallback_text,
        fallback_open_id="ou_1",
    )


def _send_card(tmp_path: Path, envelope: dict, fallback_text: str, idempotency_key: str) -> dict:
    """Send one rich card through the app sender and normalize the receipt."""
    from src.application.channels import feishu_notification as service

    return service.normalize_feishu_app_send_output(
        send_result=service.send_feishu_app_message(
            base=tmp_path,
            channel="feishu_app",
            target="",
            message=fallback_text,
            notifications={},
            idempotency_key=idempotency_key,
            transport_envelope=envelope,
        )
    )


def test_normalize_feishu_app_send_output_marks_success_with_message_id() -> None:
    out = _normalize()

    assert out["ok"] is True
    assert out["command_ok"] is True
    assert out["delivery_confirmed"] is True
    assert out["message_id"] == "om_123"
    assert out["returncode"] == 0


def test_normalize_feishu_app_send_output_exposes_idempotency_and_retry_diagnostics() -> None:
    out = _normalize(
        idempotency_key="idem-1",
        http_attempts=[
            {"level": "warn", "category": "transient", "http_status": 500, "feishu_code": 2200, "attempt": 1},
            {"level": "info", "category": "success", "http_status": 200, "feishu_code": 0, "attempt": 2, "message_id": "om_123"},
        ],
    )

    assert out["ok"] is True
    assert out["idempotency_key"] == "idem-1"
    assert out["retry_attempt_count"] == 1
    assert out["ambiguous_send"] is True
    assert out["duplicate_risk"] is False
    assert len(out["http_attempts"]) == 2


def test_normalize_feishu_app_send_output_marks_unconfirmed_when_message_id_missing() -> None:
    out = _normalize(response_json={"code": 0, "msg": "success", "data": {}})

    assert out["ok"] is False
    assert out["command_ok"] is True
    assert out["delivery_confirmed"] is False
    assert out["message_id"] is None
    assert out["returncode"] == 0
    assert "message_id is missing" in str(out["message"])


def test_normalize_feishu_app_send_output_marks_failed_on_non_200() -> None:
    out = _normalize(
        http_status=500,
        response_json={"code": 999, "msg": "oops"},
        response_tail="oops-tail",
    )

    assert out["ok"] is False
    assert out["command_ok"] is False
    assert out["delivery_confirmed"] is False
    assert out["returncode"] == 1
    assert out["http_status"] == 500
    assert out["feishu_code"] == 999
    assert "feishu_msg" not in out
    assert "response_tail" not in out
    assert "oops-tail" not in repr(out)
    assert "request_path=/open-apis/im/v1/messages?receive_id_type=open_id" in str(out["message"])


def test_normalize_feishu_app_send_output_marks_failed_on_feishu_code() -> None:
    out = _normalize(
        response_json={"code": 230001, "msg": "denied", "data": {}},
        response_tail="denied-tail",
    )

    assert out["ok"] is False
    assert out["transport_ok"] is True
    assert out["command_ok"] is False
    assert out["delivery_confirmed"] is False
    assert out["returncode"] == 1
    assert out["feishu_code"] == 230001
    assert out["provider_response_code"] == 230001
    assert out["error_code"] == "FEISHU_PROVIDER_REJECTED"
    assert "feishu_msg" not in out
    assert "response_tail" not in out
    assert "denied-tail" not in repr(out)


@pytest.mark.parametrize(
    ("configured_open_id", "credential_present", "expected"),
    [
        ('  ou_fixture_"\\中  ', False, 'ou_fixture_"\\中'),
        ("ou_fixture_with_credential", True, "ou_fixture_with_credential"),
        (None, False, ""),
    ],
    ids=["recipient-without-credential", "recipient-with-credential", "recipient-unconfigured"],
)
def test_resolve_feishu_bot_send_target_reads_only_recipient_metadata(
    monkeypatch, configured_open_id, credential_present, expected,
) -> None:
    from types import SimpleNamespace

    from src.application.channels import feishu_notification as service
    from src.application import secret_resolver as secrets

    def forbidden_secret_resolution(*args, **kwargs):
        raise AssertionError("target preparation must not resolve sender secret")

    monkeypatch.setattr(secrets, "_secret", forbidden_secret_resolution)
    monkeypatch.setattr(
        secrets, "resolve_secret_status",
        lambda *args, **kwargs: SimpleNamespace(configured=credential_present),
    )
    if configured_open_id is None:
        monkeypatch.delenv("OM_FEISHU_BOT_USER_OPEN_ID", raising=False)
    else:
        monkeypatch.setenv("OM_FEISHU_BOT_USER_OPEN_ID", configured_open_id)

    assert service.resolve_feishu_bot_send_target(
        notifications={"target": "ou_config_must_not_replace_canonical_recipient"},
    ) == expected


def test_send_feishu_app_message_uses_bot_user_open_id_when_target_empty(monkeypatch, tmp_path: Path) -> None:
    from src.application.channels import feishu_notification as service

    _bind_feishu_bot(monkeypatch)
    captured: dict[str, str] = {}

    def _send_post_message(**kwargs):  # type: ignore[no-untyped-def]
        captured.update({key: str(value) for key, value in kwargs.items() if key in {"app_id", "app_secret", "open_id", "markdown", "uuid"}})
        return {"code": 0, "msg": "success", "data": {"message_id": "om_1"}}

    monkeypatch.setattr(service, "send_post_message", _send_post_message)

    out = service.send_feishu_app_message(
        base=tmp_path,
        channel="feishu_app",
        target="",
        message="hello",
        notifications={},
        idempotency_key="idem-1",
    )

    assert out["ok"] is True
    assert captured["app_id"] == "cli_1"
    assert captured["app_secret"] == "sec_1"
    assert captured["open_id"] == "ou_1"
    assert captured["markdown"] == "hello"
    assert captured["uuid"] == "idem-1"


def test_send_feishu_app_message_ignores_config_target_for_bot_channel(monkeypatch, tmp_path: Path) -> None:
    from src.application.channels import feishu_notification as service

    _bind_feishu_bot(monkeypatch, "ou_bot")
    captured: dict[str, str] = {}

    def _send_post_message(**kwargs):  # type: ignore[no-untyped-def]
        captured.update({key: str(value) for key, value in kwargs.items() if key in {"open_id"}})
        return {"code": 0, "msg": "success", "data": {"message_id": "om_1"}}

    monkeypatch.setattr(service, "send_post_message", _send_post_message)

    out = service.send_feishu_app_message(
        base=tmp_path,
        channel="feishu_app",
        target="ou_other",
        message="hello",
        notifications={},
    )

    assert out["ok"] is True
    assert captured["open_id"] == "ou_bot"


def test_select_notification_delivery_adapter_keeps_feishu_app_provider_on_app_sender() -> None:
    from src.application.notification_delivery_adapter import (
        normalize_feishu_app_send_output,
        select_notification_delivery_adapter,
        send_feishu_app_message_process,
    )

    adapter = select_notification_delivery_adapter("feishu_app")

    assert adapter.send_fn is send_feishu_app_message_process
    assert adapter.normalize_fn is normalize_feishu_app_send_output
    assert adapter.failure_stage == "send_feishu_app_message"


def test_notification_channel_registry_exposes_channel_capabilities() -> None:
    from src.application.notification_delivery_adapter import build_notification_channel_registry

    registry = build_notification_channel_registry()
    feishu = registry.require("feishu_app")
    wechat = registry.require("wechat_clawbot")

    assert feishu.capabilities.outbound is True
    assert feishu.capabilities.inbound is True
    assert feishu.capabilities.reply is True
    assert feishu.inbound_fn is not None
    inbound = feishu.inbound_fn({"header": {"event_type": "im.message.message_read_v1"}, "event": {}})
    assert inbound["ok"] is True
    assert inbound["data"]["kind"] == "ignored_event"
    assert wechat.capabilities.outbound is True
    assert wechat.capabilities.bind is True
    assert wechat.capabilities.inbound is True
    assert wechat.capabilities.reply is True
    assert wechat.inbound_fn is not None
    wechat_inbound = wechat.inbound_fn({"message_id": "msg_1"})
    assert wechat_inbound["ok"] is True
    assert wechat_inbound["data"]["kind"] == "ignored_message"


def test_select_notification_delivery_adapter_routes_wechat_clawbot_directly() -> None:
    from src.application.channels.wechat_clawbot.notification import (
        normalize_wechat_clawbot_send_output,
        send_wechat_clawbot_message_process,
    )
    from src.application.notification_delivery_adapter import (
        select_notification_delivery_adapter,
    )

    adapter = select_notification_delivery_adapter("wechat_clawbot")

    assert adapter.send_fn is send_wechat_clawbot_message_process
    assert adapter.normalize_fn is normalize_wechat_clawbot_send_output
    assert adapter.failure_stage == "send_wechat_clawbot_message"


def test_send_wechat_clawbot_message_uses_bound_context(tmp_path: Path) -> None:
    from src.application.channels.wechat_clawbot.notification import send_wechat_clawbot_message

    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            captured["bot_token"] = bot_token
            captured["base_url"] = base_url
            captured["timeout"] = timeout

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return {"ret": 0, "data": {"message_id": "msg_1"}}

    state_dir = _wechat_state(tmp_path, group_id="group_1")

    out = send_wechat_clawbot_message(
        base=tmp_path,
        channel="wechat_clawbot",
        target="ops",
        message="hello",
        notifications={"wechat_clawbot_state_dir": str(state_dir), "send_timeout_sec": 12},
        idempotency_key="om-run-1:ops",
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["message_id"] == "msg_1"
    assert captured["bot_token"] == "bot_1"
    assert captured["base_url"] == "https://example.invalid"
    assert captured["timeout"] == 12
    assert captured["to_user_id"] == "wx_user_1"
    assert captured["context_token"] == "ctx_1"
    assert captured["group_id"] == "group_1"
    assert captured["text"] == "hello"
    assert captured["client_id"] == hashlib.sha256("om-run-1:ops".encode("utf-8")).hexdigest()[:32]
    assert out["idempotency_key"] == "om-run-1:ops"
    assert out["local_receipt_id"] == "om-run-1:ops"


def test_send_wechat_clawbot_message_retries_nested_ret_minus_2_without_context_token(tmp_path: Path) -> None:
    from src.application.channels.wechat_clawbot.notification import (
        normalize_wechat_clawbot_send_output,
        send_wechat_clawbot_message,
    )

    calls: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            del bot_token, base_url, timeout

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(dict(kwargs))
            if len(calls) == 1:
                return {"data": {"ret": -2}}
            return {"ret": 0, "data": {"message_id": "msg_2"}}

    state_dir = _wechat_state(tmp_path)

    send_result = send_wechat_clawbot_message(
        base=tmp_path,
        channel="wechat_clawbot",
        target="ops",
        message="hello",
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        idempotency_key="om-idem-1",
        client_factory=FakeClient,
    )
    normalized = normalize_wechat_clawbot_send_output(send_result=send_result)

    assert [call["context_token"] for call in calls] == ["ctx_1", ""]
    assert calls[0]["client_id"] == calls[1]["client_id"]
    assert send_result["ok"] is True
    assert send_result["message_id"] == "msg_2"
    assert send_result["provider_response_code"] == 0
    assert send_result["context_token_fallback_attempted"] is True
    assert send_result["context_token_fallback_response_code"] == 0
    assert send_result["initial_response_code"] == -2
    assert "initial_response_json" not in send_result
    assert "fallback_response_json" not in send_result
    assert "response_json" not in send_result
    assert "response_tail" not in send_result
    assert normalized["delivery_confirmed"] is True
    assert normalized["context_token_fallback_attempted"] is True
    assert normalized["context_token_fallback_response_code"] == 0


def test_wechat_clawbot_client_wraps_sendmessage_payload_in_msg() -> None:
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotClient

    captured: dict[str, object] = {}

    def fake_http_json(method, url, payload, *, headers, timeout):  # type: ignore[no-untyped-def]
        captured.update({"method": method, "url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return {"ret": 0, "data": {"message_id": "msg_1"}}

    client = WechatClawbotClient(
        bot_token="bot_1",
        base_url="https://example.invalid",
        timeout=12,
        http_json_fn=fake_http_json,
    )

    out = client.send_text_message(
        to_user_id="wx_user_1",
        context_token="ctx_1",
        text="hello",
        group_id="group_1",
    )

    assert out == {"ret": 0, "data": {"message_id": "msg_1"}}
    assert captured["method"] == "POST"
    assert captured["url"] == "https://example.invalid/ilink/bot/sendmessage"
    assert captured["timeout"] == 12
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["base_info"] == {"channel_version": "1.0.0"}
    assert isinstance(payload["msg"]["client_id"], str)
    assert payload["msg"]["client_id"]
    assert payload["msg"] == {
        "message_type": 2,
        "message_state": 2,
        "context_token": "ctx_1",
        "from_user_id": "",
        "to_user_id": "wx_user_1",
        "client_id": payload["msg"]["client_id"],
        "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
        "group_id": "group_1",
    }
    assert captured["headers"]["Authorization"] == "Bearer bot_1"  # type: ignore[index]


def test_wechat_clawbot_client_sends_typing_payloads() -> None:
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotClient

    calls: list[dict[str, object]] = []

    def fake_http_json(method, url, payload, *, headers, timeout):  # type: ignore[no-untyped-def]
        calls.append({"method": method, "url": url, "payload": payload, "headers": headers, "timeout": timeout})
        if str(url).endswith("/getconfig"):
            return {"ret": 0, "typing_ticket": "ticket_1"}
        return {"ret": 0}

    client = WechatClawbotClient(
        bot_token="bot_1",
        base_url="https://example.invalid",
        timeout=12,
        http_json_fn=fake_http_json,
    )

    assert client.get_config(ilink_user_id="user_1", context_token="ctx_1") == {"ret": 0, "typing_ticket": "ticket_1"}
    assert client.send_typing(ilink_user_id="user_1", typing_ticket="ticket_1", status=1) == {"ret": 0}
    assert calls[0]["url"] == "https://example.invalid/ilink/bot/getconfig"
    assert calls[0]["payload"] == {
        "ilink_user_id": "user_1",
        "context_token": "ctx_1",
        "base_info": {"channel_version": "1.0.0"},
    }
    assert calls[1]["url"] == "https://example.invalid/ilink/bot/sendtyping"
    assert calls[1]["payload"] == {
        "ilink_user_id": "user_1",
        "typing_ticket": "ticket_1",
        "status": 1,
        "base_info": {"channel_version": "1.0.0"},
    }
    assert calls[1]["headers"]["Authorization"] == "Bearer bot_1"  # type: ignore[index]


def test_wechat_clawbot_success_without_upstream_message_id_uses_local_receipt() -> None:
    from src.application.channels.wechat_clawbot.notification import normalize_wechat_clawbot_send_output

    out = normalize_wechat_clawbot_send_output(
        send_result={
            "ok": True,
            "http_status": 200,
            "response_json": {"ret": 0},
            "response_tail": '{"ret":0}',
            "local_receipt_id": "om-local-1",
            "message_id": None,
        }
    )

    assert out["command_ok"] is True
    assert out["delivery_confirmed"] is True
    assert out["ok"] is True
    assert out["message_id"] == "om-local-1"
    assert out["upstream_message_id"] is None
    assert out["local_receipt_id"] == "om-local-1"
    assert out["provider_response_code"] == 0
    assert out["message"] == "message_id=om-local-1"


def test_wechat_clawbot_nested_provider_failure_reaches_normalized_receipt() -> None:
    from src.application.channels.wechat_clawbot.notification import normalize_wechat_clawbot_send_output

    out = normalize_wechat_clawbot_send_output(
        send_result={
            "ok": False,
            "http_status": 200,
            "response_json": {"result": {"code": -2}},
            "response_tail": '{"ret": -2}',
            "local_receipt_id": "om-local-1",
            "message_id": None,
        }
    )

    assert out["command_ok"] is True
    assert out["delivery_confirmed"] is False
    assert out["ok"] is False
    assert out["message_id"] == "om-local-1"
    assert out["upstream_message_id"] is None
    assert out["local_receipt_id"] == "om-local-1"
    assert out["provider_response_code"] == -2
    assert "provider_response_code=-2" in out["message"]
    assert "response_json" not in out
    assert "response_tail" not in out


def test_notification_normalizers_do_not_expose_raw_provider_payloads() -> None:
    from src.application.channels.wechat_clawbot.notification import normalize_wechat_clawbot_send_output
    from src.application.notification_delivery_adapter import normalize_feishu_app_send_output

    provider_secret = "provider-secret-must-not-survive"
    feishu = normalize_feishu_app_send_output(
        send_result={
            "http_status": 500,
            "response_json": {"code": 999, "msg": provider_secret, "private": provider_secret},
            "response_tail": provider_secret,
        }
    )
    wechat = normalize_wechat_clawbot_send_output(
        send_result={
            "ok": False,
            "http_status": 200,
            "response_json": {"ret": -2, "token": provider_secret},
            "response_tail": provider_secret,
        }
    )

    assert provider_secret not in repr(feishu)
    assert provider_secret not in repr(wechat)


def test_send_wechat_clawbot_message_does_not_synthesize_message_id(tmp_path: Path) -> None:
    from src.application.channels.wechat_clawbot.notification import send_wechat_clawbot_message

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            pass

        def send_text_message(self, **_kwargs):  # type: ignore[no-untyped-def]
            return {"ret": 0}

    state_dir = _wechat_state(tmp_path)

    out = send_wechat_clawbot_message(
        base=tmp_path,
        channel="wechat_clawbot",
        target="ops",
        message="hello",
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        idempotency_key="om-idem-1",
        client_factory=FakeClient,
    )

    assert out["ok"] is True
    assert out["message_id"] is None
    assert out["local_receipt_id"] == "om-idem-1"


def test_send_wechat_clawbot_message_accepts_empty_success_response(tmp_path: Path) -> None:
    from src.application.channels.wechat_clawbot.notification import (
        normalize_wechat_clawbot_send_output,
        send_wechat_clawbot_message,
    )

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            del bot_token, base_url, timeout

        def send_text_message(self, **_kwargs):  # type: ignore[no-untyped-def]
            return {}

    state_dir = _wechat_state(tmp_path)

    send_result = send_wechat_clawbot_message(
        base=tmp_path,
        channel="wechat_clawbot",
        target="ops",
        message="hello",
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        idempotency_key="om-idem-1",
        client_factory=FakeClient,
    )
    normalized = normalize_wechat_clawbot_send_output(send_result=send_result)

    assert send_result["ok"] is True
    assert send_result["message_id"] is None
    assert normalized["command_ok"] is True
    assert normalized["delivery_confirmed"] is True
    assert normalized["ok"] is True
    assert normalized["message_id"] == "om-idem-1"
    assert normalized["upstream_message_id"] is None
    assert normalized["message"] == "message_id=om-idem-1"


def test_select_notification_delivery_adapter_rejects_openclaw_provider() -> None:
    from src.application.notification_delivery_adapter import select_notification_delivery_adapter

    with pytest.raises(ValueError) as _caught:
        select_notification_delivery_adapter("openclaw")
    exc = _caught.value
    assert "unsupported notification provider" in str(exc)
    assert "wechat_clawbot" in str(exc)


def test_select_notification_delivery_adapter_rejects_unknown_provider() -> None:
    from src.application.notification_delivery_adapter import select_notification_delivery_adapter

    with pytest.raises(ValueError) as _caught:
        select_notification_delivery_adapter("sms")
    exc = _caught.value
    assert "unsupported notification provider" in str(exc)



def test_feishu_size_preflight_error_preserves_local_diagnostics(monkeypatch, tmp_path: Path) -> None:
    from src.application.channels import feishu_notification as service
    from src.infrastructure.feishu_bitable import FeishuPermanentError

    _bind_feishu_bot(monkeypatch)
    diagnostics = {
        "local_error_code": "FEISHU_POST_TOO_LARGE",
        "http_status": None,
        "feishu_code": None,
        "http_attempts": [],
        "request_body_bytes": 28673,
        "request_body_budget_bytes": 28672,
        "normalized_markdown_chars": 12000,
        "normalized_markdown_sha256": "a" * 64,
    }

    def _send_post_message(**kwargs):  # type: ignore[no-untyped-def]
        raise FeishuPermanentError("feishu post request exceeds local byte budget", response=diagnostics)

    monkeypatch.setattr(service, "send_post_message", _send_post_message)

    send_result = service.send_feishu_app_message(
        base=tmp_path,
        channel="feishu_app",
        target="",
        message="# 简报",
        notifications={},
        idempotency_key="idem-1",
    )
    normalized = service.normalize_feishu_app_send_output(send_result=send_result)

    assert send_result["http_attempts"] == []
    assert normalized["command_ok"] is False
    assert normalized["delivery_confirmed"] is False
    assert normalized["local_error_code"] == "FEISHU_POST_TOO_LARGE"
    assert normalized["error_code"] == "FEISHU_POST_TOO_LARGE"
    assert normalized["http_status"] is None
    assert normalized["feishu_code"] is None
    assert normalized["http_attempts"] == []
    assert normalized["ambiguous_send"] is False
    assert normalized["duplicate_risk"] is False
    for key in (
        "request_body_bytes",
        "request_body_budget_bytes",
        "normalized_markdown_chars",
        "normalized_markdown_sha256",
    ):
        assert normalized[key] == diagnostics[key]
    assert "# 简报" not in repr(send_result)
    assert "# 简报" not in repr(normalized)


def test_send_feishu_card_uses_interactive_transport_and_preserves_logical_key(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.channels import feishu_notification as service

    _bind_feishu_bot(monkeypatch)
    fallback_text, envelope = _fallback_envelope()
    captured: dict[str, object] = {}

    def _send_message(**kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return {"code": 0, "msg": "success", "data": {"message_id": "om_card_1"}}

    monkeypatch.setattr(service, "send_message", _send_message)
    monkeypatch.setattr(
        service,
        "send_post_message",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not use fallback")),
    )

    send_result = service.send_feishu_app_message(
        base=tmp_path,
        channel="feishu_app",
        target="",
        message=fallback_text,
        notifications={},
        idempotency_key="idem-card-1",
        transport_envelope=envelope,
    )
    normalized = service.normalize_feishu_app_send_output(send_result=send_result)

    assert captured["msg_type"] == "interactive"
    assert captured["content"] == envelope["transport"]["content"]
    assert captured["uuid"] == "idem-card-1"
    assert normalized["delivery_confirmed"] is True
    assert normalized["message_id"] == "om_card_1"
    assert normalized["render_mode"] == "card_markdown_v2"
    assert normalized["fallback_used"] is False
    assert normalized["idempotency_key"] == "idem-card-1"
    assert normalized["effective_idempotency_key"] == "idem-card-1"


def test_send_feishu_card_falls_back_once_on_safe_permanent_rejection(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.channels import feishu_notification as service
    from src.infrastructure.feishu_bitable import FeishuPermanentError

    _bind_feishu_bot(monkeypatch)
    fallback_text, envelope = _fallback_envelope()
    fallback_calls: list[dict[str, object]] = []

    def _reject_card(**_kwargs):  # type: ignore[no-untyped-def]
        raise FeishuPermanentError(
            "card rejected",
            code=230001,
            response={"http_status": 400, "feishu_code": 230001},
        )

    def _send_post_message(**kwargs):  # type: ignore[no-untyped-def]
        fallback_calls.append(dict(kwargs))
        return {"code": 0, "msg": "success", "data": {"message_id": "om_post_1"}}

    monkeypatch.setattr(service, "send_message", _reject_card)
    monkeypatch.setattr(service, "send_post_message", _send_post_message)

    normalized = _send_card(tmp_path, envelope, fallback_text, "idem-card-2")

    assert len(fallback_calls) == 1
    assert fallback_calls[0]["markdown"] == fallback_text
    assert fallback_calls[0]["uuid"] == "idem-card-2:fallback"
    assert normalized["delivery_confirmed"] is True
    assert normalized["render_mode"] == "card_markdown_v2"
    assert normalized["fallback_used"] is True
    assert normalized["idempotency_key"] == "idem-card-2"
    assert normalized["effective_idempotency_key"] == "idem-card-2:fallback"


def test_send_feishu_card_does_not_fallback_after_ambiguous_failure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.channels import feishu_notification as service
    from src.infrastructure.feishu_bitable import FeishuPermanentError

    _bind_feishu_bot(monkeypatch)
    fallback_text, envelope = _fallback_envelope()

    def _ambiguous_card_failure(**_kwargs):  # type: ignore[no-untyped-def]
        raise FeishuPermanentError(
            "response could not be classified",
            response={
                "http_status": 200,
                "http_attempts": [
                    {"category": "transient", "attempt": 1, "http_status": 500},
                    {"category": "invalid_response", "attempt": 2, "http_status": 200},
                ],
            },
        )

    monkeypatch.setattr(service, "send_message", _ambiguous_card_failure)
    monkeypatch.setattr(
        service,
        "send_post_message",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("ambiguous send must not fallback")),
    )

    normalized = _send_card(tmp_path, envelope, fallback_text, "idem-card-3")

    assert normalized["delivery_confirmed"] is False
    assert normalized["transport_ok"] is True
    assert normalized["command_ok"] is False
    assert normalized["ambiguous_send"] is True
    assert normalized["fallback_used"] is False
    assert normalized["effective_idempotency_key"] == "idem-card-3"


def test_send_feishu_card_does_not_change_uuid_after_transient_then_rejection(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.channels import feishu_notification as service
    from src.infrastructure.feishu_bitable import FeishuPermanentError

    _bind_feishu_bot(monkeypatch)
    fallback_text, envelope = _fallback_envelope()

    def _transient_then_reject(**kwargs):  # type: ignore[no-untyped-def]
        kwargs["log_fn"](
            {
                "category": "transient",
                "attempt": 1,
                "http_status": 500,
            }
        )
        raise FeishuPermanentError(
            "card rejected after retry",
            code=230001,
            response={"http_status": 400, "feishu_code": 230001},
        )

    monkeypatch.setattr(service, "send_message", _transient_then_reject)
    monkeypatch.setattr(
        service,
        "send_post_message",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("ambiguous history must not use fallback UUID")
        ),
    )

    normalized = _send_card(tmp_path, envelope, fallback_text, "idem-card-transient")

    assert normalized["delivery_confirmed"] is False
    assert normalized["ambiguous_send"] is True
    assert normalized["fallback_used"] is False
    assert normalized["effective_idempotency_key"] == (
        "idem-card-transient"
    )


def test_feishu_and_wechat_receive_identical_canonical_markdown(monkeypatch, tmp_path: Path) -> None:
    from src.application.channels import feishu_notification as service
    from src.application.channels.wechat_clawbot.notification import send_wechat_clawbot_message

    canonical_markdown = '# 决策简报\n\n> 中文 "quote" 🙂\n\n- **NVDA**\n  - 合约: 1'
    captured: dict[str, str] = {}

    _bind_feishu_bot(monkeypatch)

    def _send_post_message(**kwargs):  # type: ignore[no-untyped-def]
        captured["feishu"] = kwargs["markdown"]
        return {"code": 0, "msg": "success", "data": {"message_id": "om_1"}}

    monkeypatch.setattr(service, "send_post_message", _send_post_message)
    service.send_feishu_app_message(
        base=tmp_path,
        channel="feishu_app",
        target="",
        message=canonical_markdown,
        notifications={},
        idempotency_key="idem-1",
    )

    class FakeClient:
        def __init__(self, *, bot_token: str, base_url: str, timeout: int) -> None:
            del bot_token, base_url, timeout

        def send_text_message(self, **kwargs):  # type: ignore[no-untyped-def]
            captured["wechat"] = kwargs["text"]
            return {"ret": 0, "data": {"message_id": "wx_1"}}

    state_dir = tmp_path / "wechat-identity"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(
        json.dumps({"bot_token": "bot_1", "base_url": "https://example.invalid"}),
        encoding="utf-8",
    )
    (state_dir / "bindings.json").write_text(
        json.dumps({"bindings": {"ops": {"to_user_id": "wx_user_1", "context_token": "ctx_1"}}}),
        encoding="utf-8",
    )
    send_wechat_clawbot_message(
        base=tmp_path,
        channel="wechat_clawbot",
        target="ops",
        message=canonical_markdown,
        notifications={"wechat_clawbot_state_dir": str(state_dir)},
        idempotency_key="idem-1",
        client_factory=FakeClient,
    )

    assert captured == {"feishu": canonical_markdown, "wechat": canonical_markdown}


@pytest.mark.parametrize('ambiguous', [False, True])
def test_large_frozen_fallback_is_sendable_only_after_definite_card_rejection(monkeypatch, tmp_path: Path, ambiguous: bool) -> None:
    from copy import deepcopy
    from src.application.channels import feishu_notification as service
    from src.application.channels import feishu_transport
    from src.application.channels.feishu_notification_renderer import render_feishu_notification_card
    from src.infrastructure import feishu_bot
    from src.infrastructure.feishu_bitable import FeishuPermanentError

    _bind_feishu_bot(monkeypatch)
    text = '\n\n'.join('中文🙂"\\' * 12 for _ in range(700))
    envelope = render_feishu_notification_card(markdown='card', fallback_text=text, fallback_open_id='ou_1')
    original = deepcopy(envelope)
    requests = []

    def reject_card(**kwargs):
        if ambiguous:
            kwargs['log_fn']({'category': 'transient', 'attempt': 1, 'http_status': 500})
        raise FeishuPermanentError('explicit card rejection', code=230001, response={'http_status': 400})

    def http(method, url, payload, **kwargs):
        requests.append(payload)
        assert len(json.dumps(payload, ensure_ascii=False).encode()) <= feishu_bot.FEISHU_POST_REQUEST_BUDGET_BYTES
        return {'code': 0, 'data': {'message_id': 'fixture-post'}}

    monkeypatch.setattr(service, 'send_message', reject_card)
    monkeypatch.setattr(feishu_transport, 'with_tenant_token_retry', lambda _app, _secret, send: send('fixture-token'))
    monkeypatch.setattr(service, 'send_post_message', lambda **kwargs: feishu_transport.send_post_message(**kwargs, http_json_fn=http))
    key = build_notification_transport_key('fixture-logical-key')
    result = _send_card(tmp_path, envelope, text, key)
    assert envelope == original
    assert result['fallback_used'] is (not ambiguous)
    assert result['delivery_confirmed'] is (not ambiguous)
    assert len(requests) == (0 if ambiguous else 1)
    if not ambiguous:
        assert requests[0]['uuid'] == key + ':fallback'
        assert requests[0] == feishu_bot.build_post_message_payload(
            open_id='ou_1', markdown=envelope['fallback']['markdown'], uuid=key + ':fallback',
        )
    else:
        assert result['ambiguous_send'] is True
