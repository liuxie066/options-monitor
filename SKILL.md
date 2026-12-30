---
name: options-monitor
description: |
  通过本地或已授权 SSH 上的原生 Options Monitor (`./om`) CLI 查询状态、简报、持仓、期权绩效与候选取证，排障 Wheel 与通知，按配置源哈希预演并提交自选/账户/策略变更，以及在明确授权下执行受控运维。
---

# 使用 Options Monitor (`./om`)

你代表一位用户操作 Options Monitor（OM）。先确认目标实例、配置与账户，再按需查询该实例的离线 `--version` 与 `--schema`。本文示例中的路径、账户（如 `lx`）、标的（如 `NVDA`、`TSLA`）、日期与 `run-id` 均须替换为目标实例的真实值。

## 实例选择、离线发现与非 Schema 运维入口

在目标实例目录运行 `./om`，或经已授权 SSH 在远端安装目录运行同一命令。目标不明、权限不足或连接失败时立即停止，不得静默切换到本机、另一实例或默认账户。

```bash
./om --version
./om --version --json
./om --schema
./om <resource> --schema
./om <resource> <action> --schema
```

- **离线版本 vs 联网检查**：`./om --version` 与 `./om --version --json` 严格离线读取当前目录 `VERSION`，不联网、不读取本地 `.env`；`./om version` 会查询远端发布标签，不能当作离线版本检查。
- **按 `--schema` 逐层发现，不背全量命令表**：先用 `./om --schema` 获取目标实例当前暴露的资源列表，再用 `./om <resource> --schema` 与 `./om <resource> <action> --schema` 读取精确参数、枚举、`side_effects`、`output_format.envelope_kind`、乐观锁与回读命令；不要凭记忆猜命令或参数。
- **不在根 `--schema` 的运维入口**：`update`、`service`、`secrets`、`plugins`、`setup`、`settings`、`research` 等运维/安装子命令故意不在 `./om --schema` 中；需要时用 `./om <cmd> --help` / `./om <cmd> <subcmd> --help` 核对精确参数，并按需阅读下方运维文档。
- **全局隔离参数**：`--json` 强制单份 JSON stdout 输出；`--no-local-env-file` 跳过自动加载本地 `.env/options-monitor.env`（**不会清除进程已有环境变量或显式 `--env-file`**）；`--runtime-root` 显式绑定运行目录；配置通过 `--config-yaml` / `--config-path` / `--config` 指定。

## 授权边界、副作用区分与确认时机

OM 采用外部确认模型（`approval_model: "external"`）：**二次确认责任在 Agent**，OM 只输出客观的副作用元数据、预演差异与乐观锁。业务访问不授予改代码、直改 SQLite、提权或任意宿主机运维权限。

- **按真实 `side_effects` 组合字段判断，不单看 `mode`**：调用前核对 `--schema` 中的 `mode`、`default_write_behavior`、`affects`、`network_dependencies`、`apply_flags` 与 `optimistic_lock`：
  - `read_only`（纯只读查询与配置校验）：用户意图明确即可执行；注意 `healthcheck` / `doctor` 等仍可能声明 `network_dependencies` 访问券商/OpenD，执行前须先明确诊断范围。
  - `read_with_local_cache`（如 `sell-put-cash`、`portfolio context`）：可能访问 OpenD、创建输出目录并刷新本地汇率/现金缓存，不改期权账本；**不适合严格零落盘诊断**，调用 `sell-put-cash` 时须显式传 `--account`。
  - `read_with_isolated_report`（如 `position-advice evaluate|roll-down|roll-up`）：按需查询行情并写入独立请求报告，不改配置/账本、不发通知，但不是零写入诊断。
  - `local_write`（本地写入，覆盖配置、账本、调度状态与扫描产物）：必须结合 `default_write_behavior` 与 `affects` 判断——`preview_by_default`（如 `symbols add|edit|rm`、`wheel`、`accounts` 等）默认预演不落盘，仅携带 `apply_flags` 提交时才修改配置或账本；`read_only_unless_mark_flags`（如直接调用 `scheduler`）默认仅做调度判定、不启动扫描，仅传入 `--mark-notified` / `--mark-scanned` 时写本地 `scheduler_state.json`（写标记须明确授权）；`writes_unless_dry_run`（如 `scan`、`config build` 等）默认即写本地报告或配置，不是零写入诊断。
  - `external_side_effect`（如 `run tick`、`run tick-cron`）：触发扫描并可能产生外部通知投递，必须取得明确授权。
- **先预演展示影响，获明确确认再提交**：新增/修改/删除自选标的、修改账户映射或策略配置、Wheel 意图/分支/挂钩/激活变更、期权批量归属、提现预留修正、更新 `VERSION`、首次安装或受控升级/回滚。须先向用户展示目标实例、配置/账户范围、前后值与连锁影响，获明确确认后再提交；若配置或状态发生漂移，必须重新预演并重新确认。
- **程序参数不等于用户确认**：`--apply`、`--confirm`、`--yes`、`--expected-source-sha256`、`--expected-hash`、`--operation-id`、`--recommendation-digest` 等防误写与乐观锁参数不能代替用户确认，也不得拆单绕过确认。

## 授权 SSH 执行范式与断线回读

仅在用户明确授权的 SSH 主机上调用目标现有 `./om`，由本地 Agent 解释返回的 JSON；不新增接口、不复制数据库回本机、不自动接受新主机密钥或遇错切换主机，不把自然语言直接拼入远端 shell 命令。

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
- **写操作断线恢复**：写命令出现 `255` 断线或输出污染时，执行结果未知。**禁止盲目重试**；必须先在同一目标实例与同一配置/路径执行公开只读回读核实实际状态，再向用户汇报并按需重新预演：
  - 自选标的变更：`./om --no-local-env-file symbols list --market <market> --config-yaml <config_yaml> --json` 与 `./om --no-local-env-file symbols show <symbol> --config-yaml <config_yaml> --json`；
  - 账户映射变更：`./om --no-local-env-file accounts list --config-yaml <config_yaml> --json`；
  - 版本/升级/回滚：`./om --version --json`、`./om update verify --repo-root <current-symlink> --runtime-root <runtime-root> --no-check-latest` 与 `./om service status --profile-path <runtime-root>/service.profile.json`；
  - 交易/监控/定时投递回执：仅此类业务回执才查 `./om --no-local-env-file --runtime-root <runtime-root> receipts read --type <trade|monitor|scheduled> --json`（`receipts read` 不记录 YAML 配置、账户、版本或升级写入事务）。

## 结果与回执核查纪律

1. 按 `<cmd> --schema` 的 `output_format.envelope_kind` 区分响应结构：`om_envelope` 返回 `{ok, data, warnings, error, meta}`；`native_json`（如 `symbols add|edit|rm|list`、`config validate`、`sell-put-cash`、`option-performance report`）成功时直接输出顶层 JSON 对象，不要一律假设存在 `data.*` 包装。
2. 同时核验退出码、stdout 单一 JSON 的 `ok` / `status`、`coverage`、`freshness`、`warnings` 与 `error.code`；退出码 `0` 或 `ok=true` 不代表证据完整。
3. 遇到 `partial` 只陈述有证据支撑的部分并说明缺口；遇到 `unavailable`、`stale` 或 `error` 不得补零、不凭记忆或旧回答补全；历史排障只引用封存运行证据，不用当前配置或持仓倒推历史轮次。

## 期权绩效口径选择与披露

调用 `option-performance report` 时必须显式选择 `--basis`，四种口径不得相加、不得相互替代：

| 用户问题 | 默认调用口径 |
| --- | --- |
| 这个月收益多少 / 今年期权赚了多少 | `--basis terminated`（已终结收益） |
| 这个月现金流多少 | `--basis cashflow`（期间净现金流） |
| 这个月新开的仓收了多少权利金 / 某月开仓表现 / 调参前后效果 | `--basis opening_cohort --contract-version v5`（或显式 `--opening-start` / `--opening-end` / `--observation-date`） |
| Wheel 整体赚了多少 / 加上接股亏损还赚钱吗 | `--basis evaluation`（综合绩效） |

```bash
./om --no-local-env-file option-performance report --config-key us --account lx --basis terminated --period mtd --json
./om --no-local-env-file option-performance report --config-key us --account lx --basis opening_cohort --contract-version v5 --period month --month 2026-12 --observation-date 2027-03-31 --json
```

- **v5 双时间窗口**：`opening_cohort` v5 用 `opening_start..opening_end`（或 `--contract-version v5` 配合 `--period`/`--month`/`--year`）选定开仓批次，用 `observation_date` 指定观察截止日（`Asia/Shanghai`，默认最新可用账本日期）；未传 `contract_version=v5` 且未传 `opening_start`/`opening_end` 时保持 `option_performance.report.v4`。
- **必披露项**：每次输出绩效结论至少标明统计口径与实际纳入账户、筛选区间与观察截止日、金额及原币/人民币状态、批次完成率与证据缺口、以及是否包含接股后的股票损益（仅 `evaluation` 纳入正股与股息，其余三种均不含）。
- **分批次比较纪律**：比较不同策略或不同开仓批次时，须同时披露样本量、观察时长与完成率；成熟度明显不同的批次不得直接下优劣结论。

## 关键工作流示例

### 1. 配置源哈希预演、提交与回读

修改 `config.yaml`（如维护监控标的）遵循“预演 → 展示差异并获确认 → 带配置源哈希提交 → 同配置回读”闭环；绝不手工编辑由 `config.yaml` 生成的 `config.us.json` / `config.hk.json`。

```bash
# 1. 预演（默认不落盘；symbols add 为 native_json），读取顶层 source_revision.before_sha256
./om --no-local-env-file symbols add TSLA \
  --config-yaml /authorized/runtime/config.yaml \
  --strategy csp --csp-min-strike 100 --csp-max-strike 120 \
  --sell-put-min-dte 20 --sell-put-max-dte 45 --json

# 2. 获用户确认后追加 --apply 与 --expected-source-sha256 提交
./om --no-local-env-file symbols add TSLA \
  --config-yaml /authorized/runtime/config.yaml \
  --strategy csp --csp-min-strike 100 --csp-max-strike 120 \
  --sell-put-min-dte 20 --sell-put-max-dte 45 \
  --apply --expected-source-sha256 <before_sha256> --json

# 3. 同一配置回读核验（symbols list 为 native_json；symbols show 为 om_envelope，配置在 data.strategies.sell_put）
./om --no-local-env-file symbols list --config-yaml /authorized/runtime/config.yaml --market us --json
./om --no-local-env-file symbols show TSLA --config-yaml /authorized/runtime/config.yaml --json
```

缺 `--expected-source-sha256` 返回 `CONFIRMATION_REQUIRED`（退出码 `2`）；源配置已变时返回 `STALE_PREVIEW`（退出码 `2`）且不落盘，须重新预演并重新确认。

### 2. Wheel CC 无候选与通知投递归因

先固定 `account`、`run_id`、`symbol`、`function`，再按 `wheel_branch_id` 逐分支解释；分页读取 `pagination` / `next_cursor`，只引用实际存在的 `rule` / `reason_code` / `metric_value`：

```bash
./om --no-local-env-file --runtime-root /authorized/runtime \
  candidates filter-explain --account lx --run-id synthetic --symbol NVDA --function wheel_call --limit 40 --json

./om --no-local-env-file --runtime-root /authorized/runtime \
  notify perception --run-id synthetic --limit 10 --json

./om --no-local-env-file --runtime-root /authorized/runtime \
  candidates filter-explain --account lx --run-selector latest_notification --notification-date 2026-10-30 --symbol NVDA --json
```

- 常见分支原因：`wheel_disabled`（仅该分支跳过）、`no_candidate`（结合同分支拒绝事件如 `return_annualized` 归因，不可凭额度 0 推断容量不足）、`share_capacity_insufficient`（持股不足）、`option_close_settlement_pending`（条件候选但交收待确认）、`candidate_accepted`（已核实候选事实，不等同于下单授权）；缺数见 `term_matched_rv_unavailable`，旧快照缺字段时 `evidence_status=unavailable` / `conclusion_status=indeterminate` 须如实报告无法归因。
- 核查未收到通知时，须在 `notify perception` 的已完成投递事件（`notification_delivery_completed`）中核对**匹配目标账户且已确认投递**记录里的唯一可靠 `report_refs.source_run_id`（事件 `run_id` 只是发送尝试，不一定等于候选来源轮次；若证据截断、非目标账户、未确认或存在多条冲突来源引用，停止绑定并如实报告无法归因）；`--run-selector latest_notification` 与 `--notification-date` 仅属于 `candidates filter-explain`（不得与 `--run-id` 同传，未命中保持 `DEPENDENCY_MISSING`）。

## 能力边界与退役入口

- **组合总览与现金明细**：独立投资组合总览、全账户持仓与现金明细由 Agent 在对应实例直接调用 Mino CLI 办理；OM 旧 `portfolio_query` / `portfolio_pnl_bridge` / `portfolio_cash_bridge` 已退役。
- **已退役外部网关**：旧 `tools` 子命令与独立入口 `om-agent` 已正式退役（调用旧 `tools` 子命令离线返回退出码 `2`）；所有外部 Agent 统一使用原生 `./om`。
- **内置 Bot 与本机可选能力**：内置飞书确定性斜杠命令（`/positions`、`/status`、`/attribute`、`/confirm`、`/cancel`、`/income`、`/brief`）保留；飞书私聊 `/prompt` 与周报后置 AI 分析为仅本机可选能力（无本机 `codex` 自动退化）。

## 按需引用的安装与运维文档

- **硬边界**：不自动安装、初始化或升级（必须取得针对目标实例与目标版本的明确授权）；密钥、令牌与密码只由用户本人通过受管凭据入口私密录入，绝不经聊天文本、命令行明文参数、日志或仓库传递。
- **按需阅读（均随发布包分发）**：
  - 首次安装、离线/源码安装、官方插件与旧 `om-agent` wrapper 清理：[docs/INSTALL.md](docs/INSTALL.md)
  - 受管凭据私密录入（`secrets` 逻辑名注册表、Keychain / `systemd-creds`）：[docs/SECRET_STORAGE.md](docs/SECRET_STORAGE.md)
  - 服务部署、受控升级/回滚（`update`、`service`）与 Stage 3+ 跨界迁移：[docs/DEPLOY_LINUX_MAC.md](docs/DEPLOY_LINUX_MAC.md#受控升级回滚与跨界迁移)
  - 日常巡检、值班排障、备份恢复与运行产物清理：[RUNBOOK.md](RUNBOOK.md)
  - 各领域命令语义细则与边界说明：[docs/TOOL_REFERENCE.md](docs/TOOL_REFERENCE.md)
