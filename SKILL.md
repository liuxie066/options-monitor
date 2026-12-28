---
name: options-monitor
description: |
  通过本地或已授权 SSH 上的原生 Options Monitor (`./om`) CLI 查询状态、简报、持仓与候选取证、排障 Wheel 与通知、按配置源哈希预演并提交自选/账户/策略变更，以及执行明确授权的受控升级与回滚。
---

# 使用 Options Monitor (`./om`)

你代表一位用户操作 Options Monitor（OM）。先确定目标实例、配置与账户，再按需读取该实例的离线 `--version` 与 `--schema`。本文示例中的路径、账户（如 `lx`）、标的（如 `NVDA`、`TSLA`）、日期与 `run-id` 均须替换为目标实例的真实值。

## 选对实例、离线版本与按需自描述

在目标实例所在目录运行 `./om`，或通过已授权的 SSH 在远端安装目录运行同一命令。目标不明、权限不足或连接失败时立即停止，不得静默切换到本机、另一实例或默认账户。

```bash
./om --version
./om --version --json
./om --schema
./om symbols --schema
./om symbols add --schema
```

- **区分离线版本与联网检查**：`./om --version` 与 `./om --version --json` 严格离线读取当前目录 `VERSION`，不联网、不读取本地 `.env`；`./om version` 会查询远端发布标签，不能当作离线版本读取。
- **按需自描述**：先用 `./om --schema` 查资源列表，再用 `./om <resource> --schema` 或 `./om <resource> <action> --schema` 查精确参数、副作用模式（`side_effects`）、乐观锁与回读命令；不要靠记忆猜参数。
- **全局隔离参数**：`--json` 强制单份 JSON stdout 输出；`--no-local-env-file` 跳过自动加载本地 `.env/options-monitor.env`（**不会清除进程已存在的环境变量或显式 `--env-file`**）；`--runtime-root` 显式绑定运行目录；配置路径通过 `--config-yaml` / `--config-path` / `--config` 指定。

## 授权 SSH 执行范式

仅在用户明确授权的 SSH 主机上调用目标现有 `./om`，由本地 Agent 解释返回的 JSON；不新增接口、不复制数据库回本机、不自动接受新主机密钥或遇错切换主机。不要把自然语言直接拼入远端 shell 命令。

<!-- agent-ssh-example:start -->
```bash
ssh_rc=0
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes om-authorized-target \
  'cd /opt/options-monitor && ./om --no-local-env-file --runtime-root /var/lib/options-monitor config validate --config-path /var/lib/options-monitor/config.us.json --json' \
  > response.json 2> response.stderr || ssh_rc=$?
printf '%s\n' "$ssh_rc" > response.exit
```
<!-- agent-ssh-example:end -->

- **退出码与输出污染判据**：`255` 为 SSH/传输失败（不能证明远端未执行）；`2` 为命令或参数错误，须检查独立 `stderr` 与 JSON `error.code`；无论退出码为何，stdout 出现非 JSON、banner、截断或拼接多段 JSON 一律拒收，不得从 `stderr` 拼凑成功结论。
- **写操作断线恢复**：写命令发生 `255` 断线或输出污染时，执行结果未知。禁止盲目重试；必须先在同一目标实例与同一配置/路径执行对应的公开只读回读命令核实实际变更，再决定是否向用户汇报并重新预演：
  - 自选标的变更：回读同一 `--config-yaml` 的 `./om --no-local-env-file symbols list --market <market> --config-yaml <config_yaml> --json` 与 `symbols show <symbol> --config-yaml <config_yaml> --json`；
  - 账户映射变更：回读 `./om --no-local-env-file accounts list --config-yaml <config_yaml> --json`；
  - 版本/升级/回滚：核对 `./om --version --json`、`./om update verify ...` 与 `./om service status --profile-path ...`；
  - 交易/监控/定时投递回执：仅此类业务回执才使用绑定同一实例的 `./om --no-local-env-file --runtime-root <runtime-root> receipts read --type <trade|monitor|scheduled> --json`（`receipts read` 不记录 YAML 配置、账户、版本或升级写入事务）。

## 单用户受信代理边界与什么时候要问用户

受信任的 Agent 默认继承用户的业务范围。**二次确认责任交给 Agent**，OM 不另设审批中心，只输出客观的副作用元数据、预演差异与乐观锁。业务访问不授予改代码、直改 SQLite、提权或任意宿主机运维权限。

- **意图明确即可办**：只读查询、健康检查、排障取证、决策简报、持仓与收益查询、候选评估/滚仓查询、配置校验与预演（默认不写配置或账本；注意 `sell-put-cash` 为 `read_with_local_cache`，可能访问 OpenD 并刷新本地汇率/现金缓存，不适合严格零落盘诊断）。
- **先展示影响，等用户确认再提交**：新增/修改/删除自选标的、修改账户映射或策略配置、Wheel 意图/分支/挂钩/激活变更、提现预留修正、手动更新 `VERSION`、执行受控升级或回滚。须先展示目标实例、配置/账户范围、前后值与连锁影响，获明确确认后才提交；配置或状态漂移后必须重新预演并重新确认。
- **把用户确认和程序参数分开**：`--apply`、`--confirm`、`--expected-source-sha256`、`--expected-hash`、`--operation-id`、`--recommendation-digest` 等防误写与乐观锁参数不能代替用户确认，也不得拆单绕过确认。

## 原生命令索引

所有机器能力统一通过 `./om <resource> [action] [flags] --json` 调用，具体参数以 `--schema` 为准。独立投资组合总览、全账户持仓与现金明细由 Agent 在对应实例直接调用 Mino CLI 办理（OM 侧旧 `portfolio_query` / `portfolio_pnl_bridge` / `portfolio_cash_bridge` 已退役）。

| 资源 | 常用动作 | 用途与边界 |
| --- | --- | --- |
| `healthcheck` / `doctor` | 单命令 | 检查配置、环境与依赖就绪度；可能触达券商/OpenD，须先明确诊断范围 |
| `status` / `runs` / `logs` | 单命令 | 查看运行状态、历史运行列表与有界尾部日志 |
| `incidents` | `list` | 严格零写盘只读拉取去重脱敏的后台运行时与对账故障事件（支持 `--since` 增量游标与 `--limit` 分页） |
| `scan` | 单命令 | 执行机会扫描并物化本地报告（非纯只读，不自动发通知） |
| `sell-put-cash` | 单命令 | 查询账户 CSP 现金担保与余量（`side_effects=read_with_local_cache`：可能访问 OpenD 并创建输出目录/刷新本地汇率与现金缓存，不改期权账本；Agent 应按目标显式传 `--account`） |
| `version` | 直接调用 / `update` | 直接调用联网查最新标签；`update` 预演/更新本地 `VERSION` |
| `scheduler` | 直接调用 / `status` `tasks` | 查看调度状态与任务清单；直接启动调度须明确运维授权 |
| `symbols` | `list` `resolve` `show` `add` `edit` `rm` | 查询、解析并按配置源哈希事务维护 `config.yaml` 监控标的 |
| `candidates` | `query` `rank-explain` `filter-explain` | 按需查期权卖出候选，或读取封存排序/过滤证据 |
| `receipts` | `read` | 只读查询交易、监控与定时投递回执（不记录 YAML 配置、账户、版本或升级写入事务） |
| `withdrawals` | `correct` | 预演并修正提现预留记录 |
| `portfolio` | `context` `assignment-scenario` `risk-grid` | 读取资金/持仓上下文、指派情景与 2D Greeks 压力网格 |
| `daily-brief` | `latest` `day` | 读取已持久化每日决策简报（含 `latest_attempt`） |
| `decision-history` | `read` `import` | 读取或导入历史决策记录 |
| `notify` | `preview` `perception` | 只读预览简报正文，或读取通知感知审计证据 |
| `close-advice` | `read` `configure` | 读取封存平仓建议，或配置开关 |
| `position-advice` | `read` `evaluate` `roll-down` `roll-up` | 读取最近建议、主动评估、CSP 下移与 CC 上滚查询 |
| `option-positions` | `list` `events` `history` `inspect` `assigned-stock` `attribution` `attribution-batch` | 读取期权账本持仓、事件分页、指派正股与策略归属，或预演并确认联锁冲突批量归属（默认零写盘预演，提交须 `--apply --confirm/--yes` 与乐观锁哈希） |
| `option-performance` | `report` | 查询期权已终结收益（`terminated`）、期间净现金流（`cashflow`）、开仓批次绩效（`opening_cohort`，显式 v5 双时间窗口）或综合绩效（`evaluation`） |
| `wheel` | `end` `branch` `intent` `linkage` `activation` | 管理 Wheel 生命周期与分支激活状态 |
| `accounts` | `list` `add` `edit` `remove` | 查看或维护账户映射（写操作须预演与确认） |
| `config` | `validate` `build` `build-bot` `init` `explain` `get` `symbol set` `holdings set` `migrate-switches` | 校验、构建、解释与受控更新配置 |
| `channel` / `holdings` | `configure` | 配置通知通道或全局 Holdings 可选补充来源 |
| `quality` | `status` | 本地只读质量与数据完整性检查 |
| `bot` | `timeline` `configure` `model add` `model use` | 查看操作时间线，或配置内置 Bot 与模型 |
| `run` | `tick` `tick-cron` | 手动触发扫描 Tick（非只读，须明确授权） |

## 读结果与证据纪律

1. 先按 `./om <resource> [action] --schema` 的 `output_format.envelope_kind` 区分返回形态：`om_envelope`（如 `symbols show`、`candidates`、`receipts`）返回 `{ok, data, warnings, error, meta}`；`native_json`（如 `symbols add|edit|rm|list`、`config validate`、`sell-put-cash`）成功时直接输出顶层 JSON 对象，不要一律假设存在 `data.*` 包装。同时核验退出码、stdout 单一 JSON 的 `ok` / `status`、`coverage`、`freshness`、`warnings` 与 `error.code`；退出码 `0` 或 `ok=true` 不代表证据完整。
2. 遇到 `partial` 只陈述有证据支撑的部分并说明缺口；遇到 `unavailable`、`stale` 或 `error` 不得补零、不凭记忆或旧回答补全数据。
3. 历史排障只引用封存运行证据，不用当前配置或当前持仓倒推历史轮次。

## 期权绩效口径选择与披露

调用 `./om option-performance report` 时必须显式选择 `--basis`，四种口径不得相加、不得相互替代：

| 用户问题 | 默认调用口径 |
| --- | --- |
| 这个月收益多少 / 今年期权赚了多少 | `--basis terminated`（已终结收益） |
| 这个月现金流多少 | `--basis cashflow`（期间净现金流） |
| 这个月新开的仓收了多少权利金 / 某月开的仓现在表现如何 / 修改筛选条件后效果如何 | `--basis opening_cohort --contract-version v5`（或显式 `--opening-start` / `--opening-end` / `--observation-date`） |
| Wheel 整体赚了多少 / 加上接股亏损还赚钱吗 | `--basis evaluation`（综合绩效） |

- **v5 双时间窗口**：`opening_cohort` v5 用 `opening_start..opening_end`（或 `--contract-version v5` 配合 `--month`/`--year`/`--period` 快捷方式）决定开仓批次，用 `observation_date` 决定观察截止日（`Asia/Shanghai`，默认最新可用账本日期）；旧请求不传 `contract_version=v5` 且不传 `opening_start`/`opening_end` 时保持 `option_performance.report.v4`。
- **必披露项**：每次输出绩效结论至少标明：统计口径与实际纳入账户清单、筛选区间与观察截止日期、收益/现金金额及原币/人民币状态、批次完成率与证据缺口、以及是否包含接股后的股票损益（`terminated`/`cashflow`/`opening_cohort` 均不含正股与股息，仅 `evaluation` 纳入）。
- **分批次比较纪律**：比较不同策略或不同开仓批次时，必须同时披露样本量（开仓批次数/合约张数）、观察时长与完成率；成熟程度明显不同的批次不得直接下优劣结论。

## 典型排障：解释某轮 Wheel CC 为什么没有候选

先固定 `account`、`run_id`、`symbol` 与 `function`，再按 `wheel_branch_id` 逐分支解释；不要用当前激活状态反推历史原因：

```bash
./om --no-local-env-file --runtime-root /authorized/runtime \
  candidates filter-explain --account lx --run-id synthetic --symbol NVDA --function wheel_call --limit 40 --json
```

- 逐页读取 `pagination` / `next_cursor`，核对 `source_run_id`、`scope.account/run_id/symbol/function` 以及每条事件的 `account/run_id` 与 `wheel_branch_id`。
- 区分常见分支原因码：
  - `wheel_disabled`（`granted_contracts=0`）：该分支显式跳过，不代表整个标的未扫描。
  - `no_candidate`：须结合同分支拒绝事件（如 `return_annualized` 的 `metric_value < threshold`）归因，不能仅凭额度 0 推断容量不足。
  - `share_capacity_insufficient`：持股容量不足。
  - `option_close_settlement_pending`（`candidate_count=1`、`has_final_candidate=false`、`granted_contracts=0`）：存在条件候选但交收待确认。
  - `candidate_accepted`（`has_final_candidate=true` 且明确额度）：该轮已核实候选事实，不等同于下单授权。
- 缺数诊断可见 `term_matched_rv_unavailable`；旧快照缺策略字段时返回 `evidence_status=unavailable` 与 `conclusion_status=indeterminate`，须如实说明无法归因。只引用实际存在的 `rule/reason_code/metric_value`，不得假设存在 `capacity_allocation` 字段。
- 核查“为什么指定轮次未收到通知”时，调用通知感知审计：

```bash
./om --no-local-env-file --runtime-root /authorized/runtime \
  notify perception --run-id synthetic --limit 10 --json
```

- 核对匹配账户已确认投递记录中的 `report_refs.source_run_id`（事件 `run_id` 只是发送尝试，不一定等于候选来源轮次）。
- 若需从通知投递证据反查最近送达轮次的候选过滤，使用 `candidates filter-explain` 的 `--run-selector latest_notification`（配合 `--notification-date YYYY-MM-DD`，不得与 `--run-id` 同时传入；找不到时保持 `DEPENDENCY_MISSING`，不得偷换为最新扫描）。`--run-selector` / `--notification-date` 仅属于 `candidates filter-explain`，不属于 `notify perception`。

```bash
./om --no-local-env-file --runtime-root /authorized/runtime \
  candidates filter-explain --account lx --run-selector latest_notification --notification-date 2026-10-30 --symbol NVDA --json
```

## 配置源哈希预演、提交与回读

修改 `config.yaml`（如维护监控标的）必须遵循“预演 → 展示差异并获确认 → 带配置源哈希提交 → 同配置回读”闭环：

```bash
# 1. 预演（默认不落盘；symbols add 为 native_json），直接读取顶层 source_revision.before_sha256 与变更明细
./om --no-local-env-file symbols add TSLA \
  --config-yaml /authorized/runtime/config.yaml \
  --strategy csp --csp-min-strike 100 --csp-max-strike 120 \
  --sell-put-min-dte 20 --sell-put-max-dte 45 --json

# 2. 获用户确认后，原参数追加 --apply 与 --expected-source-sha256 提交
./om --no-local-env-file symbols add TSLA \
  --config-yaml /authorized/runtime/config.yaml \
  --strategy csp --csp-min-strike 100 --csp-max-strike 120 \
  --sell-put-min-dte 20 --sell-put-max-dte 45 \
  --apply --expected-source-sha256 <before_sha256> --json

# 3. 使用同一配置回读核验（symbols list 为 native_json；symbols show 为 om_envelope，关键配置在 data.strategies.sell_put）
./om --no-local-env-file symbols list --config-yaml /authorized/runtime/config.yaml --market us --json
./om --no-local-env-file symbols show TSLA --config-yaml /authorized/runtime/config.yaml --json
```

- `symbols add` / `edit` / `rm` / `list` 的 JSON 响应为 `native_json`（锁哈希位于顶层 `source_revision.before_sha256`），而 `symbols show` / `resolve` 为 `om_envelope`（数据位于 `data.*`）。
- 缺少 `--expected-source-sha256` 会返回 `CONFIRMATION_REQUIRED`（退出码 `2`）；若提交前源配置已变化，旧哈希会返回 `STALE_PREVIEW`（退出码 `2`）且不写盘，必须重新预演并重新向用户确认。
- 绝不要直接手工编辑由 `config.yaml` 生成的 `config.us.json` / `config.hk.json`。

## 内置斜杠 Bot、本机可选 `/prompt` 与退役入口边界

- **内置飞书确定性斜杠命令保留**：`/positions`、`/status`、`/attribute`、`/confirm`、`/cancel`、`/income`、`/brief` 等（由 `src/application/bot/control/` 提供）完整保留，继续承载飞书通道内的确定性查询与 pending-operation 确认审计。
- **本机可选 `/prompt` 与周报后置 AI 分析**：飞书私聊 `/prompt` 以及 `config_review` 周报后置分析均属于**仅本机可选能力**（依赖 Linux + systemd 轻沙箱与宿主机 `codex`）；当宿主机无本机 `codex` 时自动关闭或退化，不影响常规扫描、斜杠命令与原始 `config_review` 周报。
- **已退役入口**：外部 CLI Tool Gateway（旧 `tools` 子命令与独立入口 `om-agent`，以及旧插件安装脚本 `install_agent_plugin.sh` 与发布附件 `om-agent-spec.json`）已对外正式退役；调用旧 `tools` 子命令会离线返回退出码 `2` 与明确退役错误。所有外部 Agent 一律使用本 `SKILL.md` 规定的原生 `./om` 命令。

## 首次安装、受控升级、回滚与凭据边界

- **不自动安装或升级**：首次安装、配置初始化及版本升级必须取得针对目标实例与目标版本的明确授权；不要因为发现新版本自动升级。
- **凭据私密录入**：密钥、令牌与密码由用户本人通过受管凭据入口（如在终端运行 `./om secrets set feishu.bot.app_secret` 录入飞书 Bot 密钥，或 `./om secrets set feishu.holdings.app_secret` 录入飞书 Holdings 密钥；完整逻辑名见 `./om secrets status --format text`，亦可配合 macOS Keychain / Linux `systemd-creds`）私密录入，绝不经聊天文本、命令行明文参数、日志或仓库传递。
- **受控升级、回滚与服务检查**（先预演，确认后再追加 `--confirm`）：

```bash
./om update check --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor
./om update verify --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor --no-check-latest
./om update apply --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor --target-version <version>
./om update apply --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor --target-version <version> --confirm
./om update rollback --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor
./om update rollback --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor --confirm
./om service status --profile-path /var/lib/options-monitor/service.profile.json
./om service drift --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor
./om service cleanup --repo-root /opt/options-monitor/current --runtime-root /var/lib/options-monitor
```

- **首次跨入 Stage 3+ 版本的迁移说明**：已安装的旧版本控制器（Stage 3 之前发布）内部仍校验已退役的旧入口，无法通过旧实例自身的自动升级 timer 或旧 `update apply` 直接原地跨界。首次跨界须将已核验的新版放入独立目录，由该新控制器对现有 `<current-symlink>` 与 `<runtime-root>` 执行上述 `./om update apply`（先预演再 `--confirm`）。
- **受管实例旧 wrapper 清理**：受管服务实例经 `./om update apply` 跨入新版本后，不会自动修改用户 `$HOME/.local/bin`；待确认不再需要回滚到旧版本后，由操作者手动移除已失效的 `~/.local/bin/om-agent`（`~/.local/bin/om` 会自动跟随 `current` 符号链接）。
