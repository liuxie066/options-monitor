from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

import src.application.config_validator as mod


def _base_cfg() -> dict[str, object]:
    return {
        "accounts": ["user1"],
        "account_settings": {
            "user1": {
                "type": "futu",
                "futu": {"account_id": "REAL_12345678"},
            }
        },
        "portfolio": {
            "broker": "富途",
            "account": "user1",
            "source": "futu",
            "base_currency": "CNY",
        },
        "symbols": [
            {
                "symbol": "NVDA",
                "market": "US",
                "fetch": {"source": "futu"},
                "sell_put": {"enabled": False},
                "sell_call": {"enabled": False},
            }
        ],
    }


def _config(**sections: object) -> dict[str, object]:
    cfg = _base_cfg()
    cfg.update(sections)
    return cfg


def _reject(cfg: dict[str, object], *expected: str) -> None:
    with pytest.raises(SystemExit) as _caught:
        mod.validate_config(cfg)
    message = str(_caught.value)
    for fragment in expected:
        assert fragment in message


def _reject_config(*expected: str, **sections: object) -> None:
    _reject(_config(**sections), *expected)


def test_validate_config_rejects_empty_notification_target() -> None:
    _reject_config(
        "notifications.target must be a non-empty wechat_clawbot binding string",
        notifications={"provider": "wechat_clawbot", "target": ""},
    )


def test_validate_config_rejects_non_string_notification_target() -> None:
    _reject_config(
        "notifications.target must be a string when configured",
        notifications={"provider": "wechat_clawbot", "target": ["ou_x"]},
    )


def test_validate_config_rejects_openclaw_notification_route() -> None:
    _reject_config(
        "OpenClaw notification routing has been removed",
        notifications={
            "provider": "openclaw",
            "channel": "openclaw-weixin",
            "target": "clawbot:test-room",
        },
    )


def test_validate_config_rejects_retired_agent_config() -> None:
    _reject_config(
        "agent.* config is retired; use bot.*",
        agent={"runtime": {"enabled": "yes"}},
    )


def test_validate_config_rejects_invalid_bot_context_window() -> None:
    _reject_config(
        "bot.context_window_messages must be an integer",
        bot={"context_window_messages": "many"},
    )
    _reject_config(
        "bot.context_window_messages must be <= 20",
        bot={"context_window_messages": 21},
    )


def test_validate_config_rejects_bot_mode() -> None:
    _reject_config(
        "bot has unsupported keys: mode",
        bot={"mode": "disabled"},
    )


def test_validate_config_rejects_non_object_assistant() -> None:
    _reject_config("bot must be an object", bot=False)


def test_validate_config_rejects_invalid_bot_llm_config() -> None:
    _reject_config(
        "bot.llm.enabled is retired; use bot.enabled",
        bot={"llm": {"enabled": True}},
    )
    _reject_config(
        "bot.llm.provider must be a string",
        bot={"llm": {"provider": ["openai"]}},
    )


def test_validate_config_rejects_retired_bot_choices() -> None:
    for value in (True, False, "yes", None):
        _reject_config("unsupported keys", bot={"bot": {"toolsets": {"portfolio": value}}})
    _reject_config("unsupported keys", bot={"bot": {"tool_loading_mode": "directory"}})
    _reject_config(
        "bot.llm.base_url must be a string",
        bot={"llm": {"base_url": ["https://llm.example/v1"]}},
    )
    _reject_config(
        "bot.llm.base_url must start with http:// or https:// when set",
        bot={"llm": {"base_url": "llm.example/v1"}},
    )
    _reject_config(
        "bot.llm.confidence_min must be between 0 and 1",
        bot={"llm": {"confidence_min": 1.5}},
    )
    _reject_config(
        "bot.llm.timeout_seconds must be an integer",
        bot={"llm": {"timeout_seconds": "slow"}},
    )
    _reject_config(
        "bot.llm.timeout_seconds must be <= 120",
        bot={"llm": {"timeout_seconds": 121}},
    )
    _reject_config(
        "bot.llm.max_output_tokens must be >= 64",
        bot={"llm": {"max_output_tokens": 63}},
    )
    mod.validate_config(_config(bot={"llm": {"max_output_tokens": 4097}}))
    _reject_config(
        "bot.llm.provider must be one of: openai, deepseek, kimi",
        bot={"llm": {"provider": "anthropic"}},
    )


def test_validate_config_rejects_legacy_bot_modes_and_accepts_bot_config() -> None:
    _reject_config(
        "bot has unsupported keys: mode",
        bot={
            "mode": "llm_router",
            "llm": {"provider": "", "model": "gpt-5.2", "api_key_env": "OM_LLM_API_KEY"},
        },
    )
    _reject_config("bot has unsupported keys: mode", bot={"mode": "deterministic"})
    _reject_config("bot.enabled must be a boolean", bot={"enabled": "yes"})
    _reject_config("bot has unsupported keys: planner", bot={"planner": "enabled"})
    _reject_config("bot has unsupported keys: planner", bot={"planner": {"enabled": "yes"}})
    mod.validate_config(
        _config(
            bot={
                "enabled": True,
                    "llm": {
                    "provider": "openai",
                    "base_url": "https://llm.example/v1",
                    "model": "gpt-5.2",
                    "api_key_env": "OM_LLM_API_KEY",
                    "timeout_seconds": 20,
                    "context_window_tokens": 24000,
                    "max_output_tokens": 512,
                },
            }
        )
    )
    mod.validate_config(
        _config(
            bot={
                "enabled": True,
                    "llm": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "model": "deepseek-v4-flash",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "timeout_seconds": 20,
                    "context_window_tokens": 24000,
                    "max_output_tokens": 512,
                },
            }
        )
    )


@pytest.mark.parametrize(
    ("context_window_tokens", "message"),
    [
        (None, "context_window_tokens is required"),
        (4095, "context_window_tokens must be >= 4096"),
        (2_000_001, "context_window_tokens must be <= 2000000"),
        (2512, "context_window_tokens must be >= 4096"),
        (4096, "must exceed output reservation 4096 by more than 2000"),
    ],
)
def test_validate_active_bot_context_window(context_window_tokens, message) -> None:
    llm = {
        "provider": "openai",
        "model": "gpt-5.2",
        "max_output_tokens": 4096 if context_window_tokens == 4096 else 2048,
    }
    if context_window_tokens is not None:
        llm["context_window_tokens"] = context_window_tokens
    cfg = _config(
        bot={
            "enabled": True,
            "llm": llm,
        }
    )

    with pytest.raises(SystemExit, match=message):
        mod.validate_config(cfg)


def test_validate_config_rejects_retired_intake_multiplier_metadata() -> None:
    _reject_config(
        "intake.multiplier_by_symbol is retired",
        intake={"symbol_aliases": {"中海油": "0883.HK"}, "multiplier_by_symbol": {"0883.HK": 1000}},
    )


def test_validate_config_accepts_wechat_clawbot_without_feishu_secrets() -> None:
    mod.validate_config(_config(notifications={"channel": "wechat_clawbot", "target": "clawbot:test-room"}))


def test_validate_config_accepts_feishu_app_without_config_target() -> None:
    mod.validate_config(_config(notifications={"provider": "feishu_app"}))


def test_validate_config_rejects_feishu_app_config_target() -> None:
    _reject_config(
        "OM_FEISHU_BOT_USER_OPEN_ID",
        notifications={"provider": "feishu_app", "target": "ou_xxx"},
    )


def test_validate_config_rejects_empty_wechat_clawbot_target() -> None:
    _reject_config(
        "notifications.target must be a non-empty wechat_clawbot binding string",
        notifications={"channel": "wechat_clawbot", "target": ""},
    )


def test_validate_config_rejects_unsupported_notification_channel() -> None:
    _reject_config(
        "notifications.provider must be one of: wechat_clawbot, feishu_app",
        notifications={"provider": "sms", "target": "user:test"},
    )


def test_validate_config_rejects_removed_openclaw_channel_with_wechat_provider() -> None:
    _reject_config(
        "OpenClaw notification routing has been removed",
        "provider=wechat_clawbot",
        notifications={"provider": "wechat_clawbot", "channel": "openclaw-weixin", "target": "wechat:ops"},
    )


def test_validate_config_rejects_removed_openclaw_transport_channel() -> None:
    _reject_config(
        "OpenClaw notification routing has been removed",
        notifications={"transport_channel": "openclaw-weixin", "target": "wechat:ops"},
    )


def test_validate_config_rejects_non_boolean_trade_intake_enabled() -> None:
    _reject_config(
        "trade_intake.enabled must be a boolean",
        trade_intake={"enabled": "false"},
    )


def test_validate_config_rejects_non_boolean_account_trade_intake_enabled() -> None:
    cfg = _base_cfg()
    cfg["account_settings"]["user1"]["trade_intake_enabled"] = "false"

    _reject(cfg, "account_settings.user1.trade_intake_enabled must be a boolean")


def test_validate_config_rejects_futu_account_without_account_id() -> None:
    cfg = _base_cfg()
    cfg["account_settings"]["user1"]["futu"] = {}

    _reject(cfg, "account_settings.user1.futu.account_id must be a non-empty string")


def test_validate_config_requires_host_port_for_multiple_futu_accounts() -> None:
    cfg = _base_cfg()
    cfg["accounts"] = ["user1", "sy"]
    cfg["account_settings"]["sy"] = {
        "type": "futu",
        "futu": {"account_id": "REAL_87654321", "host": "127.0.0.1", "port": 11112},
    }

    _reject(
        cfg,
        "account_settings.user1.futu.host must be set when multiple futu accounts are configured",
    )


def test_validate_config_rejects_lossy_or_out_of_range_futu_ports() -> None:
    for value, expected in (
        (11111.9, "must be an integer"),
        (True, "must be an integer"),
        ("11111.0", "must be an integer"),
        (" 11111", "must be an integer"),
        (0, "must be between 1 and 65535"),
        (70000, "must be between 1 and 65535"),
    ):
        cfg = _base_cfg()
        cfg["account_settings"]["user1"]["futu"]["port"] = value

        _reject(cfg, expected)


def test_validate_config_rejects_unknown_futu_trade_environments() -> None:
    cases = [
        ("portfolio.futu.trd_env", lambda cfg: cfg["portfolio"].update(
            futu={"host": "127.0.0.1", "port": 11111, "trd_env": "SIMULATED"}
        )),
        (
            "account_settings.user1.futu.trd_env",
            lambda cfg: cfg["account_settings"]["user1"]["futu"].update(
                trd_env="PAPER"
            ),
        ),
        (
            "NVDA.fetch.trd_env",
            lambda cfg: cfg["symbols"][0]["fetch"].update(
                trd_env="PRODUCTION"
            ),
        ),
    ]
    for expected, mutate in cases:
        cfg = _base_cfg()
        mutate(cfg)
        _reject(cfg, expected)


def test_validate_config_accepts_option_positions_auto_close_enabled_boolean() -> None:
    mod.validate_config(
        _config(
            option_positions={
                "auto_close": {
                    "enabled": False,
                    "receipt": {"enabled": True, "notify_failed": True, "notify_noop": False},
                }
            }
        )
    )


def test_validate_config_rejects_non_boolean_option_positions_auto_close_enabled() -> None:
    _reject_config(
        "option_positions.auto_close.enabled must be a boolean",
        option_positions={"auto_close": {"enabled": "no"}},
    )


def test_validate_config_rejects_non_boolean_option_positions_auto_close_receipt() -> None:
    _reject_config(
        "option_positions.auto_close.receipt.enabled must be a boolean",
        option_positions={"auto_close": {"receipt": {"enabled": "yes"}}},
    )


def test_validate_config_rejects_option_positions_feishu_sync_config() -> None:
    _reject_config(
        "option_positions.sync_to_feishu has been removed",
        option_positions={"sync_to_feishu": {"enabled": True}},
    )


def test_validate_config_rejects_inline_secret_material() -> None:
    _reject_config(
        "must not contain inline secret material",
        feishu={"app_secret": "secret_in_json"},
    )


def test_validate_config_rejects_retired_feishu_callback_keys() -> None:
    _reject_config(
        "feishu.bot.app_secret logical credential",
        inbound={"feishu": {"verification_token_env": "OM_OLD_TOKEN"}},
    )


def test_validate_config_accepts_default_off_daily_brief() -> None:
    mod.validate_config(
        _config(
            notifications={
                "daily_brief": {
                    "max_total_items": 40,
                    "max_close_items": 5,
                    "max_roll_up_items": 5,
                    "max_roll_down_items": 5,
                    "max_candidates_per_strategy": 3,
                    "max_rejection_reasons": 5,
                }
            }
        )
    )


@pytest.mark.parametrize("key", ["max_close_items", "max_roll_up_items", "max_roll_down_items"])
@pytest.mark.parametrize("value", [0, 5, 20])
def test_validate_config_accepts_independent_holding_section_budget(key: str, value: int, capsys) -> None:
    cfg = _config(notifications={"daily_brief": {key: value}})
    before = deepcopy(cfg)
    mod.validate_config(cfg)
    assert cfg["notifications"] == before["notifications"]
    assert "deprecated" not in capsys.readouterr().err


@pytest.mark.parametrize("key", ["max_close_items", "max_roll_up_items", "max_roll_down_items"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "must be an integer"),
        (False, "must be an integer"),
        (-1, "must be between 0 and 20"),
        (21, "must be between 0 and 20"),
        (5.0, "must be an integer"),
        (None, "must be an integer"),
        ("5", "must be an integer"),
        ([], "must be an integer"),
    ],
)
def test_validate_config_rejects_invalid_holding_section_budget(key: str, value, expected: str) -> None:
    _reject_config(
        f"notifications.daily_brief.{key} {expected}",
        notifications={"daily_brief": {key: value}},
    )


@pytest.mark.parametrize("value", [1, 20, 40])
def test_validate_config_accepts_daily_brief_total_budget(value: int) -> None:
    mod.validate_config(_config(notifications={"daily_brief": {"max_total_items": value}}))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "must be an integer"),
        (False, "must be an integer"),
        (-1, "must be between 1 and 40"),
        (0, "must be between 1 and 40"),
        (41, "must be between 1 and 40"),
        (40.0, "must be an integer"),
        (None, "must be an integer"),
        ("40", "must be an integer"),
        ({}, "must be an integer"),
    ],
)
def test_validate_config_rejects_invalid_daily_brief_total_budget(value, expected: str) -> None:
    _reject_config(
        f"notifications.daily_brief.max_total_items {expected}",
        notifications={"daily_brief": {"max_total_items": value}},
    )


@pytest.mark.parametrize("value", [1, 3, 20])
def test_validate_config_accepts_daily_brief_candidate_budget(value: int) -> None:
    mod.validate_config(_config(notifications={"daily_brief": {"max_candidates_per_strategy": value}}))


@pytest.mark.parametrize("value", [True, False, -1, 0, 21, 3.0, None, "3"])
def test_validate_config_rejects_invalid_daily_brief_candidate_budget(value) -> None:
    _reject_config(
        "notifications.daily_brief.max_candidates_per_strategy must be",
        notifications={"daily_brief": {"max_candidates_per_strategy": value}},
    )


@pytest.mark.parametrize("value", [0, 5, 20])
def test_validate_config_accepts_daily_brief_account_budget(value: int, capsys) -> None:
    cfg = _config(notifications={"daily_brief": {"max_items_per_account": value}})
    before = deepcopy(cfg)
    mod.validate_config(cfg)
    warning = capsys.readouterr().err
    assert "notifications.daily_brief.max_items_per_account is deprecated and ignored" in warning
    assert "default 5 close, 3 roll-up and 3 roll-down per account and market" in warning
    for key in ("max_close_items", "max_roll_up_items", "max_roll_down_items", "max_total_items"):
        assert f"notifications.daily_brief.{key}" in warning
    assert "remove them explicitly from config.yaml" in warning
    assert "docs/NOTIFICATION_BRIEF_SELECTION.md" in warning
    assert cfg["notifications"] == before["notifications"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "must be an integer"),
        (False, "must be an integer"),
        (-1, "must be between 0 and 20"),
        (21, "must be between 0 and 20"),
        (5.0, "must be an integer"),
        (None, "must be an integer"),
        ("5", "must be an integer"),
    ],
)
def test_validate_config_rejects_invalid_daily_brief_account_budget(value, expected: str) -> None:
    _reject_config(
        f"notifications.daily_brief.max_items_per_account {expected}",
        notifications={"daily_brief": {"max_items_per_account": value}},
    )


@pytest.mark.parametrize("value", [1, 5, 20])
def test_validate_config_accepts_legacy_daily_brief_limit_with_migration_warning(
    value: int, capsys,
) -> None:
    cfg = _config(
        notifications={
            "daily_brief": {
                "max_close_items": 0,
                "max_roll_up_items": 7,
                "max_roll_down_items": 2,
                "max_total_items": 12,
                "max_actions_per_priority": value,
            }
        }
    )
    before = deepcopy(cfg)
    mod.validate_config(cfg)
    warning = capsys.readouterr().err
    assert "notifications.daily_brief.max_actions_per_priority is deprecated and ignored" in warning
    assert "default 5 close, 3 roll-up and 3 roll-down per account and market" in warning
    for key in ("max_close_items", "max_roll_up_items", "max_roll_down_items", "max_total_items"):
        assert f"notifications.daily_brief.{key}" in warning
    assert "notifications.daily_brief.max_items_per_account" not in warning
    assert "close_advice.max_items_per_account remains valid for standalone Close Advice only" in warning
    assert "remove them explicitly from config.yaml" in warning
    assert "docs/NOTIFICATION_BRIEF_SELECTION.md" in warning
    assert cfg["notifications"] == before["notifications"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "must be an integer"),
        (False, "must be an integer"),
        (-1, "must be between 1 and 20"),
        (0, "must be between 1 and 20"),
        (21, "must be between 1 and 20"),
        (5.0, "must be an integer"),
        (None, "must be an integer"),
        ("5", "must be an integer"),
    ],
)
def test_validate_config_rejects_invalid_legacy_daily_brief_limit(value, expected: str) -> None:
    _reject_config(
        f"notifications.daily_brief.max_actions_per_priority {expected}",
        notifications={
            "daily_brief": {"max_close_items": 7, "max_total_items": 40, "max_actions_per_priority": value}
        },
    )


def test_daily_brief_defaults_and_examples_use_account_budget_without_legacy_warning(capsys) -> None:
    from src.application.config_defaults import DEFAULT_CONFIG

    root = Path(__file__).resolve().parents[1]
    example = json.loads((root / "configs" / "examples" / "user.common.example.json").read_text())
    system = json.loads((root / "configs" / "system.json").read_text())
    for notifications in (
        DEFAULT_CONFIG["defaults"]["notifications"],
        system["defaults"]["notifications"],
        example["notifications"],
    ):
        brief = notifications["daily_brief"]
        assert brief["max_total_items"] == 40
        assert brief["max_close_items"] == 5
        assert brief["max_roll_up_items"] == 3
        assert brief["max_roll_down_items"] == 3
        assert brief["max_candidates_per_strategy"] == 3
        assert brief["max_rejection_reasons"] == 5
        assert "max_items_per_account" not in brief
        assert "max_actions_per_priority" not in brief
        mod.validate_config(_config(notifications=notifications))
    warning = capsys.readouterr().err
    assert "max_items_per_account" not in warning
    assert "max_actions_per_priority" not in warning


@pytest.mark.parametrize("value", [0, 5, 25])
def test_close_advice_budget_keeps_standalone_scope_with_daily_brief_guidance(value: int, capsys) -> None:
    cfg = _config(
        close_advice={"max_items_per_account": value},
        notifications={"daily_brief": {"max_close_items": 7}},
    )
    before = deepcopy(cfg)
    mod.validate_config(cfg)
    warning = capsys.readouterr().err
    assert warning == ""
    assert cfg["notifications"] == before["notifications"]
    assert cfg["close_advice"] == before["close_advice"]


def test_validate_config_rejects_invalid_daily_brief_contract() -> None:
    for daily_brief, expected in (
        (True, "notifications.daily_brief must be an object"),
        ({"enabled": "yes"}, "notifications.daily_brief.enabled is retired"),
        ({"max_actions_per_priority": 0}, "must be between 1 and 20"),
        ({"max_candidates_per_strategy": 21}, "must be between 1 and 20"),
        ({"max_rejection_reasons": 1.5}, "must be an integer"),
    ):
        _reject_config(expected, notifications={"daily_brief": daily_brief})


def test_daily_brief_defaults_and_examples_remove_deprecated_enabled_switch() -> None:
    from src.application.config_defaults import DEFAULT_CONFIG

    root = Path(__file__).resolve().parents[1]
    example = json.loads((root / "configs" / "examples" / "user.common.example.json").read_text())
    system = json.loads((root / "configs" / "system.json").read_text())

    assert "enabled" not in DEFAULT_CONFIG["defaults"]["notifications"]["daily_brief"]
    assert "enabled" not in example["notifications"]["daily_brief"]
    assert "enabled" not in system["defaults"]["notifications"]["daily_brief"]


def test_retired_daily_brief_switch_is_rejected_but_style_still_warns(capsys) -> None:
    for enabled in (True, False):
        _reject_config("remove it explicitly from config.yaml", notifications={"daily_brief": {"enabled": enabled}})
    mod.validate_config(_config(notifications={"render_style": "legacy"}))
    assert "NOTIFICATIONS_RENDER_STYLE_DEPRECATED" in capsys.readouterr().err


def test_notification_render_style_rejects_unknown_or_wrong_type() -> None:
    for value in ("typo", 1, None):
        _reject_config(
            "notifications.render_style must be one of: compact, legacy",
            notifications={"render_style": value},
        )


def test_csp_max_loss_warning_threshold_is_a_positive_fraction():
    key = "csp_max_loss_nav_warning_threshold"
    mod.validate_config(_config(notifications={"daily_brief": {key: 0.025}}))
    for value in (0, -1, True, None, float("inf")):
        _reject_config(f"notifications.daily_brief.{key} must be", notifications={"daily_brief": {key: value}})
