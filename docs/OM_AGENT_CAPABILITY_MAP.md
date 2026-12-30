# OM Capability Surfaces

This document records the current capability surfaces. External Agent usage
is governed by repository root [`SKILL.md`](../SKILL.md); runtime ownership
and Bot design are defined in [ARCHITECTURE.md](ARCHITECTURE.md) and
[BOT_DESIGN.md](BOT_DESIGN.md).

## Surfaces

| Surface | Entry | Authority |
|---|---|---|
| Native CLI (Human & External Agents) | `./om` (`--version`, `--schema`, `--json`) | `src/interfaces/cli/main.py` + `src/interfaces/cli/registry.py` + `src/interfaces/cli/specs/` (`schema_registry.py` compat facade) + root `SKILL.md` |
| Deterministic Control | `./om bot handle` / `./om channel feishu` | explicit slash command parser, pending-operation store, and `src/application/bot/control/` |
| Built-in Bot & Local Optional `/prompt` | deterministic control & local `/prompt` through `./om bot handle` or `./om analysis` | Bot Control + Host store (private internal `agent_tool_registry` / `agent_tools/`); `/prompt` and weekly post-analysis are local-only optional capabilities (disabled when host `codex` is absent); legacy `./om bot run` / `eval` model entries are retired |

The external CLI Tool Gateway (`./om tools` and `./om-agent`) has been retired.
`om agent` and `om assistant` remain compatible aliases of `om bot`. External
agents operate OM through native `./om` commands, offline `--schema`, `--json`,
and optimistic-lock preview/apply workflows; secondary confirmation is owned by
the external Agent rather than an OM approval gateway.

The internal Bot-private tool registry (`src/application/agent_tool_registry.py`,
`src/application/tool_execution.py`, `src/application/agent_tools/*`, including
`project_context` and `project_files`) remains private to the built-in Bot and
internal application adapters. It currently contains 45 internal tools, including
30 pure-read tools. `portfolio.TOOLS` retains only `portfolio_assignment_scenario`
and `portfolio_greeks_stress`; native `query_cash_headroom`, `get_portfolio_context`
and option analysis remain. `portfolio_query`, `portfolio_pnl_bridge` and
`portfolio_cash_bridge` are retired and rejected. Diagnostics omit them as well.

PM integration now serves only GET `/api/v1/cash-flows` for withdrawal reserves
and corrections, and read-only POST `/api/v1/analysis/valuation-evidence` for
non-Futu asset supplementation. Both are gated by `portfolio_management.enabled`;
valuation defaults to explicit `holdings_scope=non_futu` and rejects other scopes
before calling PM. Holdings inclusion retains its separate configuration and
risk-quality requirements. OM never sends trade-triggered holdings refreshes.

For separate account/holding/cash queries, the upper-level Agent uses the installed
Mino in the corresponding instance: inspect `mino account list`,
`mino holding --help`, `mino cash balance --help` and the relevant `--schema`,
then use `--json`. OM does not forward these requests or promise equivalent old
view evidence or PnL/cash bridges. The `om_chat` Scene sections below describe the
retired historical Bot design, not current model-tool availability.

## Deterministic Control

Control handles only explicit protocol:

- slash commands and other unambiguous operator commands;
- sender allowlist and message-id idempotency;
- read command execution;
- write previews;
- pending-operation confirm and cancel;
- audit and operation receipts.

Control does not classify free-form business questions and does not maintain an
LLM-visible or planner-allowed capability map.

Write-capable actions remain:

```text
explicit command -> preview receipt -> pending operation -> confirm -> apply
```

## Bot

All non-Control text enters the single `om_chat` Scene when Bot is enabled.
The model chooses among Host-projected pure-read tools and returns natural
language final text. On channel runs it may also use one generic
`request_control_preview` meta-tool; the available preview capabilities are
projected from the deterministic Control catalog. Service prepares contracts;
it does not route by business keywords, task profile, strategy, month, account,
or expected tool sequence.

Bot must not:

- receive write, confirm, cancel, or apply tools;
- directly mutate config, positions, trade events, notifications, services,
  portfolio-management, or broker state;
- fall back to a fixed evidence collection recipe;
- define monthly-review or other business-specific runtime capabilities.

## Configuration

The canonical authoring example for `config.yaml` declares the model profile it
selects:

```yaml
bot:
  enabled: true
  active_model: deepseek-default
  models:
    deepseek-default:
      provider: deepseek
      model: deepseek-chat
      api_key_env: DEEPSEEK_API_KEY
      context_window_tokens: 24000
      max_output_tokens: 2048
```

`bot.models` and `bot.active_model` resolve the provider used by
Bot. `api_key_env` names an environment variable; it is not a key value.
`./om config build-bot --dry-run` validates this authoring structure without
contacting the provider or verifying credential availability. Real model runs
require separate configuration and authorization.

The retired top-level `assistant` key is rejected, including the old
`assistant.planner` and `assistant.agent_loop` shapes. Per-scene channel
allowlists are not supported runtime controls.

## Verification

```bash
./om --version --json
./om --schema
./om bot commands
./om bot capabilities
./om bot llm-check
./om bot run --text "当前期权风险主要集中在哪里" --config-key us
```

Real-model Bot runs can send private OM evidence to the configured provider
and require explicit operator approval.
