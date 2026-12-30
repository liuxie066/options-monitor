# Linux / Mac Deployment

这份文档用于把 `options-monitor` 部署成长期运行的本机服务。OM 本体在 Linux（systemd）和 macOS（launchd）共用同一套 CLI。私聊 `/prompt` 和周报 AI 当前仅支持 Linux + systemd，部署请按 [Mode B 现行生产基线](OM_PHASE1B_PRODUCTION_BASELINE.md#当前生产实现mode-b-平台支持边界)执行。[双端统一轻沙箱](OM_PHASE1B_PRODUCTION_BASELINE.md#目标架构双端统一轻沙箱待实施)仍待实施，尚不能用于部署。

## 1. 运行时目录契约

部署后必须区分两个根目录：

| 目录 | 用途 |
|---|---|
| `repo_root` | 代码、`./om`、`SKILL.md`、canonical config |
| `runtime_root` | 所有运行时状态、报告、SQLite、日志、锁 |

所有运行时产物都应落在 `runtime_root`：

```text
<runtime_root>/output_runs/
<runtime_root>/output_shared/
<runtime_root>/output_accounts/
<runtime_root>/logs/
<runtime_root>/locks/
```

期权持仓 SQLite 固定为：

```text
<runtime_root>/output_shared/state/option_positions.sqlite3
```

不要再用 `option_positions.sqlite_path` 作为 active DB 配置。运行时忽略该旧字段；如发现旧库，只能先离线修复为 canonical `trade_events`，再写入 active DB。

`om service install` 覆盖或移除已有服务定义前，将原文保存在服务目录的
`.om-service-backups/` 子目录中，保留原相对路径并以内容哈希命名。Linux 的服务备份由 root
管理，macOS 的 LaunchAgent 备份由当前用户管理；新备份目录权限为 0700，文件为 0600。
预览的 `files[].backup_path` 与执行后的 `operations[].backup_path` 指向同一文件。
运行时 profile 和普通 env 文件仍使用原来的同级备份位置。历史 `.om-backup-*` 文件保持原样，
不会自动迁移或清理；drift 不将它们作为服务单元扫描或退役。

已有备份内容冲突时，失败消息会指出备份与受管文件路径。保留并比对两份文件，取得批准后再处置冲突，
然后生成新预览重试。冲突备份不会被覆盖；本次失败前已完成的 `readback: matched` 操作回执仍然有效。

`om service install/start/stop` 在执行中捕获异常后，JSON 的 `data.error` 返回结构化
`code`、`message`，并保留已有的 `hint`、`details`；顶层 `error` 同步该对象，退出码为 2。
普通文件系统异常使用 `SERVICE_OPERATION_FAILED`，捕获的键盘中断使用
`SERVICE_OPERATION_CANCELLED`。失败响应仍保留已完成的 `operations`、备份路径和写入回执；
`readback: matched` 表示该操作已确认，`unverified` 表示尝试的操作尚未确认。
不要把整次失败当成零写入：先核对这些回执和服务状态，再生成新预览确认重试；已有备份不会被覆盖。
执行前的结构化拒绝仍由 CLI 返回顶层错误；管理器返回的失败或未知状态应结合 `data.status`
和 `operations` 判断，不保证带有捕获异常的 `data.error`。

systemd 的 `data.before[unit].load_state` 和 `data.after[unit].load_state` 保留管理器实际返回的
`LoadState`；属性缺失或查询不可用时为 `null`，不从本地文件或其他状态推断。执行前因状态未知而
拒绝时，顶层 `SERVICE_STATE_UNKNOWN` 的 `error.details.load_state` 也保留这项观测。
查询成功但返回状态无法用于确认归属时，错误消息说明无法依据 systemd 返回的状态确认归属；查询失败时才提示管理器不可用。
该诊断字段不改变状态判断、确认哈希或成功条件；应结合 `state`、`status` 和操作回执判断。
launchd 没有这个字段。

## 2. 安装依赖

最小运行依赖：

```bash
python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt -c constraints.txt
```

可选 API/server 依赖：

```bash
./.venv/bin/pip install -r requirements/server.txt -c constraints/server.txt
```

开发和验证依赖：

```bash
./.venv/bin/pip install -r requirements/dev.txt -c constraints/dev.txt
```

`futu-api` / `yfinance` 这类数据源 SDK 不在 constraints 中精确锁死；`requirements/runtime.txt` 只声明最低能力版本，升级时应安装当前可用版本并通过发布验证。

## 3. Linux: systemd

推荐目录：

```bash
REPO=/opt/options-monitor
RUNTIME=/var/lib/options-monitor
ENV_FILE=/etc/options-monitor/options-monitor.env
DEPLOY_USER=liuxie
sudo mkdir -p "$RUNTIME" "$RUNTIME/logs" "$RUNTIME/locks" "$RUNTIME/output_accounts" "$RUNTIME/output_shared"
sudo chown -R "$DEPLOY_USER":"$DEPLOY_USER" "$RUNTIME"
```

发布普通环境设置文件（不填真实秘密）：

```bash
sudo install -d -m 700 /etc/options-monitor
sudo test -f "$ENV_FILE" || sudo install -m 600 -o root -g root configs/examples/options-monitor.env.example "$ENV_FILE"
sudoedit "$ENV_FILE"
```

`$ENV_FILE` 必须保留在服务器本地，只填写 App ID、表引用、路径和开关等普通设置，不通过 git 发布。真实秘密使用 [Secret Storage](SECRET_STORAGE.md) 的 systemd encrypted credential 流程。

如果要通过同一个飞书 Bot 接收命令、自动回复和发送主动通知，env-file 只填写非秘密标识：

```bash
OM_FEISHU_BOT_APP_ID=cli_xxx
OM_FEISHU_BOT_USER_OPEN_ID=ou_xxx
OM_FEISHU_BOT_ALLOWED_OPEN_IDS=ou_xxx
```

Bot secret 使用 `./om secrets set feishu.bot.app_secret` 的隐藏输入单独 provision，不要粘贴到命令或 env-file。

Feishu long-connection 的 reaction、reply、queue 行为配置在 assistant config 的 `inbound.feishu_ws` 下，不写入服务器 secret env file。使用 YAML authoring 时，先用 `./om config build-bot --source yaml --config-yaml "$RUNTIME/config.yaml" --output "$RUNTIME/resolved/config.bot.json"` 生成该文件；服务渲染会把它作为 `--bot-config` 传给 Feishu WS。

渲染服务文件：

```bash
cd "$REPO"
./om service render \
  --target systemd \
  --repo-root "$REPO" \
  --runtime-root "$RUNTIME" \
  --env-file "$ENV_FILE" \
  --deploy-user "$DEPLOY_USER" \
  --markets us hk \
  --accounts lx sy \
  --config-yaml "$RUNTIME/config.yaml" \
  --config-us "$RUNTIME/config.us.json" \
  --config-hk "$RUNTIME/config.hk.json" \
  --include-feishu-ws \
  --include-secret-credentials \
  --output-dir /tmp/options-monitor-service
```

`--accounts` 是跨所选市场的允许列表；每个 tick / auto-close unit 只会收到该市场 runtime config 顶层 `accounts` 中存在的账户。例如 US 配置 `lx, sy`、HK 配置仅 `lx` 时，HK unit 只会使用 `lx`。省略 `--accounts` 时，渲染器直接采用各市场配置的账户并集。

`--include-feishu-ws` 会生成 `options-monitor-feishu-ws.service`。它通过飞书长连接接收事件，不监听本地 HTTP 端口，也不需要公网回调 URL、Nginx/Caddy 或 Cloudflare Tunnel。服务会使用 `/var/lib/options-monitor/locks/feishu-ws.lock` 防止同一个 Feishu App 启动多个长连接客户端。

推荐的 `--include-secret-credentials` 默认为每个消费 unit 生成只包含所需
`LoadCredentialEncrypted=` 的 drop-in，不解密为共享 env 文件。它只渲染配置，不创建或修改真实凭据。

对于无法启用 systemd credential mount namespace 的受限 Incus/LXC 容器，在同一命令中显式增加：

```bash
--secret-credential-delivery runtime-files
```

该模式会渲染并由 service drift 管理 `/usr/local/libexec/options-monitor-materialize-service-credentials`
（`0755 root:root`）及逐 unit drop-in。helper 只把该 unit 需要的凭据解密到
`/run/options-monitor/credentials/<unit>/`，启动时验证 `/run` 为 tmpfs，停止时清理。该模式不会自动回退到
`OM_SECRET_BACKEND=env`，也不需要修改 Incus 宿主配置。两种安全交付模式都会从服务进程环境中
移除固定注册表里的旧 secret env 名；env-file 只保留非秘密配置。

以下 `--include-feishu-agent-credential` 是存量迁移兼容路径，不得与推荐开关同时使用：

```bash
--include-feishu-agent-credential
```

这是显式 opt-in，只支持 systemd。它会把以下不含明文秘密的资产纳入同一个 `service.profile.json` 和 service drift 契约：

- `/etc/systemd/system/options-monitor-feishu-agent-credential.service`；
- `/usr/local/libexec/options-monitor-materialize-feishu-agent-credential`，权限 `0755`；
- 每个由该 profile 生成的非 OpenD options-monitor service 下的 `zzzz-feishu-agent-credential.conf` drop-in。

默认读取 `/etc/credstore.encrypted/pm-feishu-agent-app-secret` 和 `/etc/credstore.encrypted/om-feishu-holdings-app-secret`，将解密结果原子写入 tmpfs 上的 `/run/credentials/options-monitor-feishu-agent.env`，权限为 `0440 root:<deploy_user>`。渲染和 drift 不会创建、修改或输出加密凭据；这两个 credential store 必须由运维事先独立配置。OpenD 不读取 Feishu 凭据，因此不会添加该 drop-in。

存量主机不要手工改写 `service.profile.json`。升级到包含新模式的 release 后，使用受控迁移命令：

```bash
./om service credentials-migrate \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --secret-credential-delivery runtime-files

# 核对 dry-run 后才执行
./om service credentials-migrate \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --secret-credential-delivery runtime-files \
  --confirm --yes
```

命令不运行 oneshot/timer 业务服务，不修改加密 store；它会在新长运行消费者重启成功后退役旧共享 env 明文。
详细的预检、回滚和残余验证契约见 [Secret Storage](SECRET_STORAGE.md)。

如果要启用远端自动升级，建议 `$REPO` 使用 `/opt/options-monitor/current` 这样的 symlink 布局，并额外传：

```bash
./om service render \
  --target systemd \
  --repo-root /opt/options-monitor/current \
  --runtime-root "$RUNTIME" \
  --env-file "$ENV_FILE" \
  --deploy-user "$DEPLOY_USER" \
  --markets us hk \
  --accounts lx sy \
  --config-yaml "$RUNTIME/config.yaml" \
  --config-us "$RUNTIME/config.us.json" \
  --config-hk "$RUNTIME/config.hk.json" \
  --include-auto-upgrade \
  --output-dir /tmp/options-monitor-service
```

启用 `--include-auto-upgrade` 时，渲染器会保留 `--repo-root` 传入的 symlink 字面路径，并默认把 tick / trade-intake / Feishu WS / maintenance config 指到 runtime root 下的 `config.us.json` / `config.hk.json`。这样 release 切换只移动代码，不绑定 release 目录内的生产配置。必须同时传 `--config-yaml "$RUNTIME/config.yaml"`；profile 会记录 YAML source，`update apply` 会用 `config build --source yaml` 重建 runtime config，并用 `config build-bot --source yaml` 重建 `$RUNTIME/resolved/config.bot.json`。缺少可用 YAML authoring source 时升级会 fail closed，不再从 legacy JSON profile 恢复。

`service render --timeout` 使用正整数秒数，默认 600，并将该值保存到 `service.profile.json` 的 `timeout_seconds`。后续 drift 和升级 reconcile 会复用记录值；systemd tick 的 `TimeoutStartSec` 比该值多 300 秒，launchd tick 使用同一 `--timeout` 参数。旧 profile 缺少该字段时按 600 秒处理；已丢失的历史自定义值无法自动恢复，需用原始 `--timeout` 参数重新渲染并通过受控服务流程应用。字段存在但不是正整数时会报错，不会静默回退。

`service render --target systemd` 要求写入 unit 的生效参数、环境变量和部署用户为单行值；其中包含 CR 或 LF 时会返回 `CONFIG_ERROR`，并在写入 `--output-dir` 前停止。既有路径规范化、空格、引号、反斜杠及 Unicode 的渲染方式保持不变；此限制不改变 launchd 的 plist 渲染行为。

独立部署的 per-account OpenD 单元可在 `service.profile.json` 的 `external_opend_units` 中登记完整单元名，例如 `["options-monitor-opend-lx.service", "options-monitor-opend-sy.service"]`。登记后，systemd 对账会在 `external_opend_units` 中列出这些单元，并保留其定义和 drop-in。一个单元同时被标记为外部管理且由 OM 渲染时，对账会报错。通过只读预览核对 `external_opend_units`、`extra_managed_units` 和 `mismatched_units`，再执行受控升级。

升级切换 release 后还会做一次 service drift reconcile：以当前 release 的 `service render` 结果为期望状态，对比 `$RUNTIME/service.profile.json`、systemd unit 和 profile 显式声明的 helper/drop-in。缺失 unit 会被写入 `/etc/systemd/system/`，缺失 timer 和 credential oneshot 会执行 `systemctl enable --now`；credential helper 还会校验内容、`0755` 权限和 oneshot `Result=success`。随后升级流程会用 reconcile 后的 profile 重启长期运行的 trade-intake / Feishu WS，并执行服务 active/enabled 检查；Feishu WS 还会运行 `./om inbound feishu-ws --check`，避免长驻进程继续使用旧 release、旧 config 或不可用 env。

`--no-restart-services` 只控制长期 service restart。若升级前已为维护显式暂停 systemd timer，同时传 `--preserve-activation-state`；控制面会在 release 切换前记录既有 timer 状态，并让 inactive、disabled 或 masked timer 在升级、失败补偿和 rollback 中保持暂停。定义文件仍会更新和 `daemon-reload`，但保留的 timer 不会被 `enable --now` 或 `restart`，避免 Persistent timer 在升级过程中补跑。

Drift 的 `status=warn` 可以与 `summary.ok=true` 同时成立：兼容提示和需人工审阅的自定义额外 unit 不阻断成功，自定义 unit 也不会被自动删除。真实漂移仍会失败，完整判据见 [Release Process](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

已查询的 activation/active 状态若为 `unknown`，drift 会在 `activation_unknown_units` 和 `summary.activation_unknown_count` 中报告，并返回失败。此时先按只读指导检查状态；即使同一 unit 的另一项已知为 disabled/inactive，也不会将它列入 activation 修复，其他状态完整的 unit 仍按原合同处理。自定义 unit root 未查询宿主、launchd 或缺失 unit 等未查询情况不会被补成 unknown。

### 已退役 AI Advice 的生产清理

当前 service bundle 不再渲染 AI 外部证据 Collector。升级前已经安装的 Collector
service/timer 会成为 drift 中的 extra unit；只有在取得生产服务变更授权后，才可通过受控
reconcile 停用并移除。源码升级不会自动清理历史 Advice/外部证据文件，也不会删除通用
DeepSeek 逻辑凭据。运行数据清理与密钥删除必须分别授权，详见
`docs/AI_DECISION_ADVICE_DESIGN.md`。

传入 `--deploy-user "$DEPLOY_USER"` 后，渲染出的 systemd unit 会包含：

```ini
User=<deploy-user>
Environment="HOME=/home/<deploy-user>"
Environment="OM_RUNTIME_ROOT=/var/lib/options-monitor"
```

示例中的两处 `<deploy-user>` 都代表传给 `--deploy-user` 的服务器运行用户。如果实际 HOME 不在 `/home/<deploy-user>`，再传 `--deploy-home <path>`。如果不传 `--deploy-user` 且未设置 `OM_DEPLOY_USER` / `DEPLOY_USER`，systemd unit 不会写 `User=` / `HOME=`。

自动升级 timer 也会以该用户运行。systemd 系统级 service 的重启需要 root 权限，因此渲染出的 `service.profile.json` 会把长期 trade-intake / Feishu WS 重启策略标记为 `sudo -n systemctl restart ...`。请给部署用户配置最小 sudoers 授权：

```sudoers
liuxie ALL=(root) NOPASSWD: /bin/systemctl restart options-monitor-trade-intake.service
liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl restart options-monitor-trade-intake.service
liuxie ALL=(root) NOPASSWD: /bin/systemctl restart options-monitor-feishu-ws.service
liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl restart options-monitor-feishu-ws.service
```

如果服务器上的 `systemctl` 只有其中一个路径，只保留对应那一行即可。

安装前先跑只读 preflight：

```bash
./om service preflight \
  --runtime-root "$RUNTIME" \
  --env-file "$ENV_FILE" \
  --config-us "$RUNTIME/config.us.json" \
  --config-hk "$RUNTIME/config.hk.json" \
  --accounts lx sy
```

preflight 会检查 env path 是文件还是目录、runtime root / locks / output_accounts / output_shared 权限，以及 runtime config 是否带 `_generated` 元数据。

安装：

```bash
sudo cp /tmp/options-monitor-service/systemd/*.service /etc/systemd/system/
sudo cp /tmp/options-monitor-service/systemd/*.timer /etc/systemd/system/
# 保留每个 unit 的凭据绑定目录；必须先安装再启动消费者。
while IFS= read -r source; do
  relative="${source#/tmp/options-monitor-service/systemd/}"
  sudo install -D -m 0644 "$source" "/etc/systemd/system/$relative"
done < <(find /tmp/options-monitor-service/systemd -type f -name zzzz-secret-credentials.conf -print)
sudo mkdir -p "$RUNTIME"
cp /tmp/options-monitor-service/service.profile.json "$RUNTIME/service.profile.json"
sudo systemd-analyze verify /etc/systemd/system/options-monitor-*.service
sudo systemctl daemon-reload
sudo systemctl enable --now options-monitor-tick-us.timer
sudo systemctl enable --now options-monitor-tick-hk.timer
sudo systemctl enable --now options-monitor-auto-close-us.timer
sudo systemctl enable --now options-monitor-auto-close-hk.timer
sudo systemctl enable --now options-monitor-projection-verify.timer
sudo systemctl enable --now options-monitor-runtime-status.timer
sudo systemctl enable --now options-monitor-trade-intake.service
sudo systemctl enable --now options-monitor-feishu-ws.service
```

Linux 定时器每 15 分钟执行一次。启用质量监控时，常规质量刷新在每小时的第 00、15、30、45 分钟运行，运行状态检查在第 05、20、35、50 分钟运行，均使用 UTC。启动或重新启用 timer 后，首次运行等到下一个预定时刻。停机期间错过的时刻不补跑。


`service render` 的 `commands.enable` 只为已有 `[Install]` 的选定 service 生成启用建议；drift 的缺失长期 service 人工建议也检查预期 unit 内容。`options-monitor-trade-intake-heartbeat.service` 由对应 timer 触发，不单独 `enable`；凭据初始化 oneshot 自带 `[Install]`，仍可启用。

渲染的 `options-monitor-trade-intake.service` 通过 `OnFailure=options-monitor-trade-intake-alert.service` 处理终止态；告警 unit 是按需触发的 oneshot，不单独 `enable`。它运行 `./om run service-failure-alert`，从生成的 runtime config 选择现有通知路由并记录发送结果。安装新模板及其凭据 drop-in 后仍需按受控部署流程执行 `daemon-reload`；仅更新仓库源码不会改变已安装 unit。

如果 render 时传了 `--include-feishu-agent-credential`，先确认加密凭据已经存在，再安装 helper 和 drop-in：

```bash
sudo test -f /etc/credstore.encrypted/pm-feishu-agent-app-secret
sudo test -f /etc/credstore.encrypted/om-feishu-holdings-app-secret
sudo install -D -m 0755 \
  /tmp/options-monitor-service/systemd/libexec/options-monitor-materialize-feishu-agent-credential \
  /usr/local/libexec/options-monitor-materialize-feishu-agent-credential
while IFS= read -r source; do
  relative="${source#/tmp/options-monitor-service/systemd/}"
  sudo install -D -m 0644 "$source" "/etc/systemd/system/$relative"
done < <(find /tmp/options-monitor-service/systemd -type f -name zzzz-feishu-agent-credential.conf -print)
sudo systemctl daemon-reload
sudo systemctl enable --now options-monitor-feishu-agent-credential.service
sudo systemctl show --property=Result --value options-monitor-feishu-agent-credential.service
```

最后一条必须输出 `success`。不要在 shell 中解密或回显 credential store 内容。

如果 render 时传了 `--include-auto-upgrade`，再启用升级 timer：

```bash
sudo systemctl enable --now options-monitor-upgrade.timer
```

`service` 和 `update` 命令未传 `--repo-root` 时，使用调用入口的仓库路径并保留符号链接。
例如从其他目录执行 `/opt/options-monitor/current/om service drift`，单元和 profile 仍引用
`/opt/options-monitor/current`。`service render` 的默认仓库路径也来自调用入口，不再使用当前工作目录。
管理其他 checkout 或实例时，显式传入 `--repo-root` 和对应的 `--runtime-root`；实例归属检查保持严格。
已被旧命令改成具体 release 路径的单元，仍需显式指定正确的链接路径，先预览，再按受控流程确认并读回。

对于原先把 credential unit 放在 `/usr/lib/systemd/system/` 的存量主机，升级到首个包含此能力的 release 后需要做一次显式收编：

```bash
./om service drift --runtime-root "$RUNTIME"
./om service drift --runtime-root "$RUNTIME" --confirm
./om service drift --runtime-root "$RUNTIME"
```

第一条应显示 `legacy_feishu_agent_credential_inferred`；第二条会把 unit 收编到 `/etc/systemd/system/`、补齐 helper/drop-in 并把显式 opt-in 写回 profile；第三条应返回 clean。首次升级进程是由旧 release 启动的，但切换 release 后的这次 reconcile 以子进程调用**新 release 自己的 `om service drift --confirm`**，因此新 release 才提供的收编逻辑会生效；切换**之前**的准备步骤（env 分析、config 重建、凭据物化）仍由旧 release 执行。收编完成后，后续手动和 06:10 自动升级都会从 profile 保留该意图并自动 reconcile。在仍需要回滚到不识别新 profile 字段的旧 release 期间，保留 `/usr/lib/systemd/system/` 下的 legacy unit；drift 不会自动删除它。

`options-monitor-auto-close-us.timer` 每天纽约时间 00:07、`options-monitor-auto-close-hk.timer` 每天香港时间 00:05 检查到期持仓，含周末；systemd 使用 IANA 时区与 `Persistent=true`，自动随美股夏冬令时调整；另有仅用于到期维护的 `OnBootSec=2min`，让重启前已触发但中断的尝试按原预算恢复。Persistent 记录触发时间，不是成功完成标记。服务入口为 `scripts/auto_close_schedule.sh --market us|hk --config <runtime JSON> --accounts <允许账户> --runtime-root <runtime> --apply --yes`。它复用项目 Python selector，仅检查市场时钟与调度 checkpoint，真正到点才调用原 `./om option-positions auto-close-expired --apply --yes --quiet`。人工维护命令没有新增日期门禁或自动重试。这里使用 `--yes` 是因为非交互服务的高风险写入仍须显式确认并输出 `audit_id`。

launchd 没有每任务 IANA 日历时区；对应 plist 使用每分钟日历唤醒与 `RunAtLoad=true`，由同一个入口按市场时钟决定是否执行。未到点、已经成功或用尽尝试时不会读取持仓、加载业务配置、创建运行报告或发送通知；这不是每分钟扫描期权。首次没有 checkpoint 时补跑最近一次应执行日期；停机数日只补一次最近到期维护，原 owner 扫描所有积压的未关闭持仓。时钟回退不会倒退 cursor 或重置预算。服务要求 runtime 的父目录已由安装环境建立；每次保存 checkpoint 都同步文件及从其所在目录到 runtime 父目录的目录链，同步失败不启动维护子进程，避免重启后丢失尝试预算。

每市场、规范化配置路径、账户范围各自记录最多三次执行尝试，失败后至少等五分钟。每次 600 秒包含等待原全局维护锁的时间；同 scope 锁竞争不消耗尝试。checkpoint 位于 `output_shared/state/auto_close_schedule/<scope hash>.json`，启动业务前持久化尝试数；崩溃留下的 running claim 至少等启动后 15 分钟才重试。状态损坏停止执行，不能当作首次运行重置。systemd 使用 `RestartSec=300`、`RestartPreventExitStatus=2 78` 与四小时最多 12 次服务启动，额外约束尚未写入 claim 的启动故障；三次业务尝试耗尽后等下个日历日期。

子进程保留 native job 的进程组；超时或取消先终止并回收直接子进程，退出后由 systemd control-group 或 launchd 同组清理处理余下进程。此调度入口用于 native 服务监督，不保证手动 shell 中 SIGKILL 后的孙进程清理。无变更、缺终结证据，以及仅回执发送失败不会触发业务重试；实际关闭/失败仍沿用原回执策略，成功退出不等于 `delivery_confirmed`。进程崩溃时既有发送与回执落盘之间仍可能存在不确定窗口，不能据此承诺通知恰好一次。

入口按 runtime config 的 `_generated.market` 过滤 open lots；`grace_days=1` 的到期 +1 天 cutoff 按标的市场本地日期计算。满足宽限期并通过既有前置校验的短仓 Put/Call 在维护入口进入 assignment review；当前或到期后的 spot 不能证明到期未指派，入口不补取报价。终结确认仍由既有 broker close anchor、完整冻结结算观察和结算流程完成，见 [账本到期与交割生命周期](LEDGER_ARCHITECTURE.md#到期与交割生命周期)。采用新调度前须部署包含该安全约束的版本；实际服务变更仍须单独批准、预览、读回及回滚准备。
`options-monitor-projection-verify.timer` 每天北京时间 09:30 运行一次 `./om option-positions verify-projection --mode auto`，用于校验 `trade_events -> position_lots` 并复用 checkpoint。
`options-monitor-tick-us.timer` 使用 `OnCalendar=Mon..Fri *-*-* 09..16:00/10:00 America/New_York`，按美东时间 10 分钟整数边界唤醒。
`options-monitor-tick-hk.timer` 使用 `OnCalendar=Mon..Fri *-*-* 09..16:00/10:00 Asia/Hong_Kong`，按香港时间 10 分钟整数边界唤醒；是否真正扫描/通知仍由 `tick-cron` scheduler 的 run points 决定。
`options-monitor-upgrade.timer` 只有在 render 时传了 `--include-auto-upgrade` 才会生成；它每天北京时间 06:10 检查最新 release tag，发现可升级版本后会从本机 git cache materialize 目标 release、创建 `.venv`、安装 runtime/server 依赖、校验 `./om --version --json`、`./om --schema` 和 tick 运行解释器，再切换 `/opt/options-monitor/current` 并写入 `upgrade_status.json`。默认 cache root 是 repo symlink 同级的 `_cache/`，也可用 `OM_UPGRADE_CACHE_ROOT` 或 `--cache-root` 覆盖；`_cache/git/options-monitor.git` 首次 mirror clone，后续增量 fetch，依赖下载缓存复用 `_cache/uv` / `_cache/pip`。release 目录不保留 `.git`，所以升级检查和下一次升级会在需要时从 git cache 读取 remote 与 release tags。依赖安装默认 `OM_UPGRADE_INSTALLER=auto`，会优先使用宿主机已安装的 `uv`，并把当前运行中的 Python 3.12+ `sys.executable` 传给 `uv venv --python`；uv 不可用或 auto 模式失败时回退 pip。升级流程不会自动安装 uv；可用 `OM_UPGRADE_INSTALLER=pip|uv` 强制选择。只配置 `PIP_INDEX_URL` 时会自动映射给 uv 的 `UV_INDEX_URL`。

### OpenD weekly upgrades

由 OM 的 `market-opend` 插件检查富途官方 Ubuntu x86_64 包。Linux systemd
部署可通过 `om service install` 或 `om service render` 的
`--opend-upgrade-unit` 显式选中一个或多个现有 OpenD unit。使用实际部署的
unit 名称，单实例可使用 `options-monitor-opend.service`，多实例按实际账号
标签选取。原生 timer `options-monitor-futu-update.timer` 每周日
北京时间 10:00 触发。错过该时间不补跑，切换只能在 10:00–10:19 开始。
启用时按对应的 service 预览、安装、启动流程核对变更及 timer 的运行状态。

每个选中 unit 应与升级 oneshot 使用同一非 root 部署用户。unit 的
`WorkingDirectory` 应指向各自应用目录下的 `current` 相对软链接，其目标应为
`Futu_OpenD_<version>_Ubuntu18.04`。各实例使用独立的版本目录、回环 API
端口，以及版本目录之外的 `FutuOpenD.xml` 和登录状态。启动入口必须使用这些
持久配置。部署用户需要写入各实例应用目录，且只需获准通过非交互式 sudo
重启所选 unit。这些前置权限由部署方配置。

安装或启用前，可用部署用户运行只读预览。下面以默认单实例 unit 为例：

```bash
./om service opend-upgrade --runtime-root /var/lib/options-monitor \
  --unit options-monitor-opend.service
```

确认运行时，首轮会对当前进程、端口、行情和交易登录状态取证。有新版时先准备
全部目标包，再逐个切换相对链接、重启和验收。切换失败时按逆序尝试恢复已切换
实例，并分别记录回滚验证结果。旧版本目录保留。失败后保留的候选目录须由部署
方检查，再决定如何处理。

每轮确认运行将结果写入 runtime root 的 `opend_upgrade_status.json`，并在
`journalctl -u options-monitor-futu-update.service` 输出回执。安装或渲染时可显式
加 `--opend-upgrade-send-receipt`，使用当前 OM 配置的飞书机器人收件人发送，
并持久化投递结果。该方式需要已安装的飞书插件及有效出站配置。文件状态
`unconfirmed` 表示投递结果未知，同一轮不会自动重发。

### 升级后 OpenD 就绪门禁

`src/application/service_upgrade.py::_post_upgrade_service_health` 是升级、补偿和回滚共用的健康门禁。systemd 服务检查保持单次；OpenD 端点按 5 秒间隔等待端口及行情、交易登录就绪，端口开放本身不算健康。

每端点默认预算 300 秒。从 profile 的 `config_paths` 指向的运行配置读取有限正数 `watchdog.retry_timeout_sec`，取候选最大值与 300 秒的最大值，再截到 600 秒。无效值不提高预算；缺少或无效 host/port 立即返回 `OPEND_ENDPOINT_MISSING`，不等待。

端口重试与外层登录重试共享单调时钟截止时间，每次只获得剩余预算。watchdog 命令使用 `--required-capability both --retry-enabled --retry-interval-sec 5`，不带 `--ensure`；子进程 timeout 为剩余预算向上取整加 35 秒。失败不重启 OpenD，也不增加其他只读查询的等待。

门禁从完整 stdout/stderr 中解析最后一个 JSON 对象，允许 SDK 连接日志；只有命令成功且 JSON 的 `ok` 明确为 true 才通过。缺失/无效 JSON、非零返回码或超时均失败。每端点仅保留末次结果及 `attempts`、真实 `waited_seconds`、`retry_budget_seconds`；截断时另记原预算，`checks`/`failed_checks` 反映终态。

隔离回归见 `tests/unit/test_service_upgrade_opend_gate.py`，覆盖端口/登录延迟、预算耗尽、缺端点、长输出、无效配置及内外重试共享预算。真实升级验收须核对目标版本、有效服务配置和最终回读，源码测试不能代替。

两端点默认最坏等待约 10 分钟，配置提高预算后最多约 20 分钟，另加子进程基础余量；补偿事务可能再次等待。所有非 ok 均有界轮询，需人工处理的错误也可能延迟到预算用尽。目标主机如覆盖 systemd 启动超时，应一并核验。

成功升级收尾自动执行共享依赖 venv 保留策略。顶层 YAML `runtime.upgrade_keep_venvs` 默认 `2`，
保留当前加最近两个其它缓存；仍被保留 release 引用的 venv 额外受到保护。`0` 可关闭额外近期保留。
只有 cache root 下 `venvs/` 的直接 16 位哈希目录可能被清理，不会触碰其它缓存、release 或运行数据。
清理失败不回滚升级，删除路径及文件字节数写入 `upgrade_status.json.post_upgrade_venv_cleanup`。
完整配置和边界见 [配置契约](../CONFIGS.md#升级共享-venv-保留数)。

升级后的 release 清理默认 dry-run：

```bash
./om service cleanup \
  --repo-root /opt/options-monitor/current \
  --releases-root /opt/options-monitor/releases \
  --cleanup-downloads \
  --cleanup-pip-cache
```

输出会列出当前 active release、保留 release、待删除旧 release、缓存目录和预计释放空间。默认至少保留 2 个 release（当前版本 + 最近一个回滚版本）；真正删除必须加 `--confirm`。清理边界固定为旧 release 和显式允许的缓存，不会删除 `$RUNTIME`、SQLite、`output_shared` / `output_runs`、locks、runtime config、用户 overlay config、当前 active release 或回滚 release。可选项包括 `--include-apt-cache`、`--journal-vacuum-size 64M`、`--cleanup-downloads`、`--cleanup-pip-cache`。

正常升级成功后默认自动清理旧 release，无需再传清理开关：

```bash
./om update apply \
  --repo-root /opt/options-monitor/current \
  --runtime-root "$RUNTIME" \
  --confirm
```

后置清理只在升级成功、symlink 已切到目标 release、runtime config rebuild/validate 成功、active release 可确认且至少保留 2 个 release 时执行。默认保留当前版本及版本号最高的另一个 release，并额外保护本次升级前实际运行的 release。含历史状态或未知归属的目录沿用原保护规则，保留数可能超过 `--cleanup-keep-releases`（默认 2）。仅清理符合既有规则的旧 release 和 `_downloads`，不清理运行数据、日志或 pip 缓存；随后共享 venv 清理仍保护所有保留 release 的引用。

预览列出后置清理操作但不会删除；确认升级并通过本次服务切换检查才执行。升级失败或回滚不会触发后置清理。清理失败不回滚已成功的升级，结果单独记录在 `upgrade_status.json.post_upgrade_cleanup`；正常清理回执包含删除路径和文件字节数，文件字节数不等同于磁盘实际空闲增量。`--cleanup-after-upgrade` 保留兼容，但已不再需要。Bot 将清理选项冻结到预览对应的待确认操作；缺少该字段的旧待确认操作维持原先不自动清理的约定。

使用 `--no-restart-services` 时跳过 release 后置清理，保留可能仍被旧进程使用的目录；回执为 `status=skipped`、`reason=service_restart_required`。

此默认行为由发起升级的控制器执行；安装本版本不会改变尚在运行的旧控制器，从新版本发起的后续升级才采用新默认。确认升级时 `--repo-root` 必须是 current symlink 字面路径；如果传成真实 release 目录，会 fail fast，不会先 clone 到错误的 `releases/releases` 结构。

### 受控升级、回滚与跨界迁移

`update`、`service`、`secrets` 等运维子命令不在 `./om --schema` 根清单中，参数以 `./om <cmd> <subcmd> --help` 为准：

- `update check`、`update verify`、`service status` 不执行升级、不接受 `--confirm`；其中 `service status` 为只读检查，而 `update check` 与默认 `update verify` 在源码实例上查询最新版本时可能联网并创建/刷新本地 Git 升级缓存，跳过远端版本查询须对 `update verify` 追加 `--no-check-latest`。
- `update apply`、`update rollback`、`service drift`、`service cleanup` 默认预演（dry-run），须先核对目标实例、目标版本与预演输出，获用户明确确认后再追加 `--confirm` 执行。
- 凭据管理见 [SECRET_STORAGE.md](SECRET_STORAGE.md)（其中 `secrets set`/`rotate` 在可见终端双输确认后直接写入，无 dry-run 预演；`secrets delete` 须加 `--confirm`）。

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

检查：

```bash
./om service status --profile-path "$RUNTIME/service.profile.json" --include-service-status
./om service drift --runtime-root "$RUNTIME"
./om status --profile-path "$RUNTIME/service.profile.json" --json
./om option-positions store inspect --config config.us.json
./om option-positions --data-config "$RUNTIME/portfolio.runtime.json" verify-projection --mode full
```

线上查 runtime 时优先带 profile path；如果直接用 `config_key`，确保当前 shell 带上 `OM_RUNTIME_ROOT=$RUNTIME`，否则会读 repo 下默认 runtime。

## 4. Mac: launchd

推荐 runtime：

```bash
REPO="$HOME/workspace/options-monitor"
RUNTIME="$HOME/Library/Application Support/options-monitor"
ENV_FILE="$RUNTIME/options-monitor.env"
mkdir -p "$RUNTIME" "$RUNTIME/logs" "$RUNTIME/locks"
test -f "$ENV_FILE" || install -m 600 configs/examples/options-monitor.env.example "$ENV_FILE"
$EDITOR "$ENV_FILE"
```

渲染：

```bash
cd "$REPO"
./om service render \
  --target launchd \
  --repo-root "$REPO" \
  --runtime-root "$RUNTIME" \
  --env-file "$ENV_FILE" \
  --markets us hk \
  --accounts lx sy \
  --config-yaml "$RUNTIME/config.yaml" \
  --config-us "$RUNTIME/config.us.json" \
  --config-hk "$RUNTIME/config.hk.json" \
  --include-feishu-ws \
  --output-dir /tmp/options-monitor-service
```

launchd 不读取 shell profile。渲染器会把 `OM_ENV_FILE=$ENV_FILE` 写入 plist，CLI 启动后再从该 env file 读取 Feishu Bot、holdings 和 inbound audit 配置。

安装：

```bash
mkdir -p "$HOME/Library/LaunchAgents"
cp /tmp/options-monitor-service/launchd/*.plist "$HOME/Library/LaunchAgents/"
cp /tmp/options-monitor-service/service.profile.json "$RUNTIME/service.profile.json"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.tick-us.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.tick-hk.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.auto-close-us.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.auto-close-hk.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.projection-verify.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.runtime-status.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.trade-intake.plist"
launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/com.options-monitor.feishu-ws.plist"
```

launchd 的日历时间按 Mac 本机时区执行；要等价于北京时间 09:00 / 09:30，Mac 的系统时区需要设为中国标准时间或等价时区。

检查：

```bash
./om service status --profile-path "$RUNTIME/service.profile.json" --include-service-status
./om status --profile-path "$RUNTIME/service.profile.json" --json
```

## 5. OpenD / Futu 前置条件

使用 `service render --include-opend` 且未显式指定 `--opend-root` 时，OpenD 计划读取全部选定市场的配置，并汇总各市场账户的 `futu.opend_root`。缺失、解析失败或同一账户的 root/host/port 跨市场冲突会直接报错，不会退回默认单实例。配置中没有本地 OpenD root 时，请明确指定 `--opend-root` 使用单实例；已记录 root 且未绑定账户的旧单实例 profile 保留该 root；绑定账户的单实例仍以配置为准。

可以同时包含托管本地 OpenD 和连接远端 OpenD 的账户；未配置 root 的账户不生成本地 unit。对于仍在 profile 账户范围内、此前已托管的账户，root 丢失会阻止 `service drift --confirm`，并保留原有 unit 和 profile。先补全配置，再重新预览和确认修复。

多实例生成时，账户标签必须生成不同的托管 OpenD 身份。例如 `a_b` 和 `a-b` 会生成相同的 systemd 服务名与 launchd label，系统会在写入服务定义或 profile 前报错；应选用生成身份不同的账户标签。既有命名规则、配置推导的单实例及显式 `--opend-root` 单实例行为保持不变，系统不会自动重命名账户或迁移服务。

默认部署不托管 OpenD 进程；启用 `--include-opend` 可以生成托管服务定义。部署前必须确认：

- Linux 机器能连接可用 OpenD host/port，或本机已运行 OpenD。
- Mac 机器的 OpenD 登录状态稳定，launchd 服务能访问同一端口。
- canonical runtime config 中所选账户的 `account_settings.<account>.futu.host` / `port` 指向正确地址；跨 US/HK render 时两边必须一致。
- OpenD Telnet 已启用，`FutuOpenD.xml` 中应包含 `telnet_ip=127.0.0.1`、`telnet_port=22222`。
- 手机验证码需要通过 Telnet 提交；提交后 `program_status_type=READY`，且 `qot_logined=true`、`trd_logined=true`。

检查 OpenD readiness：

```bash
./om healthcheck --config-key us --accounts lx sy --opend-telnet-host 127.0.0.1 --opend-telnet-port 22222
```

`healthcheck` 会分别输出 `opend_quote_readiness_<endpoint>` 与 `opend_broker_readiness_<account>_<endpoint>`，并把两类 capability 投影回既有 `opend_readiness*` aggregate。账户 primary 只依赖对应 broker readiness；legacy aggregate 则在任一 required capability 失败时 fail closed。Telnet 未监听不会替代 OpenD API readiness，但会明确提示手机验证码无法通过 Telnet 提交。

## 6. 切换旧数据

如果旧 runtime 里已有真实数据，先安排维护窗口并停掉所有可能写 ledger 的
tick / trade-intake / auto-close / inbound Control 进程。源库和目标 runtime 都必须
保持停写，直到完整性检查结束。只停 timer 不够：还要停已经运行的 service 和人工
CLI writer；恢复时只恢复迁移前原本启用或运行的 unit。

仓库使用 SQLite WAL。禁止只 `cp option_positions.sqlite3`：未 checkpoint 的提交可能
仍在 `-wal`，而且裸复制会静默覆盖目标库。下面使用 SQLite backup API 生成一致快照，
并在目标已存在时 fail closed；需要系统已安装 `sqlite3` CLI：

```bash
(
  set -euo pipefail
  umask 077

  OLD_RUNTIME=/path/to/old-runtime
  NEW_RUNTIME=/var/lib/options-monitor
  OLD_DB="$OLD_RUNTIME/output_shared/state/option_positions.sqlite3"
  NEW_STATE_DIR="$NEW_RUNTIME/output_shared/state"
  NEW_DB="$NEW_STATE_DIR/option_positions.sqlite3"
  STAGED_DB="$NEW_STATE_DIR/option_positions.sqlite3.migrating"

  test -f "$OLD_DB"
  mkdir -p "$NEW_STATE_DIR"
  test ! -e "$NEW_DB"
  test ! -e "$STAGED_DB"

  sqlite3 -readonly "$OLD_DB" ".backup '$STAGED_DB'"
  test "$(sqlite3 -readonly "$STAGED_DB" 'PRAGMA integrity_check;')" = "ok"
  mv -n "$STAGED_DB" "$NEW_DB"
  test ! -e "$STAGED_DB"
  test -f "$NEW_DB"
)
```

源库保持不动，作为回退证据。若 `sqlite3` 不可用、目标库已存在、integrity check
不是 `ok` 或移动没有产生目标文件，应停止迁移，不要改用裸复制。

迁移后在恢复任何 writer 前，只用 canonical store 诊断：

```bash
./om option-positions store inspect \
  --config "$NEW_RUNTIME/config.us.json" \
  --runtime-root "$NEW_RUNTIME"

./om option-positions verify-projection \
  --runtime-root "$NEW_RUNTIME" \
  --mode full
```

如果 `store inspect` 报告 active DB 为空但 legacy DB 有数据，或 event / lot 数量与源库
不一致，或 projection verify 不是 `ok`，先处理迁移，不要重建、不要让服务带着双库
并行状态启动。

## 7. 安全边界

- `service render` 只渲染文件，不安装、不启动。
- `runtime_status` / `service status` 是只读诊断。
- `tick --no-send` 会写本地 runtime，但不发通知。
- `auto-close-expired --confirm` 会写持仓账本并可能发回执；上线前先跑 `--dry-run`。服务化非交互运行使用 `--apply --yes`。
