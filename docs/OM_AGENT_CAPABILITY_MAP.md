# OM Capability Surfaces

This document records the current capability surfaces (`v4.6.130`, `main@13a2ad23c`).
External Agent usage is governed by repository root [`SKILL.md`](../SKILL.md);
the single authoritative project architecture (covering both current `v4.6.130` ownership
and the R2.3 evolution phasing out internal Bot in favor of external Agent + native CLI)
is maintained in [ARCHITECTURE.md](ARCHITECTURE.md);
historical Bot model design and active replay/outbox boundaries are recorded in [BOT_DESIGN.md](BOT_DESIGN.md).

## Surfaces

| Surface | Entry | Authority |
|---|---|---|
| Native CLI (Human & External Agents) | `./om` (`--version`, `--schema`, `--json`) | `src/interfaces/cli/main.py` + `src/interfaces/cli/registry.py` + `src/interfaces/cli/specs/` (`schema_registry.py` compat facade) + root `SKILL.md` |
| Deterministic Control | `./om bot handle` / `./om channel feishu` / `./om channel wechat-clawbot` | explicit slash command parser, pending-operation store, and `src/application/bot/control/` |
| Built-in Inbound & Local Optional `/prompt` | deterministic control & optional Linux Mode B `/prompt` through `./om bot handle` or `./om analysis` | Bot Control + Host store (`src/application/bot/host_store.py`) + Mode B Linux sandbox (`src/application/analysis/`); legacy `./om bot run` / `eval` and in-process `om_chat` LLM loop are retired |

The external CLI Tool Gateway (`./om tools` and `./om-agent`) has been retired.
`om agent` and `om assistant` remain compatible aliases of `om bot`. External
agents operate OM through native `./om` commands, offline `--schema`, `--json`,
and optimistic-lock preview/apply workflows; secondary confirmation is owned by
the external Agent rather than an OM approval gateway.

The internal tool registry (`src/application/agent_tool_registry.py`,
`src/application/tool_execution.py`, `src/application/agent_tools/*`, including
`project_context` and `project_files`) remains an internal application layer
currently reused by deterministic Control and several native CLI handlers
(for example `operator_ops.py` for `position-advice` and `observability_ops.py`
for `status`; planned for decoupling in [ARCHITECTURE.md](ARCHITECTURE.md#31-原生-om-cli-与内部工具耦合)).
It currently contains 45 internal tools, including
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
view evidence or PnL/cash bridges.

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

## Retired In-Process Bot & Optional Mode B `/prompt`

The legacy in-process LLM agent loop (`om_chat` Scene, `bot run`, `bot eval`,
`request_control_preview`, and `bot/host.py`, `bot/scene.py`, `bot/service.py`,
`bot/memory.py`, `bot/tools.py`, `bot/tool_discovery.py`) has been **retired**.
Current inbound text routing (`src/application/bot/control/inbound_service.py`)
handles:

1. authenticated cancellation/replacement of an active Mode B analysis run;
2. strict private direct `/prompt <question>` routed to the optional Linux + systemd
   Mode B analysis sandbox (`src/application/analysis/`, gated by `OM_ANALYSIS_ENABLED`,
   see [OM_PHASE1B_PRODUCTION_BASELINE.md](OM_PHASE1B_PRODUCTION_BASELINE.md));
3. explicit deterministic Control slash commands and pending-operation confirm/cancel;
4. otherwise fixed help text (`UNKNOWN_PRIVATE_HELP_TEXT`) in private direct chats
   or silent ignore in non-private/group chats.

Optional `/prompt` analysis has no write, confirm, cancel, apply, notification,
config-write, ledger/trade, broker-write, or service-control tools.

In the [R2.3 target direction](ARCHITECTURE.md#32-入站消息通知投递与-bot-遗留分类处置), OM further removes the
built-in assistant positioning altogether and keeps only native `./om` CLI,
notification delivery channels, and explicitly authorized business callbacks
(retiring remaining Bot-namespaced inbound code only after migrating active
dependencies and verifying production usage).

## Configuration

The retained top-level `bot` authoring example in `config.yaml` (still validated
by `config build-bot` and editable via `om bot configure` / `om bot model add|use`
while legacy live model execution and `llm-check --live` probing remain disabled):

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

`bot.models` and `bot.active_model` are compiled into `resolved/config.bot.json`
by `./om config build-bot`. `api_key_env` names an environment variable; it is
not a key value. `./om config build-bot --dry-run` validates this authoring
structure without contacting any provider or verifying credential availability.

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
```

Note: `./om bot llm-check` is a static legacy configuration/credential check
(`live_disabled=true`, `live_checked=false`); it does not contact any remote
model provider.
