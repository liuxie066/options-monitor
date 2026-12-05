# Options Monitor Runbook

运维文档只覆盖：日常巡检、值班排障、应急操作。

## 文档边界

- 快速上手与常用命令：`README.md`
- Linux / Mac 服务化部署：`DEPLOY.md` / `docs/DEPLOY_LINUX_MAC.md`
- 配置来源与同步：`CONFIGS.md`
- option positions 状态检查与错账修复：`docs/OPTION_POSITIONS_REPAIR.md`
- 发布/回滚：`docs/RELEASE_PROCESS.md`

## Option Positions 状态与修账入口

当前期权持仓模型固定为：

```text
trade_events -> projection -> position_lots
```

旧 `option_positions_v2`、Feishu `option_positions` 镜像、自动 bootstrap 都不是当前运行时事实源。本仓不再维护单独的一次性升级迁移文档。

只读排查优先用：

```bash
./om option-positions store inspect --config config.us.json
./om option-positions history --record-id <record_id>
./om option-positions events --account lx
```

需要修账时先看 `docs/OPTION_POSITIONS_REPAIR.md`。如果旧环境只剩 legacy SQLite / Feishu 历史表，先离线整理为 canonical `trade_events`，再进入 `rebuild` / `verify-projection`；不要把旧表重新接成当前运行时来源。

## 成交监听告警

Linux 的成交监听检查沿用每分钟 timer，按账户读取已有状态，不查询成交或下单。
通知中的“账户级成交监听”覆盖该账户共享来源，配置入口为 us 不代表只影响美股。
没有新成交本身不会触发告警；维护任务刷新心跳也不足以证明监听连接已经可用。

- 服务停止、监听阻断、状态无法确认：首个有效检查告警。
- 自动重连：首次观察后至少60秒、至少两次检查再告警。期间已经恢复则不补发故障。
- 真正心跳超时：最后心跳超过1200秒告警，不叠加重连观察期。
- 初次启动：固定1200秒预算；维护心跳、来源进程重启不会无限续期。
- 稳定恢复：至少120秒、两次有效检查且心跳前进，才关闭事件。只向已确认收到本事件故障、且路线仍有效的接收人发送恢复；从未发出故障的短暂异常保持静默。

观察状态位于运行目录的 output_shared/state/trade_intake_watchdog.json，通知预约及回执仍由
output_shared/state/system_alerts.json 和既有通知 fanout 保存。保留原件，不通过清空文件消除告警。
重连次数、来源进程代际改变会打断稳定期，但不重置同一事件的首次发现时间。
一旦某事件开始恢复投递，该事件不再向尚未收到故障的目标补发首次故障，避免已冻结的恢复计划遗漏后来新增的收件人。
未知投递结果保留为未知；恢复开始后再发生故障，取消未完成恢复并恢复故障状态。

timer 使用60秒间隔、1秒合并精度，检查服务单次超时120秒。这不是通知送达 SLA：
调度延迟、检查超时和渠道不确定均可能延迟送达。连接恢复通知也不证明成交完整或补偿已经完成。
优先只读核对账户状态、进程和窄窗日志；不要仅凭此通知重启 OpenD、重启监听或触发补偿扫描。

旧版本的监听状态可有界兼容；未知标签、人工 once 结果、损坏状态不能作为常驻监听恢复的证据。
升级接续已开放的旧告警，不重新等待首报宽限。旧单路告警若缺少当时接收人身份，健康恢复只记本地，
不猜测发给当前新路线。回退旧代码宜选无活跃新事件及无恢复投递不确定的窗口；
带开放事件回退需另行准备兼容交接，不能还原旧回执文件来擦掉已发送的通知。

## 日常运行（prod）

```bash
REPO_ROOT="$HOME/apps/options-monitor/current"
RUNTIME_ROOT="/var/lib/options-monitor"

cd "$REPO_ROOT"
./om run tick-cron \
  --market us \
  --config "$RUNTIME_ROOT/config.us.json" \
  --accounts lx sy \
  --timeout 600
```

- 运行入口配置：`config.us.json`（US）/ `config.hk.json`（HK）
- 统一 tick 的账户报告写入
  `output_runs/<run_id>/accounts/<account>/`；`output_accounts/<account>/`
  保存账户级稳定状态/投影，`output_shared/` 保存共享状态
- `repo_root` 是代码 release/current symlink；`runtime_root` 保存配置、状态和报告，不要把两者混成同一路径
- 服务化部署时，所有运行产物应位于 `runtime_root`，而不是 release 目录；详见 `DEPLOY.md`
- `tick-cron` 是正式定时入口，负责锁、超时和触发证据；`run tick` 只用于明确的人工运行


`./om status` 默认文本及 `--journal-summary` 显示 `tick: scheduled=… status=… reason=…`。
`scheduled` 仅表示有效 service profile 中包含当前市场的 systemd Tick timer 或 launchd Tick label，
不证明主机 timer 此刻已启用；仅有市场配置、手动 service 或另一市场 timer 不算计划 Tick 适用。
适用而缺少 current Tick 完成证据时保留 `unknown/TICK_EVIDENCE_MISSING` 并纳入摘要警告，
不能用新鲜 `last_run` 替代；未配置时保留 unknown 明细，但不单因此降级。
合法跳过沿用既有 wrapper 完成回执，单独的 skipped last_run 或一次退出 0 不能证明完成。
查询成功的 CLI 退出码仍为 0，业务健康须结合摘要及 Tick 原因码判断。

扫描范围：`run tick`、`run tick-cron`、`scan-pipeline` 和 `scan` 省略
`--symbols` 时扫描配置中的完整标的列表。显式传入 `--symbols ""`、纯空白或
`--symbols ",,,"` 会在读取扫描配置、预取或创建报告之前报参数错误，不会退化为全量。
合法列表继续使用 `--symbols NVDA,AMD`；`run tick` / `run tick-cron` 也支持
`--symbols NVDA AMD`（两个参数）。有效标的旁的空片段仍被忽略，如 `NVDA,,AMD`。
Tool Gateway 的 `scan_opportunities` 省略 `symbols` 或传入 `[]` 仍表示未筛选；
非空列表若仅含空片段则返回 `INPUT_ERROR`。

服务化环境的只读巡检：

```bash
./om service status --profile-path /var/lib/options-monitor/service.profile.json --include-service-status
./om-agent run --tool runtime_status --input-json '{"profile_path":"/var/lib/options-monitor/service.profile.json"}'
```

### 入站服务无法调和

`om service drift` 默认只读预览；仍声明启用的 Feishu WS / WeChat 服务若无法渲染，
预览和 `--confirm` 都会在修改 unit/profile 或停服前报错，status 的 drift 汇总显示 error。
即使 profile 的 `services` 为空，入站 `enabled` 意图仍须校验；缺元数据不代表退役。

先核对目标 runtime 的 `service.profile.json`：双市场须有对应入站 `config_key`；
WeChat 须有显式 allowlist，或 profile 指向的 YAML 中有效的
`inbound.wechat_clawbot.allowed_senders`。单市场仍自动选择该市场。
核实原部署意图并通过受控配置/部署流程修复后，再预览 drift；不要通过删除启用声明消除错误。
真正退役必须明确取消 enabled 和 services 中的声明，并先核对退役预览。
systemd 与 launchd 均支持在预览后通过 `--confirm` 应用调和；该操作会修改服务文件和运行状态，须有对应部署授权。实现支持不等于已在目标主机完成原生部署验收。

## 命令副作用总表（先看这个）

| 命令 / 工具 | 写本地状态 | 写远端 | 发通知 | 备注 |
|---|---:|---:|---:|---|
| `./om-agent run --tool config_validate ...` | 否 | 否 | 否 | 只做纯配置语义校验 |
| `./om-agent run --tool healthcheck ...` | 否 | 否 | 否 | 检查 runtime readiness |
| `./om-agent run --tool runtime_status ...` | 否 | 否 | 否 | 只读汇总现有输出 |
| `./om run tick --config ... --no-send` | 是 | 可能 | 否 | 会写本地运行产物，但禁发通知 |
| `./om run tick --config ...` | 是 | 可能 | 否 | 人工扫描入口；普通 Tick 通知只由 cron trigger 发送 |
| `./om run tick-cron --market ... --config ...` | 是 | 可能 | 是 | 正式定时扫描/通知入口 |
| `./om run trade-intake --config ... --mode apply --yes` | 是 | 可能 | 是 | 会写 canonical ledger、intake 状态；`portfolio_management.enabled` 为 true 且符合成交来源、类型与去重条件时，可能向 PM 提交持久化刷新请求；接收成功不等于持仓同步完成；默认发送入账回执 |
| `./om run trade-intake --config ... --reconcile-state --dry-run` | 否 | 否 | 否 | 默认逐一核对所有启用账户的独立 state；可用 `--account lx` 缩小范围 |
| `./om run trade-intake --config ... --reconcile-state --account lx --apply` | 是 | 否 | 否 | 只更新指定账户 intake state；输出对应 backup path，执行前必须先看 dry-run |
| `./om option-positions auto-close-expired --config ... --apply --yes` | 是 | 否 | 是 | 专用过期自动平仓入口；先跑 `--dry-run`；需要静默时加 `--no-send` |

判断原则：
- 只想确认配置或状态时，优先 `config_validate` / `healthcheck` / `runtime_status`
- 只要命令会写本地、写远端或发通知，就不要把它当成“只读检查”来使用

trade-intake 的每账户运行目录同时保存 durable inbox 与 backfill checkpoint。push
回调在进入解析器前先落 inbox；backfill 从上次成功窗口继续并保留一小时重叠，因此
服务中断超过配置的快速 lookback 后不会直接形成永久盲区。

## 定时任务（systemd / launchd）

Linux / Mac 部署使用 `./om service render` 生成 systemd / launchd 服务；OpenClaw cron/readiness/profile 路径已退役，不再作为推荐运行面。

生产 service profile 固定为 `<runtime_root>/service.profile.json`。以 `/var/lib/options-monitor` 为例：

```bash
./om service status --profile-path /var/lib/options-monitor/service.profile.json --include-service-status
./om-agent run --tool runtime_status --input-json '{"profile_path":"/var/lib/options-monitor/service.profile.json"}'
```

“过期自动平仓维护”使用 `service render` 生成的独立 timer，不借用 tick。人工预览与明确执行分别为：

```bash
./om option-positions auto-close-expired \
  --config /var/lib/options-monitor/config.hk.json \
  --accounts lx sy \
  --dry-run

./om option-positions auto-close-expired \
  --config /var/lib/options-monitor/config.hk.json \
  --accounts lx sy \
  --apply \
  --yes
```

专用入口会写入 `output_runs/<run_id>/accounts/<account>/state/expired_position_maintenance.json` 和 `output_shared/state/auto_close_expired.json`；回执按账户、券商、业务日和平仓记录生成 `receipt_key`，同一天已确认发送的回执不会因为人工重跑或 cron 重试而重复发送，未确认回执会按 `option_positions.auto_close.receipt.retry_unconfirmed` 重试。

线上定时执行入口：

```bash
./om run tick-cron --market us --config /var/lib/options-monitor/config.us.json --accounts lx sy --timeout 600
./om run tick-cron --market hk --config /var/lib/options-monitor/config.hk.json --accounts lx sy --timeout 600
```

已删除：`scripts/send_if_needed.py`。已删除：`scripts/send_if_needed_multi.py`。传一个账户就是单账户运行，传多个账户就是多账户运行；两者最终进入同一条 `multi_account_tick.run_tick` 链路。共享扫描数据可复用，通知与失败按账户隔离。

## 值班三步检查（先做这个）

Agent 优先使用只读入口：

```bash
./om-agent run --tool healthcheck --input-json '{"config_key":"us"}'
./om-agent run --tool runtime_status --input-json '{"config_key":"us"}'
```

如果生产路径不想每次手填，使用 service profile：

```bash
./om-agent run --tool runtime_status --input-json '{"profile_path":"/var/lib/options-monitor/service.profile.json"}'
```

`healthcheck` 检查当前开仓扫描前置条件；休市时仍返回未就绪和非零退出码。
查看 typed `opend_quote_readiness_*` 的 `value.required_fields.results`，区分
`option_fields_ok`、`scan_prerequisites_ok` 和 `underlier_observation.reason_code`；
`market_closed` 不表示期权字段缺失，也不应通过放宽开仓门禁消除。

Linux 普通 shell 不继承 systemd unit 的凭证上下文。后端上下文不可用时，通知凭证检查
报告无法验证（公共配置另有缺失时仍报错），不能据此认定运行服务缺少凭证。
应结合实际 unit 的凭证交付元数据和服务状态核对；不要导出凭证值或改用 env 后端来让检查通过。
无法验证的检查仍阻止 readiness 通过，服务运行也不证明通知已经送达。

人工直接查看文件时，再用下面三步：

1. 查看是否在跑：

```bash
./om service status --profile-path /var/lib/options-monitor/service.profile.json --include-service-status
```

2. 查看上次运行结果（最重要）：

```bash
cat /var/lib/options-monitor/output_shared/state/last_run.json
```

3. 查看最新通知内容：

```bash
./om daily-brief latest --account lx --market US
```

Daily Brief 是普通调度通知的权威读取面。普通 scan / Tick 不再生成
`symbols_notification.txt`；历史文件或显式 `--stage-only notify` 生成的文件仅供兼容诊断，
不能证明当前运行已生成 Daily Brief 或通知已发送。本次运行的账户报告和 run-scoped state 位于
`output_runs/<run_id>/accounts/<account>/`；账户级稳定状态/当前投影位于
`output_accounts/<account>/`，跨账户共享状态位于 `output_shared/`。

## 高频故障处理

### OpenD 不可用 / 登录失效

1. 先确认 OpenD 进程与端口。
2. 检查 `<runtime_root>/output_shared/state/opend_metrics.json` 是否连续失败。
3. 若失败码为 `OPEND_LOGIN_INVALID`，先确认密码变更是否本人操作；确认后由操作员更新该账户 OpenD 凭证并重新登录。若非本人操作，先核查富途账户安全。
4. 恢复后手动触发一次 cron run 观察 `last_run.json`。

### 字段缺失 / 源不可用

1. 不要硬跑 pipeline。
2. 先打印缺失字段并确认数据源是否支持。
3. 必要时切换到人工核验流程。

### “非交易时段：不监控”误判

1. 确认 `tick-cron --market us|hk` 与传入的 `config.us.json` / `config.hk.json` 一致。
2. 检查 runtime config 中的市场、时区与 scheduler run points。
3. 用 `scheduler_status` 只读检查账户当前调度判断。

## 应急控制

- 立即停定时监控：
  - systemd: `systemctl stop 'options-monitor*.timer'`
  - launchd: `launchctl bootout gui/$UID ~/Library/LaunchAgents/com.options-monitor.*.plist`

## 维护入口（手动）

### 备份与隔离恢复（手动）

先用只读规划命令生成相对于备份盘根的路径：

```sh
./om service backup-layout --series example-host \
  --timestamp 2026-11-18T021500Z --purpose full
./om research archive layout --kind research \
  --when 2026-11-17 --market us --dataset watchlist --batch-id batch-001
```

第一个命令返回包名、`packages/` 目标、回执路径和轮换清单条目。传 `--restored-at` 生成
恢复回执路径，传 `--retired-at` 和 `--plan-sha256` 生成退役回执路径。第二个命令返回
可交给归档工具的 `archive_root`。执行时以已确认的挂载根解析列出的 `OM/...` 路径。规划命令不会创建目录。

`om service backup` 接收已经停写的目录。操作方须负责阻止新写入、等待在途工作、
检查点和复原原有服务状态。命令不管理这些服务；手动入口尚无独立快照交接，应在命令结束后复原写入。使用相对路径到 `sqlite` 或 `file`
的 JSON 映射作为 `--file-list`，例如 `{"state/example.sqlite3":"sqlite","config.yaml":"file"}`。
实际清单按启用服务及生效路径审核。

备份命令显式传 `--source`、`--file-list`、`--writers-stopped`、`--staging-root`、
`--mount`、`--target`、`--expected-device`、`--filename`、`--recipient-cert`、
`--receipt`、`--max-bytes` 和 `--timeout`。目标必须是已挂载卷中的现存目录，
设备号须来自已确认的预期卷，文件名必须符合[备份盘目录与命名](docs/STORAGE_LIFECYCLE_DESIGN.md#备份盘目录与命名)，才能纳入轮换。暂存应在源树和备份挂载之外。
备份端只需接收方证书。

`om service restore-backup` 使用 `--package`、可信的 `--receipt`、`--private-key`、
新的 `--destination`、新的 `--verification-receipt`、`--max-bytes`、
`--max-files`、`--max-ciphertext-bytes` 和 `--timeout`。密文上限须按恢复主机实测内存设置；
OpenSSL CMS 的解密内存随密文大小增长，不要按流式压缩的固定开销估算。它只把数据恢复到
新目录并检查完整性，生产接管另行验证。
发布与验证回执均不覆盖同名文件。包已写入但回执未确认时，先独立核查包及回执，
不要据此轮换旧备份或盲目重试。

### 备份保留预览

`om service backup-rotation-preview` 需要 `--inventory`、`--target`、`--mount`、
`--expected-device` 和 `--max-verify-bytes`。清单覆盖同一个目标目录、同一备份系列，
来源及文件清单的范围摘要必须一致。覆盖范围变更时使用独立系列和保留清单。格式例如：

```json
{
  "schema": "om_backup_rotation_inventory.v1",
  "series": "example-host",
  "entries": [
    {
      "publication": "receipts/2026-11-18T021500Z_example-host_full.published.json",
      "verification": "receipts/2026-11-18T021500Z_example-host_full.restored.2026-11-18T030000Z.json"
    }
  ]
}
```

回执路径必须相对清单目录，例如 `receipts/xxx.published.json`。预览用 UTC 快照日期保留最近 7 个成功日期、4 个成功备份周、
3 个成功备份月，并额外保护锁定及仍在回滚窗口的升级前包。只有验收结束并确认回滚窗口关闭后，才可为升级前包填入 `"rollback_window_closed": true`，使其重新参与日、周、月轮换。最新独立恢复验证及对应密文读回都匹配时，
才列出比该恢复点更旧的候选。同一份可同时满足多个窗口。未列入清单的文件不参与，
本命令只返回候选、占用估计和计划摘要。

确认精确预览后，`om service backup-retire` 使用相同的清单、挂载和目标参数，再显式传
`--confirm --expected-plan-sha256 <计划摘要> --receipt <新路径>`。
`--max-verify-bytes` 在执行时覆盖恢复见证包及全部候选的累计读回量。
由备份接收方在只允许此入口改变既有包的目录中运行，回执写到目标目录之外。
执行会复核预览、重新校验候选密文，持久记录开始和逐项进度，只移除预览中的包文件，
保留原发布与恢复回执。若终态未确认，先按回执核对每个文件，不自动重放。

### 扫描归档后的共享对象回收

先用已支持的研究归档、独立恢复和 run 退役流程处理所选批次。
`om research storage-gc-preview --runtime-root <有效运行根> --retired-only` 检查仍存在的 run
及共享清单和行情回执载荷；只列超过宽限期且无已知引用的对象。默认 GC 预览不能作为执行凭据。
未知、无法读取的清单或缺失依赖会阻断严格预览。

源树停止所有写入方并核对精确预览后，`om research storage-gc-retire` 需要
`--runtime-root`、`--expected-plan-sha256`、`--max-candidates`、运行根外的新 `--receipt`、
`--writers-stopped` 和 `--confirm`。命令不会自行停服务。它复核计划及对象身份，
只移除精确候选。中断时先检查逐项回执与文件现状，不自动重放。

### 运行产物清理


日志清理保留固定服务输出 `*.out.log`、`*.err.log`，即使 mtime 很旧或服务定义已缺失；
文件仍可能被 launchd 的进程描述符引用。其余过期普通 `.log` 文件按预览清理。

```bash
REPO_ROOT="$HOME/apps/options-monitor/current"
cd "$REPO_ROOT"

# 预览（dry-run）
./om service cleanup \
  --repo-root "$REPO_ROOT" \
  --runtime-root /var/lib/options-monitor \
  --cleanup-output-runs \
  --output-runs-keep-days 14 \
  --output-runs-keep-count 200 \
  --cleanup-runtime-logs \
  --runtime-logs-keep-days 14

# 执行删除
./om service cleanup \
  --repo-root "$REPO_ROOT" \
  --runtime-root /var/lib/options-monitor \
  --cleanup-output-runs \
  --output-runs-keep-days 14 \
  --output-runs-keep-count 200 \
  --cleanup-runtime-logs \
  --runtime-logs-keep-days 14 \
  --confirm
```

辅助诊断优先使用 `./om-agent` 和 `./om` 的只读入口。
