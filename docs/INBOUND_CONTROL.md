# Inbound Control

`./om bot handle` is the common application entry for local, Feishu, and
WeChat messages in the current baseline (`v4.6.130`, `main@13a2ad23c`).
The legacy in-process `om_chat` LLM loop and `request_control_preview` meta-tool
have been retired; current routing handles:

```text
1) authenticated cancel/replace of an active Mode B analysis run
2) strict private direct `/prompt <question>` -> optional Linux Mode B sandbox (src/application/analysis/)
3) explicit slash commands & pending-operation confirm/cancel -> deterministic Control
4) other text -> fixed private help text or non-private silent ignore
```

For the R2.3 target direction (retiring internal Bot positioning while
retaining notification channels and explicitly authorized business callbacks
after production usage verification), see [ARCHITECTURE.md](ARCHITECTURE.md#32-入站消息通知投递与-bot-遗留分类处置).

## Control Boundary

Control owns:

- sender allowlist and message-id idempotency;
- slash commands and unambiguous pending-operation replies;
- deterministic read command payloads;
- write previews, confirm/cancel, apply, and readback receipts;
- `control_json` audit records and operation timelines.

Every delivery checks the current sender allowlist before consuming an audited
response, including duplicates and expired deliveries. A denied duplicate records
the current denial without replaying or replacing the original response; an
authorized retry continues to reuse that response without rerunning the command.

Control does not infer business intent from free text, select tools for natural
language questions, or synthesize analytical conclusions.

Read commands execute canonical tools from `agent_tool_registry`. Write-capable
commands use:

```text
explicit command
-> preview receipt
-> pending operation
-> explicit confirmation
-> apply path
-> readback receipt
```

No model can enter the apply path.

Manual-trade labeled integer fields accept whole numeric values such as `1` and
`1.0` without rounding. Fractional values return `INPUT_ERROR` before a trade
preview or pending operation is created; correct the value in a new message.

Confirmed `/monitor-run` operations use the guarded `tick-cron` wrapper. When
its return code is 0 and its entire stdout, after stripping surrounding whitespace,
is `SKIP_LOCKED`, Control records terminal `skipped` with reason `tick_cron_locked`.
This attempt did not start a tick and has no `applied_at`. The response and operation
timeline use `ok=True` for successful request handling; that flag is not evidence
of tick execution or notification delivery. The receipt explicitly reports the
occupied market lock and skipped attempt. Other successful output and nonzero
exit codes retain their normal success/failure handling. Skipped operations are
not retried automatically: repeated confirmation cannot run them again, and a
later attempt requires a new preview and confirmation.

When one expiry notice contains multiple contracts, `/record-expiry` creates one
pending operation per contract. Confirm the whole notice with the plain reply
`确认` (the conversation resolves its unique `command_id`), use
`/confirm trade <command_id>` as an explicit fallback, or confirm individual
contracts with `/confirm trade <operation_id>`.
Cancel individual contracts with `/cancel trade <operation_id>`. When multiple
contracts remain pending, `取消记录` (or `取消` with only the trade family pending)
lists the child IDs for selection.

If confirmation loses its receipt after a possible ledger commit, the operation
remains unverified. Confirm the original operation ID to check its signed request
against effective ledger evidence; this recovery never repeats the write. A close
or legacy expiry without a stable operation identity remains unverified. Ordinary
completed single-operation confirmations retain their existing rejection behavior.
Batch retries inspect every child, including expired or cancelled children; an
unfinished child prevents whole-batch success. `applied_count` counts children
completed or recovered by this call, while `already_applied_count` counts earlier
completions whose ledger evidence was checked again.

## Bot & Optional `/prompt` Boundary

`bot.enabled` is the single activation switch for new inbound Control commands and
optional private `/prompt` analysis.
Authenticated cancellation of an already admitted Feishu analysis remains available
so disabling Bot does not strand active work; replacement work still requires Bot enabled.
The canonical registry and read-only Control retain `portfolio_assignment_scenario`
and `portfolio_greeks_stress`. `portfolio_query`, `portfolio_pnl_bridge` and
`portfolio_cash_bridge` are retired and rejected. `portfolio_management.enabled`
only gates the two remaining PM reads; it does not enable a historical model
Scene or trade-triggered refresh writes. See the
[capability boundary](OM_AGENT_CAPABILITY_MAP.md#surfaces).

The legacy in-process `om_chat` LLM agent loop (`Bot Service -> Host -> om_chat Agent -> request_control_preview`)
has been retired; see [BOT_DESIGN.md](BOT_DESIGN.md) for the historical design archive.
Current inbound routing preserves:

- `bot.read_markets` / Bot config generation replay isolation (`src/application/bot/config_scope.py`), where controlled rebuilds of `resolved/config.bot.json` rotate generation and reject stale replay/outbox reuse;
- strict private direct `/prompt <question>` routed to the optional Linux + systemd Mode B sandbox (`src/application/analysis/`, gated by `OM_ANALYSIS_ENABLED`, see [OM_PHASE1B_PRODUCTION_BASELINE.md](OM_PHASE1B_PRODUCTION_BASELINE.md)), which has no write, confirm, cancel, or apply tools;
- fixed help text (`UNKNOWN_PRIVATE_HELP_TEXT`) for unrecognized private direct text and silent ignore for non-private/group free-form text;
- deterministic Control slash commands and pending-operation confirm/cancel backed by `InboundOperationStore` and `InboundAuditStore` (with current operation store remaining sole authority for confirmation and cancellation).

## Reply Contract

Channel adapters render the returned `BotTurnResult.response_text`.

- Control replies may include deterministic results, preview requests, or
  permission errors.
- `/prompt` replies contain the Mode B sandbox result, transition notice (when analysis is disabled), or an explicit runtime/data failure.
- Unrecognized private free-form text returns fixed help text; unauthorized-sender and non-private behavior remains channel-policy dependent.

Channel adapters must not import command parsers, tool implementations, or
Bot internals directly.

## Configuration

Use the retained top-level `bot` authoring example in the
[capability map](OM_AGENT_CAPABILITY_MAP.md#configuration).

`om bot configure` changes `bot.enabled`. The default is false. Disabling Bot
stops new inbound Control processing and optional `/prompt` admission; local configuration, status,
and diagnostic commands remain available. Saving configuration does not start a service.

`bot.models` and `bot.active_model` remain supported in `config.yaml` and are compiled into
`resolved/config.bot.json` by `config build-bot` (legacy live model execution and `llm-check --live` probing are disabled).
Planner flags, task profiles, per-business Scene allowlists, and
`assistant.agent_loop` are not supported runtime controls.

## Diagnostics

```bash
./om bot commands --format text
./om bot capabilities
./om bot llm-check
./om bot timeline --limit 10 --json
```

`operation_timeline` 的 `statuses` 为字符串列表；非空规范化列表与 `operation_id` 及认证会话范围同时过滤。省略、空列表或仅含空白项时，精确 ID 查询不限制状态，无非空 ID 的查询使用既有生命周期默认状态。历史 audit-only 证据仍按原规则重建。

Bot Host persists real sessions, runs, and model/tool events. Control audit
rows must not be repackaged as synthetic Agent plans, evidence bundles, or
verifier traces.

Durable Host diagnostics are available through:

```bash
./om bot runs --host-db <audit-db>
./om bot events --host-db <audit-db> --run-id <run-id>
./om bot cancel --host-db <audit-db> --run-id <run-id>
./om bot replies --host-db <audit-db>
```

`cancel` above cancels an active analysis run. It is distinct from cancelling a
pending deterministic Control operation. Channel replies use the Host outbox so
temporary delivery failure is retryable and the same delivery key is not sent
twice.

Feishu WebSocket worker 在启动及空闲期间恢复到期回复，自主恢复每秒最多处理一条，
沿用 Host outbox 的 backoff、delivery lease、24 小时 capability TTL 与冻结正文/UUID。
`--no-reply` 和缺少 app 凭据均阻止旧回复领取；不需要新入站消息触发恢复。
只有整数 `code=0` 且 `data.message_id` 为非空字符串才确认送达并清除 payload；
缺失或模糊回执保留原回复与发送身份，不使用 client UUID 代替 provider 回执。
worker 停止后不再启动恢复或处理排队事件；已经进入处理/transport 的调用按现有结果结算，
停止无法撤回已发请求。过期 lease 回收的回复也必须通过 capability TTL。

Feishu 官方回复接口的 UUID 去重承诺为一小时，24 小时 capability TTL 不能代替该保证。
Host 保存 `replay_until`：明确拒绝后的尝试可建立新窗口；网络/5xx/模糊回执、失效发送
lease 表示可能已有外部效果，原窗口不得延长，后续明确拒绝也不能抹掉较早的未知事实。
未知回复在窗口截止（含截止时刻）、缺失可证明窗口或 capability 到期后进入
`delivery_unknown`，保留正文与 UUID，不自动领取、清空或盲重发。
升级前已有尝试但没有窗口的记录同样保留为未知；首次尚未尝试的 pending 不受该迁移限制。
用 `./om bot replies --host-db <audit-db>` 查看 `delivery_unknown` 与
`last_error=delivery_outcome_unknown`，人工核对 provider 的实际消息后再决定后续操作；
本次没有新增强制重发或人工结算命令。

Feishu 结算必须匹配 claim 的 `attempt_count`；旧 sender 或缺失 attempt 的旧调用不能改变
新领取的状态。回复 POST 每次只尝试一次，由 outbox 持久结算与调度负责重试；实际 POST 前
（包括等待 token 后）再次检查冻结窗口。已选择的 text fallback 在发送前持久化，后续重试
只使用原 fallback UUID/正文；较早 card 结果未知时不另建 fallback 发送身份。

## Non-Goals

Do not add:

- hardcoded business-question routing;
- task-specific answer templates;
- a second tool registry;
- ordinary LLM fallback without tools;
- natural-language writes.

### 已入账成交的策略归属

`trade_attribution_read` 只读所选市场配置账户内的成交归属；
`option_positions_read.events` 提供独立的本地交易事件证据，`assignment`
事件不等于券商确认。通过确定性 Control 斜杠命令显式提交归属预览与确认（原自然语言 `request_control_preview` 已随 `om_chat` 退役；外部 Agent 也可使用原生 `./om option-positions attribution` 与 `attribution-batch`）：

```text
/attribute lx <execution_key> ordinary
/attribute lx <execution_key> wheel <wheel_branch_id>
/attribute lx <execution_key> wheel <branch_id_1>,<branch_id_2>,<branch_id_3>
/confirm attribution <operation_id>
/cancel attribution <operation_id>
```

`wheel` 的逗号列表按每张合约列一个完整分支 ID：上例把同一笔 3 张成交分别分给三个分支。
部分平仓或待确认指派不会自动释放这三个分支的占用。
已退役的 `combo` 归属写命令不再接受新指令；历史已入账组合记录保持只读可查。

`execution_key` 使用查询返回的规范成交身份，不是 broker 原始订单编号。`/pending` 只列当前对话的预览。
确认要求同一已鉴权渠道、sender、非空 conversation、当前写权限和签名，并重新检查账本资源与账户映射。
模型没有 confirm/apply 权限；归属操作不下单、不重复记经济成交、不重发原成交回执。
普通单腿确认不依赖 provider 容量；Wheel 依赖当前完整竞争证据和新鲜容量。
预览后实质变化需重新预览，重复确认按既有事实读回；取消已认领的操作不撤销账本。

## Concurrent message execution and unknown outcomes

Within one inbound audit SQLite database, the normalized `(channel, message_id)`
obtains one durable execution claim before Control, Bot, or analysis cancellation
runs. A concurrent authorized duplicate receives the stored completed result or a
non-success observation; it never acquires a second execution right. Requests
without a message ID retain independent local invocation semantics. Every replay
still checks the current sender allowlist and trusted conversation/config scope.

`INBOUND_PROCESSING` (`status=processing`, `ok=false`) means the original request
is still within its observation budget. `INBOUND_INCOMPLETE` (`status=incomplete`,
`ok=false`) means its business outcome is not confirmed. Both remain visible in
JSON/text CLI output with a nonzero exit code. The shared Feishu/WeChat reply
decider does not enqueue these observations into the stable final-result outbox
identity; completed known business failures still follow normal reply rules.

The budget remains 180 seconds from the original received monotonic time,
including database waits. Observation expiry is not a takeover lease: an expired
processing claim is displayed as incomplete without mutation, and only its owner
may still save a late final result. Interrupted or unsaved results cannot be
reset, reclaimed, or automatically executed again. A failed final-result save
must not be reported as business success. Existing completed audit rows remain
completed after schema extension; unprovable legacy scope still blocks replay.

For an incomplete result, use its command ID to inspect existing operation
history, the relevant tool's readback, and any delivery receipt. Do not assume
that an external effect failed or replay it with a new ID while the outcome is
unknown. Only an operator who has established that no effect occurred, or has
explicitly resolved the effect, may decide on a new request. This local claim does
not guarantee provider exactly-once delivery or repair historical state.

Analysis cancellation retains its original preflight target binding and completed
message guard. Only the current service claim owner can pass its private identity
proof into that same cancellation transaction; the proof never becomes a public
message field or provider key. Queue redelivery reuses the original preflight
target and cannot cancel a later run or start replacement analysis again.
