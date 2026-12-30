"""Terminal forms for optional features; all durable writes keep their owners."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_config import repo_base
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control.llm_model_profiles import add_model_profile_to_config, parse_model_profiles, switch_active_model_profile
from src.application.bot.control.config_loader import default_bot_config_path
from src.application.channels.wechat_clawbot.binding import connect_wechat_clawbot_target
from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError
from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore
from src.application.channels.plugins import canonical_channel, channel_activity_enabled
from src.application.config_authoring_transaction import config_source_sha256
from src.application.config_env import env_source_sha256, feature_env_path, write_feature_env
from src.application.config_features import (
    close_advice_market_override_info,
    feature_document,
    inspect_close_advice_market_states,
    legacy_channel_receivers,
    publish_feature_document,
    validate_channel_connection_setup,
)
from src.application.config_primitives import configured_markets, file_sha256
from src.application.config_yaml import load_yaml_config_file, resolve_yaml_config_path
from src.application.config_yaml_holdings import set_yaml_holdings_inclusion
from src.application.llm_provider_registry import provider_catalog_payload
from src.application.notification_delivery_route import notifications_enabled
from src.application.portfolio_management import portfolio_management_enabled
from src.application.settings import build_effective_env
from src.infrastructure.portfolio_management_client import DEFAULT_SERVICE_URL
from src.interfaces.cli.cli_runtime import (
    ensure_write_contract_fields,
    explicit_env_file,
    explicit_runtime_root,
    is_json_mode,
)
from src.interfaces.cli.secret_ops import run_store_command
from src.interfaces.cli.specs.accounts_config import parse_cli_bool as parse_enabled


def add_feature_configure_parser(subparsers: Any, feature: str) -> None:
    from src.interfaces.cli.command_spec import add_action_arguments
    from src.interfaces.cli.specs.accounts_config import get_feature_configure_action

    action = get_feature_configure_action(feature)
    parser = subparsers.add_parser(action.name, help=action.help or action.description)
    add_action_arguments(parser, action)


def add_holdings_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.accounts_config import get_holdings_spec

    build_group_subparser(subparsers, get_holdings_spec())


def run_feature_configure(args: argparse.Namespace, *, repo_base_fn: Callable[[], Path] = repo_base,
                          input_fn: Callable[[str], str] = input, output_fn: Callable[[str], Any] = print,
                          input_is_tty: Callable[[], bool] = lambda: sys.stdin.isatty(),
                          secret_runner: Callable[..., dict] = run_store_command,
                          wechat_connector: Callable[..., dict] = connect_wechat_clawbot_target,
                          holdings_setter: Callable[..., dict] = set_yaml_holdings_inclusion) -> dict[str, Any]:
    """Complete a scoped form, reporting completed steps even after cancellation."""
    feature = args.feature
    source = resolve_yaml_config_path(getattr(args, "config_yaml", None), repo_root=repo_base_fn())
    root_override = getattr(args, "runtime_root", None) or explicit_runtime_root()
    root = Path(root_override).expanduser().resolve() if root_override else source.parent
    revision = config_source_sha256(source)
    doc = load_yaml_config_file(source)
    channel_flags = {key: getattr(args, key) for key in ("receive_enabled", "notify_enabled")
                     if getattr(args, key, None) is not None} if feature == "channel" else {}
    channel_controls = feature == "channel" and ("channels" in doc or bool(channel_flags))
    interactive = bool(getattr(args, "interactive", False) or (
        getattr(args, "enabled", None) is None and not channel_flags))
    if interactive and not input_is_tty():
        raise AgentToolError(code="INPUT_ERROR", message="configure requires a terminal or explicit --enabled and feature flags")
    if getattr(args, "apply", False) and not interactive and (
        not getattr(args, "confirm", False) or not getattr(args, "expected_source_sha256", None)
    ):
        raise AgentToolError(code="CONFIRMATION_REQUIRED", message="apply requires --confirm and --expected-source-sha256 from preview")
    if getattr(args, "expected_source_sha256", None) and args.expected_source_sha256 != revision:
        raise AgentToolError(code="STALE_PREVIEW", message="config.yaml changed after preview")
    completed: list[dict] = []
    explicit_env = getattr(args, "env_file", None) or explicit_env_file()
    inherited_env = str(os.environ.get("OM_ENV_FILE") or "").strip()
    env_path = feature_env_path(root, explicit_env)
    env_revision = env_source_sha256(env_path)
    ordinary = build_effective_env(environ={}, env_file=env_path).values
    legacy_receivers: set[str] = set()
    migration_profile = None
    channel_setup = False

    def ask(prompt: str, default: str = "") -> str:
        value = input_fn(prompt + (f" [{default}]" if default else "") + ": ").strip()
        return value or default

    def yes(prompt: str) -> bool:
        return ask(prompt + " [y/N]").lower() in {"y", "yes"}

    def preview_confirm(preview: dict, question: str) -> bool:
        if not interactive:
            return bool(getattr(args, "apply", False))
        output_fn(json.dumps(preview, ensure_ascii=False, indent=2))
        return yes(question)

    def channel_resume_preview(after: dict) -> dict:
        if feature != "channel":
            return {}
        if migration_profile and (
            not Path(migration_profile["path"]).is_file()
            or file_sha256(Path(migration_profile["path"])) != migration_profile["sha256"]
        ):
            raise AgentToolError(code="STALE_PREVIEW", message="legacy channel service profile changed after preview")
        resuming = notifications_enabled(after) and not notifications_enabled(doc)
        if channel_controls:
            resuming = resuming or (notifications_enabled(after) and any(
                channel_activity_enabled(after, name, "notify") and not channel_activity_enabled(doc, name, "notify")
                for name in ("feishu", "wechat_clawbot")))
        if not resuming and not migration_profile:
            return {}
        effect = {
            "pending_receipts": "resume_on_next_scheduled_run",
            "includes_accumulated_while_disabled": True,
            "confirmed_receipts": "not_replayed",
            "notice": "重新开启后，后续调度会恢复 pending / explicit_failed 待处理回执，包括关闭期间积累的记录；已确认送达的回执不会重复发送。",
        }
        identity = {"config_yaml": str(source), "runtime_root": str(root), "source_sha256": revision,
                    "config_doc": after, "notification_resume": effect if resuming else None,
                    "legacy_service_profile": migration_profile}
        digest = sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        if not interactive and getattr(args, "apply", False):
            expected = getattr(args, "expected_preview_sha256", None)
            if not expected:
                raise AgentToolError(code="CONFIRMATION_REQUIRED", message="channel activation/migration apply requires --expected-preview-sha256 from its preview")
            if expected != digest:
                raise AgentToolError(code="STALE_PREVIEW", message="notification enablement differs from the confirmed preview")
        return {"preview_sha256": digest, **({"notification_resume": effect} if resuming else {}),
                **({"legacy_service_profile": migration_profile} if migration_profile else {})}

    def publish(after: dict, *, title: str) -> dict:
        nonlocal revision, doc
        preview = publish_feature_document(repo_root=repo_base_fn(), config_path=source, config_doc=after,
                                           runtime_root=root, expected_source_sha256=revision)
        resume_preview = channel_resume_preview(after)
        preview.update(resume_preview)
        preview["requested_setting"] = {"feature": feature, "enabled": enabled}
        close_advice_states: dict[str, dict[str, Any]] | None = None
        if feature == "close-advice":
            before_overrides = {
                m: close_advice_market_override_info(doc, m)
                for m in configured_markets(doc)
            }
            close_advice_states = inspect_close_advice_market_states(repo_root=repo_base_fn(), config_doc=after)
            for m, prev_info in before_overrides.items():
                if prev_info.get("has_override"):
                    after_info = close_advice_market_override_info(after, m)
                    if not after_info.get("has_override") or after_info.get("override_enabled") is not prev_info.get("override_enabled"):
                        raise AgentToolError(
                            code="CONFIG_ERROR",
                            message=f"global close-advice toggle unexpectedly altered explicit market override for {m}",
                            details={"market": m, "before": prev_info, "after": after_info},
                        )
            preserved_overrides = {
                m: state for m, state in close_advice_states.items()
                if state["source"] == "market_override_preserved"
            }
            preview["requested_setting"].update(
                scope="global_default_preserving_market_overrides",
                market_effective_states=close_advice_states,
                preserved_market_overrides=preserved_overrides,
                all_markets_match_requested=all(
                    state["effective_enabled"] is bool(enabled) for state in close_advice_states.values()
                ),
            )
            preview["market_effective_states"] = close_advice_states
            preview["preserved_market_overrides"] = preserved_overrides
        if feature == "bot":
            bot_config = after.get("bot") or {}
            profile_name = bot_config.get("active_model")
            profiles = parse_model_profiles(bot_config.get("models"))
            preview["requested_setting"]["profile"] = profiles[profile_name].public_payload(active=True) if profile_name in profiles else None
        elif feature == "channel":
            preview["requested_setting"]["route"] = {key: (after.get("notifications") or {}).get(key)
                                                        for key in ("provider", "channel", "target")}
            if channel_controls:
                preview["requested_setting"].update(
                    channel=canonical_channel(provider),
                    controls=after["channels"][canonical_channel(provider)],
                    notifications_enabled=notifications_enabled(after))
        if (after.get("portfolio_management") or {}) != (doc.get("portfolio_management") or {}):
            preview["requested_setting"] = {"feature": "portfolio-management", "enabled": True,
                                             "scope": "global PM integration"}
        if resume_preview.get("notification_resume"):
            title = resume_preview["notification_resume"]["notice"] + " 确认开启？"
        if not preview_confirm(preview, title):
            return preview
        try:
            result = publish_feature_document(repo_root=repo_base_fn(), config_path=source, config_doc=after,
                                              runtime_root=root, apply=True, expected_source_sha256=revision)
        except KeyboardInterrupt:
            completed.append({"stage": "config_publication", "status": "interrupted", "write_applied": None,
                              "next_step": "Inspect authoring transaction recovery before retrying"})
            raise
        result.update(resume_preview)
        if feature == "close-advice" and close_advice_states is not None:
            readback_states: dict[str, bool] = {}
            for market, item in (result.get("markets") or {}).items():
                out_path = Path(str(item["output_config_path"]))
                compiled = json.loads(out_path.read_text(encoding="utf-8"))
                actual = bool((compiled.get("close_advice") or {}).get("enabled", False))
                expected = close_advice_states[market]["effective_enabled"]
                if actual != expected:
                    raise AgentToolError(
                        code="CONFIG_READBACK_FAILED",
                        message=f"published market {market} close_advice.enabled={actual} differs from expected {expected}",
                        details={"market": market, "target": str(out_path), "expected": expected, "actual": actual},
                    )
                readback_states[market] = actual
            result["requested_setting"] = preview["requested_setting"]
            result["market_effective_states"] = close_advice_states
            result["preserved_market_overrides"] = preview["preserved_market_overrides"]
            result["market_readback_enabled"] = readback_states
        completed.append(result)
        revision = result["source_revision"]["after_sha256"]
        doc = after
        return result

    def save_env(updates: dict[str, str]) -> dict:
        nonlocal env_revision, ordinary
        if not explicit_env and inherited_env and Path(inherited_env).expanduser().resolve() != env_path.resolve():
            raise AgentToolError(code="CONFIG_ERROR", message="another OM_ENV_FILE shadows this instance; pass --env-file explicitly",
                                 details={"env_file": inherited_env, "instance_env_file": str(env_path)})
        preview = write_feature_env(path=env_path, updates=updates,
                                    expected_source_sha256=getattr(args, "expected_env_sha256", None) or env_revision)
        if not preview_confirm(preview, "保存这些普通连接设置？"):
            return preview
        if not interactive and not getattr(args, "expected_env_sha256", None):
            raise AgentToolError(code="CONFIRMATION_REQUIRED", message="env apply also requires --expected-env-sha256")
        try:
            result = write_feature_env(path=env_path, updates=updates, apply=True, expected_source_sha256=env_revision)
        except KeyboardInterrupt:
            completed.append({"stage": "env_publication", "status": "interrupted", "write_applied": None,
                              "env_file": str(env_path), "next_step": "Read back this file and its backup before retrying"})
            raise
        completed.append(result)
        env_revision = result["source_revision"]["after_sha256"]
        ordinary = build_effective_env(environ={}, env_file=env_path).values
        return result

    def provision(logical_name: str) -> dict:
        if not interactive or not yes(f"现在在终端隐藏输入 {logical_name}？"):
            return {"status": "not_checked", "logical_name": logical_name,
                    "next_step": f"om secrets set {logical_name}"}
        action = ask("凭证操作（set 新增 / rotate 替换）", "set")
        if action not in {"set", "rotate"}:
            raise AgentToolError(code="INPUT_ERROR", message="credential action must be set or rotate")
        from src.infrastructure.secret_store.systemd_credentials import DEFAULT_ENCRYPTED_STORE
        namespace = argparse.Namespace(store_action=action, logical_name=logical_name, backend=None,
                                       store_root=str(DEFAULT_ENCRYPTED_STORE), confirm=False)
        try:
            result = secret_runner(namespace)
        except KeyboardInterrupt:
            completed.append({"stage": "credential", "logical_name": logical_name, "status": "interrupted",
                              "write_applied": None, "next_step": f"om secrets status {logical_name}"})
            raise
        except (AgentToolError, PermissionError) as exc:
            # No privilege escalation and no clear-text fallback from the form.
            return {"status": "pending", "logical_name": logical_name, "reason": str(exc),
                    "next_step": (f'sudo "$(command -v om)" secrets {action} {logical_name} --backend systemd'
                                  if sys.platform.startswith("linux") else f"om secrets {action} {logical_name} --backend keychain")}
        completed.append(result)
        return {"status": "stored", "logical_name": logical_name, "restart_required": True}

    try:
        enabled = getattr(args, "enabled", None)
        if enabled is None and not channel_controls:
            from src.application.config_yaml_holdings import holdings_included
            bot_config = doc.get("bot") if isinstance(doc.get("bot"), dict) else {}
            bot = bot_config
            close_root = doc.get("close_advice") if isinstance(doc.get("close_advice"), dict) else {}
            close_feat = (
                (doc.get("features") or {}).get("close_advice")
                if isinstance((doc.get("features") or {}).get("close_advice"), dict)
                else {}
            )
            close_current = (
                close_feat.get("enabled") is True
                if "enabled" in close_feat
                else close_root.get("enabled") is True
            )
            current_enabled = {"bot": bot.get("enabled") is True,
                               "channel": notifications_enabled(doc), "holdings": holdings_included(doc),
                               "close-advice": close_current}[feature]
            enabled = parse_enabled(ask(f"启用 {feature}（true/false）", str(current_enabled).lower()))
        credential = None
        extras: dict[str, Any] = {}
        after = feature_document(doc, feature=feature, enabled=enabled) if feature != "holdings" and (feature != "channel" or not enabled) and not channel_controls else doc
        if channel_controls:
            provider = getattr(args, "provider", None) or (ask("通道（feishu_app / wechat_clawbot）") if interactive else "")
            if not provider:
                raise AgentToolError(code="INPUT_ERROR", message="--provider is required for channel controls")
            if enabled is None and interactive:
                current = ((doc.get("channels") or {}).get(canonical_channel(provider)) or {}).get("enabled") is True
                enabled = parse_enabled(ask("启用此通道（true/false）", str(current).lower()))
            connection_fields = ("app_id", "recipient", "allowed_senders", "target", "label", "binding_name")
            supplied = {key for key in connection_fields if getattr(args, key, None) is not None}
            channel_setup = bool(supplied) or (interactive and enabled is True and not channel_flags and getattr(args, "enabled", None) is None)
            if provider == "feishu":
                provider = "feishu_app"
            unsupported = supplied & ({"target", "label", "binding_name"} if provider == "feishu_app" else {"app_id", "recipient"})
            if unsupported:
                raise AgentToolError(code="INPUT_ERROR", message=f"unsupported {provider} setup flags: {', '.join(sorted(unsupported))}")
            if channel_setup:
                if enabled is False:
                    raise AgentToolError(code="INPUT_ERROR", message="connection setup cannot be combined with --enabled false; disable with switch flags only")
                validate_channel_connection_setup(doc, provider)
                if interactive:
                    current_controls = ((doc.get("channels") or {}).get(canonical_channel(provider)) or {})
                    for key, prompt in (("receive_enabled", "接收消息及回复"), ("notify_enabled", "主动通知")):
                        if key not in channel_flags:
                            channel_flags[key] = parse_enabled(ask(prompt + "（true/false）", str(current_controls.get(key) is True).lower()))
            if "channels" not in doc:
                legacy_receivers, migration_profile = legacy_channel_receivers(config_path=source, runtime_root=root)
            after = feature_document(doc, feature=feature, enabled=enabled,
                                     values={"provider": provider, **channel_flags}, legacy_receive_channels=legacy_receivers)
            enabled = after["channels"][canonical_channel(provider)]["enabled"]
            if channel_setup and enabled is not True:
                raise AgentToolError(code="INPUT_ERROR", message="connection setup resolves to --enabled false; pass --enabled true or use switch flags only")
        if feature == "bot" and enabled:
            profiles = parse_model_profiles((doc.get("bot") or {}).get("models"))
            if interactive:
                output_fn("已有模型: " + (", ".join(profiles) or "无"))
            name = getattr(args, "profile", None) or (ask("模型配置名（已有或新建）") if interactive else "")
            if not name:
                raise AgentToolError(code="INPUT_ERROR", message="--profile is required when enabling Bot")
            if name in profiles and not getattr(args, "provider", None):
                after, profile = switch_active_model_profile(after, name=name)
            else:
                if interactive:
                    output_fn("Provider: " + ", ".join(item["provider"] for item in provider_catalog_payload()["providers"]))
                provider = getattr(args, "provider", None) or (ask("Provider") if interactive else "")
                model = getattr(args, "model", None) or (ask("模型名称") if interactive else "")
                context = getattr(args, "context_window_tokens", None)
                limit = getattr(args, "max_output_tokens", None)
                if interactive and context is None:
                    context = int(ask("模型上下文 token 上限（按提供商说明）"))
                if interactive and limit is None:
                    raw = ask("最大输出 token（已知支持自动值的模型可留空）")
                    limit = int(raw) if raw else None
                after, profile = add_model_profile_to_config(
                    after, name=name, provider=provider, model=model, base_url=getattr(args, "base_url", None),
                    context_window_tokens=context, max_output_tokens=limit,
                    replace=bool(getattr(args, "replace", False)), activate=True)
            extras["model"] = profile.public_payload(active=True)
            result = publish(after, title="保存 Bot 模型并启用？")
            if result["write_applied"] and profile.credential_name:
                credential = provision(profile.credential_name)
        elif feature == "channel" and (channel_setup or (not channel_controls and enabled)):
            provider = provider if channel_controls else (getattr(args, "provider", None) or (ask("通知通道（feishu_app / wechat_clawbot）") if interactive else ""))
            if provider == "feishu":
                provider = "feishu_app"
            values = {"provider": provider, **channel_flags, **({"configure_connection": True} if channel_controls else {})}
            if provider == "feishu_app":
                updates = {}
                for attr, key, prompt in (("app_id", "OM_FEISHU_BOT_APP_ID", "飞书 App ID"),
                                           ("recipient", "OM_FEISHU_BOT_USER_OPEN_ID", "通知收件人 open_id"),
                                           ("allowed_senders", "OM_FEISHU_BOT_ALLOWED_OPEN_IDS", "允许与 Bot 对话的 open_id（逗号分隔）")):
                    value = getattr(args, attr, None)
                    if value is None and interactive:
                        value = ask(prompt, ordinary.get(key, ""))
                    if not value:
                        value = ordinary.get(key, "")
                    if not value:
                        raise AgentToolError(code="INPUT_ERROR", message=f"{key} is required")
                    updates[key] = value
                after = feature_document(doc, feature=feature, enabled=enabled, values=values, legacy_receive_channels=legacy_receivers)
                # Validate the enablement confirmation before the separately authorized env write.
                channel_resume_preview(after)
                extras["env"] = save_env(updates)
                if interactive and not extras["env"]["write_applied"]:
                    return {"ok": True, "status": "cancelled", "completed_steps": completed, **extras}
                result = publish(after, title="启用此通知通道？")
                if result["write_applied"]:
                    credential = provision("feishu.bot.app_secret")
            elif provider == "wechat_clawbot":
                label = getattr(args, "label", None) or "default"
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", label):
                    raise AgentToolError(code="INPUT_ERROR", message="invalid WeChat state label")
                state = root / "output_shared" / "state" / "channels" / "wechat_clawbot" / label
                target = getattr(args, "target", None)
                if not target and interactive:
                    if not yes("开始微信扫码登录并绑定？此步会联系微信并保存绑定，不启用运行时收信"):
                        return {"ok": True, "feature": feature, "status": "cancelled", "completed_steps": completed}
                    bot_config_path = str(default_bot_config_path(repo_root=root))
                    binding_name = getattr(args, "binding_name", None) or "ops"
                    step = {"stage": "wechat_binding", "status": "incomplete", "write_applied": None,
                            "state_dir": str(state), "bot_config_path": bot_config_path,
                            "next_step": "Inspect saved login and binding before retrying; configuration is published separately"}
                    completed.append(step)
                    try:
                        connected = wechat_connector(base=root, label=label, state_dir=str(state),
                                                     name=binding_name, bot_config_path=bot_config_path,
                                                     setup_authorized=True,
                                                     progress_fn=lambda event: output_fn(json.dumps(event, ensure_ascii=False)))
                    except (EOFError, KeyboardInterrupt):
                        step["status"] = "interrupted"
                        raise
                    except WechatClawbotError as exc:
                        raise AgentToolError(code="WECHAT_CONNECTION_ERROR", message=str(exc)) from exc
                    finally:
                        store = WechatClawbotStateStore(state)
                        try:
                            step["readback"] = {"login_saved": bool(store.load_state().get("bot_token")),
                                                "binding_saved": binding_name in store.safe_bindings()}
                        except (OSError, ValueError):
                            step["readback"] = {"status": "unavailable"}
                    step.update(wechat_binding=connected, status="bound" if connected.get("ok") else "incomplete")
                    if not connected.get("ok"):
                        return {"ok": False, "status": "binding_incomplete", "completed_steps": completed}
                    target = (connected.get("data") or {}).get("target")
                if not target:
                    raise AgentToolError(code="INPUT_ERROR", message="--target is required; bind with om channel wechat-clawbot connect")
                from src.application.channels.wechat_clawbot.state import load_wechat_clawbot_binding, resolve_wechat_clawbot_target
                resolved_target = resolve_wechat_clawbot_target(target, notifications={"wechat_clawbot_label": label})
                if resolved_target.label != label:
                    raise AgentToolError(code="INPUT_ERROR", message="WeChat target label differs from the selected state label")
                if getattr(args, "binding_name", None) and resolved_target.binding_name != args.binding_name:
                    raise AgentToolError(code="INPUT_ERROR", message="WeChat --binding-name differs from --target")
                values.update(target=target, wechat_clawbot_label=label, wechat_clawbot_state_dir=str(state))
                binding = load_wechat_clawbot_binding(base=root, target=target, notifications=values)
                allowed = getattr(args, "allowed_senders", None)
                if interactive and allowed is None:
                    existing_allowed = ((doc.get("inbound") or {}).get("wechat_clawbot") or {}).get("allowed_senders", "")
                    allowed = ask("允许与 Bot 对话的微信用户（逗号分隔）", existing_allowed or f"wechat:{binding.to_user_id}")
                if allowed is not None:
                    values["allowed_senders"] = allowed
                after = feature_document(doc, feature=feature, enabled=enabled, values=values, legacy_receive_channels=legacy_receivers)
                result = publish(after, title="启用此微信通知绑定？")
            else:
                raise AgentToolError(code="INPUT_ERROR", message="--provider must be feishu_app or wechat_clawbot")
        elif feature == "holdings":
            service_url = getattr(args, "service_url", None)
            if enabled and interactive:
                service_url = service_url or ask("同机 PM 服务地址", ordinary.get("PORTFOLIO_SERVICE_URL", DEFAULT_SERVICE_URL))
            enable_pm = bool(enabled and not portfolio_management_enabled(doc))
            if enable_pm and not interactive and not getattr(args, "enable_pm", False):
                raise AgentToolError(code="CONFIG_ERROR", message="PM integration is disabled; preview with --enable-pm or use interactive configure")
            kwargs = dict(repo_root=repo_base_fn(), config_path=source, runtime_root=root, enabled=enabled, enable_pm=enable_pm)
            if enabled:
                kwargs["service_url"] = service_url or ordinary.get("PORTFOLIO_SERVICE_URL", DEFAULT_SERVICE_URL)
            preview = holdings_setter(**kwargs)
            extras["preflight"] = preview.get("preflight")
            if enabled and service_url:
                extras["env"] = write_feature_env(path=env_path, updates={"PORTFOLIO_SERVICE_URL": service_url},
                                                  expected_source_sha256=getattr(args, "expected_env_sha256", None) or env_revision)
                preview["connection"] = extras["env"]
            if (preview.get("preflight") or {}).get("status") == "failed":
                return {"ok": False, "status": "preflight_failed", "result": preview, "completed_steps": completed, **extras}
            if not interactive and getattr(args, "apply", False) and getattr(args, "expected_preview_sha256", None) != preview["preview_sha256"]:
                raise AgentToolError(code="STALE_PREVIEW", message="Holdings apply differs from confirmed preview")
            title = ("同时启用全局 PM 集成，并将预览中的非富途券商纳入指派后分布？" if enable_pm
                     else "将预览中的非富途券商纳入指派后分布？" if enabled else "关闭 Holdings 补充？")
            if preview_confirm(preview, title):
                if enabled and service_url:
                    extras["env"] = save_env({"PORTFOLIO_SERVICE_URL": service_url})
                    if not extras["env"]["write_applied"]:
                        return {"ok": True, "status": "cancelled", "completed_steps": completed, **extras}
                try:
                    result = holdings_setter(**kwargs, apply=True, confirm=True, expected_source_sha256=revision,
                                             expected_preview_sha256=(preview["preview_sha256"] if interactive else getattr(args, "expected_preview_sha256", None)))
                except KeyboardInterrupt:
                    completed.append({"stage": "holdings_publication", "status": "interrupted", "write_applied": None,
                                      "next_step": "Inspect authoring transaction recovery before retrying"})
                    raise
                completed.append(result)
            else:
                result = preview
        else:
            result = publish(after, title=f"保存 {feature} {'启用' if enabled else '关闭'}设置？")
        out = {"ok": True, "feature": feature, "status": "configured" if result.get("write_applied") else ("cancelled" if interactive else "preview"),
                "enabled": enabled, "result": result, "credential": credential, "completed_steps": completed,
                "external_check": "not_performed", "service_restarted": False, **extras}
        if is_json_mode():
            out = ensure_write_contract_fields(
                out,
                before_summary={"source_sha256": (result.get("source_revision") or {}).get("before_sha256")} if isinstance(result, dict) else None,
                after_summary={"feature": feature, "enabled": enabled},
            )
            out["dry_run"] = not bool(result.get("write_applied")) if isinstance(result, dict) else True
            out["write_applied"] = bool(result.get("write_applied")) if isinstance(result, dict) else False
            if isinstance(result, dict):
                out["audit_id"] = result.get("audit_id")
                out["backup_path"] = result.get("backup_path")
                out["rollback_hint"] = result.get("rollback_hint")
                if "source_revision" in result and "source_revision" not in out:
                    out["source_revision"] = result["source_revision"]
        return out
    except (EOFError, KeyboardInterrupt):
        return {"ok": True, "feature": feature, "status": "cancelled", "completed_steps": completed}
    except AgentToolError as exc:
        if completed:
            raise AgentToolError(code=exc.code, message=exc.message, hint=exc.hint,
                                 details={**(exc.details or {}), "completed_steps": completed}) from exc
        raise
    except argparse.ArgumentTypeError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc), details={"completed_steps": completed}) from exc
    except (OSError, ValueError) as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=str(exc),
                             details={"completed_steps": completed}) from exc
