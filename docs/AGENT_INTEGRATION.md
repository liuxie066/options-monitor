# Agent & Native CLI Integration

External agents, scripts, Codex, and operators use the unified native CLI `./om`
with offline `./om --version`, `./om --schema`, `./om <resource> [action] --schema`,
and `--json`. Repository root [`SKILL.md`](../SKILL.md) is the single authoritative
agent guide.

The external CLI Tool Gateway (`./om tools`, `./om-agent`, `src/interfaces/agent/`,
`scripts/install_agent_plugin.sh`, and `om-agent-spec.json`) has been retired.
`om agent` and `om assistant` remain compatible aliases of the built-in `om bot`.
Current entry and layer terminology is defined in [ARCHITECTURE.md](ARCHITECTURE.md);
channel message handling is defined in [INBOUND_CONTROL.md](INBOUND_CONTROL.md);
capability surfaces are maintained in [OM_AGENT_CAPABILITY_MAP.md](OM_AGENT_CAPABILITY_MAP.md).

Native CLI discovery and invocation examples:

- `./om --version --json`
- `./om --schema`
- `./om symbols add --schema`
- `./om accounts add --market us --account-label <label> --futu-acc-id 123456 --trd-env REAL --json`（默认预演；提交须追加 `--apply --confirm --expected-source-sha256 <before_sha256>`）
- `./om config validate --config-key us --json`

Implementation ownership:
- Native CLI dispatcher & machine schema: `src/interfaces/cli/main.py`, `src/interfaces/cli/cli_runtime.py`, `src/interfaces/cli/command_spec.py`, `src/interfaces/cli/registry.py`, `src/interfaces/cli/specs/`, and compatibility facade `src/interfaces/cli/schema_registry.py`
- Internal tool definitions & adapters (currently reused by deterministic Control and several native CLI handlers; planned for decoupling in [ARCHITECTURE.md](ARCHITECTURE.md#31-原生-om-cli-与内部工具耦合)): `src/application/agent_tools/<domain>.py`
- Internal registry & execution adapter: `src/application/agent_tool_registry.py`, `src/application/tool_execution.py`
- Internal write permission gate: `src/application/agent_tools/permissions.py`
- Response contract & runtime config helpers: `src/application/agent_tool_contracts.py`, `src/application/agent_tool_config.py`
- Runtime config initialization/account mutation helpers: `src/application/config_yaml_init.py`, `src/application/config_yaml_accounts.py`
- Runtime tick is not a separate single-account / multi-account split. The live chain is `./om run tick` -> `src.application.multi_account_tick.run_tick`; pass one account for single-account execution or multiple accounts for multi-account execution.

## Contract

Native CLI `--json` commands follow the `output_format.envelope_kind` declared in `./om <resource> [action] --schema`:

- **`om_envelope`** (for example `healthcheck`, `status`, `candidates`, `receipts read`, `symbols show`, `symbols resolve`, `accounts`): returns the standard response envelope:

```json
{
  "schema_version": "1.0",
  "tool_name": "healthcheck",
  "ok": true,
  "data": {},
  "warnings": [],
  "error": null,
  "meta": {}
}
```

- **`native_json`** (for example `symbols add|edit|rm|list`, `config validate`, `sell-put-cash`, `version`): returns the command's top-level JSON payload directly on success (for example `source_revision.before_sha256` at top level for `symbols add`). Callers must read `output_format.envelope_kind` from `--schema` instead of assuming `data.*` on every command.

Errors are normalized to stable codes such as:

- `CONFIG_ERROR`
- `INPUT_ERROR`
- `DEPENDENCY_MISSING`
- `PERMISSION_DENIED`
- `CONFIRMATION_REQUIRED`
- `INTERNAL_ERROR`

说明：
- 这些是顶层错误 envelope 的稳定代码。
- 某些底层诊断项（例如 OpenD readiness probe 的细粒度失败原因）可能会体现在 `checks[]` 中，而不是顶层错误 code 枚举中。

工具输入中声明的字符串 `minLength` / `maxLength` 在 handler 执行前校验，长度按 Unicode
码点计算，不去除空白或转换类型。可选字段仍可省略；显式空字符串只有在长度约束允许时才通过，
仅声明 `maxLength` 或声明 `minLength: 0` 不会禁止空字符串。例如 `receipt_read` 的
`account` / `deal_id` 显式为空或超过声明上限时，会在读取配置及回执来源前返回 `INPUT_ERROR`，
并在 `error.details.schema_errors` 中指出字段；省略这些筛选仍按原有范围查询。

## Project reference and run evidence tools

The canonical `project` toolset provides `project_context` (configuration/account
and resource navigation) and `project_files` (list, literal search and paged read).
These two internal tools remain excluded from the public `./om --schema` surface
(`excluded_internal_tools: ["project_context", "project_files"]`; historically
projected into the retired `om_chat` Scene); no shell, SQL, code execution, or
source-editing tool is exposed.

For `resource=project`, `list` returns only the requested directory's immediate
allowed children, with `kind=file|directory`. Directory names have no trailing
slash and can be used directly for another `list` or `search`; only files can be
read. An empty `relative_name` means the project root. Root list/search visit
`src`, `domain`, `docs`, `configs`, then allowed root Markdown
files, retaining only existing allowed resources. `configs` permits only the
existing example configuration path. Search remains recursive, case-sensitive
literal matching with the first match per file. An explicit directory confines
search to that subtree; a file path searches only that file, without listing siblings.
Each match includes up to eight lines on each side, bounded to 1800 characters and
always retaining the match, plus inclusive `context_start_line`/`context_end_line`.
Use `read` with that file and start line for further implementation context.
Long lines still start reading at the line beginning and continue by cursor. Documents remain reachable by continuation or explicit
`relative_name=docs`. List coverage describes one layer, not its descendants.
Each page has at most 40 entries; the existing 2,000-byte entries soft stop can
end it earlier with continuation. Partial search is not project-wide absence.
Project list/search cursors bind the traversal version and reject older traversal
semantics. Page revisions bind stable returned evidence, including matching file
hashes, rather than cursor signatures or timestamps. Project reads keep the default
80/max 200 lines and 9000-byte output ceiling, reserving room for Bot/Host metadata;
continuous text pages are no longer independently cut at 4000 characters. Other
resources keep their existing paging behavior. Ordinary file/directory mismatches
return `INPUT_ERROR` with `not_directory` or `is_directory` and a corrective hint;
links and excluded resources remain `PERMISSION_DENIED`. Missing resources remain
`READ_ERROR`, while no search match is a successful result with explicit coverage.

Internal Bot-only tools (`project_context` and `project_files`) are excluded from
the public `./om --schema` surface (`excluded_internal_tools: ["project_context", "project_files"]`)
and are invoked only inside the built-in Bot Host.

Roots come from trusted project/runtime resolvers; the Bot cannot supply paths
or roots. Runtime reading rejects the development `repo_default` root. Project
reading permits approved documentation/source categories; runtime reading permits
only account/market-bound candidate owner snapshots and status indexes validated
against their formal manifest. Manifest/config/dependency bytes used internally
for validation are not exposed as generic readable resources. Existing candidate,
Daily Brief and receipt tools remain the preferred structured evidence owners.

All filesystem reading is bounded and descriptor-based, without following links.
A whole UTF-8 file must fit 1 MiB before redaction and paging; a bundle/search has
an 8 MiB body budget. Directories over 10,000 entries require narrower scope.
`value.next_cursor` is signed and binds query, source identity and configured
scope; continue with the same filters and omit `start_line`. Source changes reject
continuation. Missing signing capability returns `continuation_status` rather
than an unusable cursor. `body_range` preserves source line numbering, with
character offsets into redacted text; a returned page is not full-file coverage.

Source snippets support `reference_fact` only, never current account facts.
Historical run bodies retain account/run/time/hash provenance. Host-generated
navigation and query-failure acknowledgements support exact `tool_status` claims
only; the original failed observation stays failed. Status-only answers remain
insufficient evidence, and do not complete an unfinished business investigation.
Explicit Bot account inputs are checked against the configured account set before
execution; aggregate tools without an account retain their existing defaults.

## Bot evidence projection and Wheel activation

For “Wheel 有没有正常激活？”, use the native read-only status command:

```bash
./om status --config-key us --accounts lx --view wheel_activation --json
```

`view` defaults to `summary`. The `wheel_activation` view compares the selected
accounts' runtime configuration with durable activation windows, returning the
market, account identities, monitoring gate, new-lifecycle eligibility and reason
codes. Its `freshness.as_of` is the activation read time; unavailable storage
remains `unknown`. The summary view retains scan-artifact freshness. Activation
evidence does not establish that a scan ran, candidates exist or trades occurred.

Bot `model_value_fields` explicitly selects result paths. Selected values retain
JSON structure, empty values and all rows until the complete redacted observation
is checked against the 4,000-token budget. Field count and nesting depth do not
alone make evidence incomplete. Results with upstream truncation markers or an
oversized observation still require narrowing, and cannot support complete claims.
The Host rechecks the budget after attaching evidence metadata. Filtering is an
option only where the tool actually supports it; identical retries do not repair
an output limitation.

## Claude Code / External Agents

Use the native `./om` CLI and root [`SKILL.md`](../SKILL.md). Typical pattern:

```bash
./om --version --json
./om --schema
./om version --json
./om version update --bump patch --json
./om config validate --config-key us --json
./om status --config-key us --json
./om healthcheck --config-key us --json
./om scheduler status --config-key us --account lx --json
./om sell-put-cash --config-key us --account lx --json
./om candidates rank-explain --account lx --mode put --top-n 5 --json
./om option-performance report --config-key us --account lx --period mtd --json
./om option-positions list --config-key us --account lx --status open --json
./om close-advice read --config-key us --option-type put --side short --json
PORTFOLIO_SERVICE_URL=http://127.0.0.1:8765 ./om portfolio assignment-scenario --accounts lx sy --json
```

`portfolio_query`、`portfolio_pnl_bridge`、`portfolio_cash_bridge` 已退役，旧名调用返回未知工具。组合账户、持仓和现金的快捷查询由上层 Agent 在对应实例使用已安装的 Mino 分别读取：先查 `mino account list`，按 `mino holding --help`、`mino cash balance --help` 和对应 `--schema` 选择参数，再用 `--json` 取得结构化结果。OM 不转发调用，不保证旧证据字段或收益桥等价。

PM 插件仅保留出金预留/核对的 cash-flows GET，以及非富途估值的只读 valuation-evidence POST；目标仍限 loopback origin。非法范围在客户端或应用层调用前拒绝；应用层映射为 `PortfolioEvidenceReadError(code=CONFIG_ERROR)`。

`portfolio_assignment_scenario` 必填 `accounts`，可选 `scenario`：`short_put` 仅指派全部未平 short Put，
`short_call` 仅指派全部未平 short Call，`all_short`（默认）指派全部未平 short Put/Call。它按账户所选券商取得股票、现金
（富途经 OpenD，含 MMF；长桥走独立适配器），现价来自所选行情能力，余额及报价估值共用同次 OM 市场汇率观测；仅当
`portfolio.holdings.enabled=true` 时补充 PM Holdings 中明确为非富途来源的资产，
排除 PM 的富途副本及同账户已直接读取的长桥镜像。OM canonical SQLite `position_lots` 提供
open short put/call。输出固定为 CNY 资金覆盖，Long Option 不进入输入或输出。费用复用统一股票费用计算器；
缺少指派费用规则时净现金与净分布保持 `null/partial`。该工具不写 assignment、
持仓、报告或通知状态。Holdings 关闭时不读取 PM；开启时 PM 只提供非富途资产，
并要求 `holdings_scope=non_futu` 回显及完整、可分类的来源清单，不保存券商批准名单。
来源缺失、不一致或无法分类时拒绝该 PM 补充，保留已核验的直接券商基线并标 partial。
PM 补充现金不计入直接券商期权资金覆盖。缺少同账户、同券商完整基线时，不把起始/终局资产当作零；
长桥现金估值、费用及身份限制见[情景设计](PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md#券商与-pm-可选能力扩展2026-11-01)。

Cash-Secured Put (CSP) 现金余量的标准原生命令是 `./om sell-put-cash --config-key us --account <account> --json`。它包装
`src.application.cash_headroom_query` 里的 `query_sell_put_cash(...)`，用于返回账户现金、
CSP 担保占用和剩余可用现金，并支持按账户和币种折算到 CNY。在 `--schema` 中其副作用分类为
`read_with_local_cache`（默认 `write_cache=True`，可能访问 OpenD、创建 `out_dir` 并刷新
`output_shared/state/exchange_rates_cache.json` 等本地缓存，但不修改期权账本或配置）；若用户仅授权严格零落盘诊断，不要将其当作无写盘入口。

## Kimi Code

Use the same native `./om` CLI contract and root [`SKILL.md`](../SKILL.md). Kimi Code only needs a local command invocation and JSON parsing.

## Codex

Use the same native `./om` CLI contract as Claude Code. For first-pass troubleshooting, prefer:

```bash
./om status --config-key us --json
./om healthcheck --config-key us --json
```

For MacBook-side Codex diagnosis of online quality or candidate-scan behavior,
use the independent Research side lane instead of
calling an online AI provider:

```bash
./om research collect --config-key us --scope full --output both --no-write-outputs
./om research archive inventory --remote prod
./om research archive pull --remote prod --ssh-target <host>
./om research archive verify --remote prod
```

Research remains an offline evidence side lane. `collect` can render a redacted
handoff; archive inventory, pull, and verify preserve remote run evidence for local
inspection. This workflow must not call online AI providers, mutate runtime config,
write trade state, or send notifications. Archive pull is a dry run unless
`--write` is supplied.

Archive verify reports current local structure without rewriting the source-bound
`inventory.latest.json` saved by `pull --write`. It does not refresh source evidence
or authorize cleanup. Missing evidence requires another `pull --write` from the
intended SSH source; pruning still rechecks current source identity and both copies.

## Inbound Remote Messages

Human-facing names are `om bot`, `om channel feishu`, and `om channel wechat-clawbot`. Legacy `assistant` / `inbound` aliases remain compatible; internal configuration keys are unchanged.

Use `./om bot handle` when a remote messaging gateway needs to send user text into OM:

```bash
./om bot handle --text '/positions sy' --sender ou_xxx --channel feishu --message-id msg_xxx
```

This is a controlled Inbound message entrypoint, not a shell bridge. It performs sender allowlist checks, message
idempotency, and SQLite audit. Explicit slash commands and pending-operation replies
enter deterministic Control; strict private direct `/prompt <question>` enters the
optional Linux + systemd Mode B analysis sandbox (`src/application/analysis/`,
see [OM_PHASE1B_PRODUCTION_BASELINE.md](OM_PHASE1B_PRODUCTION_BASELINE.md)); other
private text returns fixed help text (`UNKNOWN_PRIVATE_HELP_TEXT`) and non-private
text is silently ignored. The legacy in-process `om_chat` LLM loop and
`request_control_preview` meta-tool have been retired.
`portfolio_management.enabled` gates only the two retained PM read operations;
no extra Bot toolset switch exists. Optional `/prompt` analysis cannot confirm,
cancel, apply, or receive direct notification, config-write, ledger/trade,
broker-write, service-control, or upgrade tools. For the R2.3 target direction
to phase out internal Bot while keeping notification channels and authorized
business callbacks, see [ARCHITECTURE.md](ARCHITECTURE.md#32-入站消息通知投递与-bot-遗留分类处置).

The Host store (`src/application/bot/host_store.py`) persists durable runs,
cancellation state, durable run events, and an idempotent reply outbox.
These are Host governance mechanisms, not additional business-routing layers.

Remote channels require:

```bash
OM_FEISHU_BOT_USER_OPEN_ID='ou_xxx'
OM_FEISHU_BOT_ALLOWED_OPEN_IDS='ou_xxx'
```

The remote capability surface is intentionally smaller than the full native
CLI surface. Inspect it with `./om bot capabilities --format json`
and keep boundary decisions in [OM_AGENT_CAPABILITY_MAP.md](OM_AGENT_CAPABILITY_MAP.md).
Do not connect Feishu, WeChat, or Hermes to arbitrary shell execution. Gateways
should call only `./om bot handle`. See [INBOUND_CONTROL.md](INBOUND_CONTROL.md).

For Feishu event JSON specifically, use the thin adapter:

```bash
OM_FEISHU_BOT_ALLOWED_OPEN_IDS='ou_xxx' \
./om channel feishu event --input-file feishu_event.json --format text
```

It extracts `im.message.receive_v1` text fields and then delegates to the same Inbound control path.

For the full Feishu loop, run the long-connection service:

```bash
./om channel feishu serve --check
./om channel feishu serve --config-key us --config-path /var/lib/options-monitor/config.us.json --lock-path /var/lib/options-monitor/locks/feishu-ws.lock
```

The long-connection client receives Feishu events through the authenticated SDK connection, delegates text messages to Inbound control, and replies through the Feishu message reply API. Successful Bot replies and deterministic replies that contain rich Markdown are rendered as display-only Feishu Card JSON 2.0 Markdown so tables remain readable; short plain Control replies and errors stay as text. The reply outbox persists the final transport envelope before delivery, retries that exact envelope with a stable UUID, and remains compatible with legacy text rows. New envelopes also retain a top-level flattened `text` copy so a code rollback can drain pending rows through the legacy sender. A confirmed permanent card rejection may use the envelope's flattened text fallback; ambiguous or transient failures retry the original card.

Sender authorization refreshes process-owned ACL keys from the process environment; an unreadable ordinary `OM_ENV_FILE` does not block those keys. The ordinary env file is bound for refresh only when it supplied an ACL key while settings were built; a bound file becoming unreadable still blocks authorization. An explicitly selected credential env file is still reread on every authorization check, and a read or parse failure continues to block authorization.

Scheduled Daily Brief delivery independently uses a frozen Card JSON 2.0
envelope derived from its canonical decision view. A post fallback is allowed
only for a definite permanent Card rejection with no earlier transient or
ambiguous attempt; it uses a distinct fallback UUID. Provider business
rejections are definite failures, while timeouts and other ambiguous outcomes
remain unresolved and cannot advance the Daily Brief delivery pointer.

When `inbound.feishu_ws.ack_reaction` is configured, an independent bounded ACK lane adds the Reaction after the allowlisted text event has entered the business queue; the Reaction is best-effort and does not mean that Control, Bot, a tool, or the final reply has completed. Unauthorized senders remain silent, and ACK failures or drops do not block business processing. Render it as a long-running service with `./om service render --include-feishu-ws ...`; no public callback URL or reverse proxy is required.

`openclaw_readiness` has been retired. Use `healthcheck` for environment readiness and
`runtime_status` for existing runtime artifacts.

## Service Deployment

Treat `./om` as the unified CLI for both operators and external agents.

Recommended environment:

- keep repo-local `config.us.json` / `config.hk.json` as generated runtime snapshots
- complete first-time initialization with `./om setup init` interactively, or supply `--account-label`, `--market`, matching `--us-symbol` / `--hk-symbol`, and each symbol's `--symbol-strategy` with required CSP/CC strike bounds to `./om config init`
- use explicit `--config-path` / `--config-yaml` input only when you intentionally want to override the default repo-local config
- use `$RUNTIME/service.profile.json` from `./om service render` when production paths are not repo-local
- keep portfolio-management API on the same host and loopback; enable its `portfolio-management-api.service` explicitly

Recommended first commands:

```bash
./om healthcheck --config-key us --json
./om status --config-key us --json
```

Use `./om status --json` when you only want to inspect existing runtime files. It does not run a pipeline, send
notifications, or write state. It summarizes:

- `output_shared/state/last_run.json`
- `output_accounts/<account>/state/last_run.json`
- the latest `output_runs/<run_id>` pointer when available
- historical or explicit manual-stage compatibility notification artifacts and their `compatibility_only` authority
- freshness and per-account summary fields

普通 scan / Tick 不再生成 `symbols_alerts.txt`、`symbols_changes.txt` 或
`symbols_notification.txt`，其通知正文权威是持久化 Daily Brief。`./om status --json`
仍可诊断历史文件或显式 `--stage-only alert|notify` 生成的兼容 artifact；它们不能证明
当前运行生成了 Daily Brief，更不能作为通知已投递的证据。

If the production layout uses non-default paths, pass them explicitly:

```bash
./om status --profile-path /var/lib/options-monitor/service.profile.json --json
```

Default service safety posture:

- Prefer `./om healthcheck --json` or `./om status --json` before any runtime command.
- Do not run `./om run tick` or notification send commands unless the user explicitly asks for a live run.
- 先看 `./om <resource> [action] --schema` 中每个命令的 `side_effects`、`optimistic_lock`、`apply_flags` 和 `readback_commands`。
- 二次确认责任交给上层 Agent；OM 只输出客观元数据、预演结果与乐观锁（配置写入用 `--expected-source-sha256`）。
- `./om accounts add|edit|remove` 默认预演（不支持 `--dry-run`）；确认影响后按 `--schema` 声明追加 `--apply --confirm --expected-source-sha256 <before_sha256>`。

## `--schema` 的行为说明

`./om --schema` 与 `./om <resource> [action] --schema` 严格离线运行，不读取本地 `.env` 或用户运行记录，输出原生命令契约与 `side_effects` 元数据。`legacy_compat_entries` 为空，`excluded_internal_tools` 明确列出仅限内置 Bot 私有的 `project_context` 与 `project_files`。

## 内部工具注册与写门禁边界

`src/application/tool_execution.py`、`src/application/agent_tool_registry.py` 与 `src/application/agent_tools/*` 已不再作为外部 CLI Tool Gateway 暴露，目前作为内部模块仍被确定性 Control 与部分原生 CLI 处理器复用（目标解耦路线见 [ARCHITECTURE.md](ARCHITECTURE.md#31-原生-om-cli-与内部工具耦合)）。内部写门禁仍由 `src/application/agent_tools/permissions.py` 与 `OM_AGENT_ENABLE_WRITE_TOOLS` 守护。

OpenClaw cron/readiness/profile workflows are retired from the public contract.
