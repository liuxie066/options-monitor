# options-monitor 配置契约

本文只定义配置事实源、生成链路和迁移边界。字段与操作示例见 [Configuration Guide](CONFIGURATION_GUIDE.md)。

## 权威模型

```text
src/application/config_defaults.py::DEFAULT_CONFIG
  + config.yaml
  -> om config build / build-bot
  -> generated runtime snapshots

env-file
  -> machine settings, write gates, and explicit credential compatibility

Keychain / systemd credentials
  -> registered runtime secrets
```

env-file 不是合并进生成快照的配置层；它在进程启动或工具执行时装入有效环境，
生成 JSON 不复制 secrets。

| 层 | 用途 | 是否人工编辑 |
|---|---|---:|
| `DEFAULT_CONFIG` | 系统默认值 | 否 |
| `config.yaml` | accounts、markets、symbols、非 secret override | 是 |
| env-file | 非秘密本机设置、写入开关；长桥及显式兼容凭据见下文 | 是，且不提交 |
| `config.us.json` / `config.hk.json` | 市场运行快照 | 否，由 build 生成 |
| `resolved/config.bot.json` | Bot 运行快照 | 否，由 build-bot 生成 |
| `portfolio.runtime.json` | 少数 external holdings env 名兼容 | 通常不需要 |

生成后的 runtime JSON 是“本次运行读取的快照”，不是另一套 authoring source。不要一边编辑 `config.yaml`，一边手改 JSON。

配置 section 的兼容归一化统一由 `src/application/config_sections.py` 持有。
标的列表读取与写入共用同一行归一化实现；portfolio 归一化也由生成器和运行消费者复用，
不依赖运行加载器的读取或验证缓存。保留旧 `market` 字段到 `broker` 的兼容及显式 `broker`
优先级，不改变市场身份校验；`config_loader.normalize_portfolio_broker_config` 保留为同对象导出。

`combo_yield`（及旧别名 `yield_enhancement`）与 `trade_intake.combo_reconciliation` 已退役，
不再由内置默认物化，也不再参与开仓扫描或事后自动/手动组合配对。
YAML 编写层与运行时 JSON 校验层均已收紧为阶段 2 硬报错 `CONFIG_ERROR`（含此前过渡期宽容的 `combo_yield: false` / `{enabled: false}` 与 `trade_intake.combo_reconciliation` 全 `off`）。
若历史或备份 `config.yaml` 仍含惰性关闭键，请直接从 `config.yaml` 显式移除后再构建。

同实例根目录已有兼容 `config.bot.json` 时，YAML 配置事务把它与 `resolved/config.bot.json` 一并列入预览、发布和失败补偿；配置入口成功后逐一回读。保留原默认路径优先级及显式路径消费者，避免发布新快照后仍消费旧开关；没有旧文件时不新建兼容副本。

人工维护监控清单使用 `om symbols list|add|rm|edit --market us|hk`；写命令默认预览，`--apply` 经既有配置事务发布 YAML、已配置市场和 Bot 的快照。无显式 `--config-yaml` 时，YAML 默认位置跟随当前运行目录（`OM_RUNTIME_ROOT`、用户记录、repo 回退）；显式 `--config-yaml` 可选择另一实例。外部 Agent 同样使用原生 `om symbols ... --json`（写操作须带预演返回的 `--expected-source-sha256`，详见根目录 `SKILL.md`）。两类入口不直接写生成的 JSON。

## 升级共享 venv 保留数

在 `config.yaml` 顶层配置：

```yaml
runtime:
  upgrade_keep_venvs: 2
```

默认值来自 `config_defaults.DEFAULT_CONFIG`。该值必须是非负整数，禁止布尔、字符串、浮点及 null；
`0` 表示只要求保留当前共享 venv，`2` 表示当前加最近两个其它 venv。它是实例级策略，不能写在
`markets.*.runtime` 下。修改后通过现有 `config build` 或配置事务生成快照，升级收尾从 service profile
指向的有效市场快照读取；多个市场的值不一致时跳过 venv 清理并在升级回执中记录错误。

每次成功升级在现有收尾阶段自动执行 venv 保留策略；release 后置清理默认启用（可用 `--cleanup-keep-releases` 调整保留数）。仍被保留 release 的 `.venv` 引用的缓存受到额外保护，保证回滚目标可运行，因此
实际保留量可能超过当前加 N 个；要回收这部分空间，先使用现有 release 清理移除不再需要的旧 release。
最近使用时间在共享 venv 准备成功时更新。清理范围限于升级 cache root 的 `venvs/` 内直接子级的
16 位小写十六进制目录，跳过软链接、临时构建目录及其它名称；不清理 git 缓存、release、共享输出、
账本或配置。删除路径、保留路径、逐目录结果和释放的文件字节数写入 `upgrade_status.json` 的
`post_upgrade_venv_cleanup`，也保留在升级 operations 中。释放字节是文件逻辑大小差值，非磁盘块空间保证；
清理失败记录警告而不改变已经成功的升级状态。

## `config.yaml`

稳定约定：

- 顶层 `accounts` 定义账户及类型；
- `markets.us` / `markets.hk` 选择该市场的账户和 symbols；
- symbol 使用规范代码，例如 `NVDA`、`0700.HK`、`9992.HK`；
- per-symbol 策略 override 放在 `markets.<market>.overrides.<symbol>`；
- US 调度 override 放在 `markets.us.schedule`，例如通过 `gates` 设置北京时间截止点；
- YAML 中使用 `covered_call`，生成的内部 runtime / CSV / trace key 仍可能是 `sell_call`；
- 普通 `sell_put` / `covered_call` 的 `max_abs_delta` 省略默认均为 `0.35`；symbol 显式配置优先，显式 `null` 关闭该门槛，有限 `[0,1]` 数字覆盖。旧配置省略字段也按方向启用默认，详见 [配置指南](CONFIGURATION_GUIDE.md#市场与-symbol-override)。
- `combo_yield`（及旧别名 `yield_enhancement`）已退役，不再用于新开仓或新组合配对；仅保留只读历史台账重放与在途持仓结案兼容；
- `portfolio_management.enabled` 是全局、默认关闭的 PM 集成开关，仅控制出金预留现金流读取及
  Holdings 开启时的非富途估值补充，不发送成交后持仓刷新请求；不要放在 `markets.*` 下；
- `portfolio.holdings.enabled` 控制指派后分布是否补充 PM Holdings 中明确为非富途来源的资产，
  默认关闭；账户资产取自配置的券商 provider，富途股票、现金/MMF 取自 OpenD。PM 的富途副本及同账户已直接读取的长桥镜像不重复计入。
  开启预览展示 PM 原始来源清单；开启后按账户自动纳入明确为非富途的资产，不保存券商批准名单；
- 旧 `trade_intake.holdings_sync.enabled` 保留兼容读取，仅启用上述读取；输出
  `TRADE_INTAKE_HOLDINGS_SYNC_DEPRECATED` 提示，与新键同时配置仍拒绝；旧队列、重试、超时和状态目录参数不再生效；
- account label 在 trim + lowercase 后必须唯一；账户隔离、ledger scope 和报告归属都依赖该标识；
- 持仓建议（`position-advice`）已内置于 OM，默认 `close_advice.enabled: false`；显式启用 `close_advice.enabled: true` 后，CSP 和 CC 每次只运行一个止盈版本。
  新旧配置省略 `policy_version` 时均使用 `v4`。YAML 写在 `features.close_advice.policy_version`，
  运行配置对应 `close_advice.policy_version`。显式设为 `v3` 可回退，历史报告保留封存时的版本和结论。
  `quote_source` 和 `max_items_per_account` 的含义不变。初始阈值见[止盈契约](docs/CLOSE_ADVICE_CONTRACT.md)。
- 旧 `notify_levels`、`max_spread_ratio`、`strong_remaining_annualized_max`、
  `medium_remaining_annualized_max` 和 `quote_max_age_sec` 不再影响决策，
  验证器只输出迁移警告；
- secrets、token、Feishu credential 和 Agent write gate 不进入 YAML。

`POP` 等已知别名在生成 runtime 时按共享标的身份转为规范代码；symbols 与 override 键也按该身份匹配。同一列表或 override 映射中出现多个指向同一标的的项会报错，不按顺序覆盖或合并。构建不改写源 YAML；编辑已有标的会保留原始列表拼写及 override 键，新增标的使用规范代码。

当前示例：

- `configs/examples/config.yaml.example`
- `src/application/config_defaults.py`

Close Advice 详细固定规则见
[Close Advice Contract](docs/CLOSE_ADVICE_CONTRACT.md)。

### 消息渠道

飞书（`feishu`）与微信（`wechat`）传输实现均已随 OM 内置（`src/adapters/feishu/` 与 `src/adapters/wechat/`），同时提供收信和发信能力（仅飞书长连接入站按需安装可选 SDK `lark-oapi`，见 [Install](docs/INSTALL.md#可选消息渠道)）。配置只在根层
`channels.feishu` / `channels.wechat_clawbot` 定义，并复制到市场与 Bot 生成快照；
不使用服务配置或环境变量作为第二套启停开关。每个渠道有三个布尔值：
`enabled` 总开关、`receive_enabled` 收信及原会话回复、`notify_enabled` 主动通知。
显式 `channels` 中省略的渠道和字段均为关闭；安装或内置不等于启用。新初始化配置全部关闭。
旧配置无 `channels` 时保留原有显式调用和通知开关语义，不从凭据推断新渠道启用。

`notifications.enabled` 仍是主动通知总停止开关，不控制已授权的原会话回复。
主动通知可用 `notifications.routes` 按账户选择多个目标：

```yaml
channels:
  feishu: {enabled: true, receive_enabled: true, notify_enabled: true}
  wechat_clawbot: {enabled: true, receive_enabled: false, notify_enabled: true}
notifications:
  enabled: true
  routes:
    - id: feishu-main
      provider: feishu_app
      target: ou_example
      accounts: [your_account]
    - id: wechat-main
      provider: wechat_clawbot
      target: wechat:default:ops
      accounts: [your_account]
```

`accounts` 必须是已配置账户。route id 唯一，同账户的实际目标不能重复。
未配置 `routes` 保留旧单目标；显式 `routes: []` 不发送且不回退。
旧单目标发送失败或缺少配置也不会凭遗留凭据改投另一平台。
全局 OpenD 告警使用已配置账户的通知路由，相同实际目标只接收一次。
常驻监听器在通知尝试前读取绑定实例的最新通知授权；停用或删除目标会暂停旧失败任务，
恢复后仅续发原来明确失败的目标，不增加目标、不重新执行业务。
显式飞书 route 的 `target` 是实际接收 open_id；旧单目标仍使用
`OM_FEISHU_BOT_USER_OPEN_ID`。各目标独立保存冻结正文和回执，只重试明确失败的目标，
成功、已接受或结果未知的目标不自动重发。配置变更不会给既有事件新增目标或修改其冻结正文。
关闭渠道保留待处理记录，重新开启前须检查原有恢复预览。
`om channel configure` 仅切换开关时保持离线；提供 App ID、接收人、允许发送人或微信
目标时，进入既有连接设置预览及确认流程，不静默忽略参数。连接设置不覆盖显式多目标
`notifications.routes`，此时须单独配置路由。首次写入 `channels` 会保留同一运行目录
绑定的 service profile 中明确选择的另一收信渠道，并将该 profile 版本纳入确认摘要；
已有 `channels` 后只以根层开关为准，authoring 中明确关闭的收信选择优先。

微信既有通知绑定只在用户、群及会话身份均匹配时刷新 context token。允许发送命令的其他用户仍可在原会话收到回复，但不会改写定时通知接收人；变更接收人须走显式绑定流程。

### Portfolio Exposure 的 Holdings 来源配置

`portfolio.holdings.enabled` 是“全部指派后分布”的 PM 非富途资产补充开关，默认关闭。关闭时查询不读取 PM；开启时以账户配置的直接券商股票、现金与 OM 期权账本为基线，仅从 PM `holdings_scope=non_futu` 估值证据补充同账户非富途资产。PM 的富途副本及同账户已直接读取的长桥镜像不重复计入；其他 PM 现金只参与资产分布，不增加直接券商的期权资金覆盖。

开启前运行 `om config holdings set --enabled true` 预览。预检向 PM 读取完整原始 Holdings 切片的来源清单，展示每个账户的 broker 原文、`futu/non_futu/unknown` 分类、行数、纳入/排除数量与读取时间。成功读取且零合格行、无 unknown 和 unsupported 时为 `ready_empty`。来源清单用于解释数据，不保存为人工批准名单；开启后自动纳入同账户全部明确为非富途的资产，新增券商或来源名称变化不需要重新确认。

apply 仍需 `--confirm`、预览的源 SHA 与预览摘要，经现有配置事务生成 YAML、所有已配置市场快照和 Bot 快照、备份并读回。PM 失败、旧版响应、未知来源或估值质量不完整时禁止开启；关闭不依赖 PM。旧配置中的 `portfolio.holdings.approved_non_futu_brokers` 已退役，加载时忽略，重新配置 Holdings 时移除。配置只允许全局设置，不允许市场覆盖。

`portfolio_management.enabled` 还控制出金现金流读取，不能代替此开关。配置切换不执行交易、指派、账本、PM Holdings 或 Feishu 写入；生产配置发布与部署另行授权。

## 普通 CSP/CC 净价档位

同标的候选默认优先扩展2%的净交割价档位：CSP向最低净接货价以下、CC向最高净卖出价以上。`min_net_delivery_step_pct=0.02` 是领域策略有效参数，纳入策略身份；当前不新增YAML/runtime配置键或启用开关。CC既有 `min_strike_cost_multiplier` 成本底线与此不同，继续作为原准入条件。详细费用、缺失和排序合同见 [候选策略](docs/candidate_strategy.md#66-普通-cspcc-同标的净价档位)。

## 可选能力与长桥账户

行情和账户资产分别选择。`market_data.provider` 默认 `opend`，对应必需的 `market-opend` 行情插件；
长桥账户仍可使用 OpenD 行情，不要求切换行情来源。`portfolio.source` 的兼容默认仍为
`futu`；长桥或富途/长桥混合账户须设置 `auto`，按账户类型路由，显式来源与类型冲突时报错。

`market-opend`、`broker-futu` 与 `broker-longbridge` 均已随 OM 核心内置，无需单独安装券商或行情插件；其中富途使用核心依赖 `futu-api`，长桥账户在启用时按需安装固定版本的可选 SDK `requirements/longbridge.txt`（`longbridge==5.3.0`，安装或启用可选 SDK 不改账户映射或权限）。当需要通过长桥网关实际调用 SDK 加载实时资产而可选长桥 SDK 缺失或版本不匹配时，会在创建连接前返回不可用并提示按 `requirements/longbridge.txt` 安装（不能把未知持仓、现金或容量当作零）；既有合规本地账户缓存命中、富途行情分析和历史读取不受影响。

YAML 示例（凭据值只放所选实例的 env-file）：

```yaml
market_data:
  provider: opend
portfolio:
  source: auto
portfolio_management:
  enabled: false
accounts:
  lb:
    type: longbridge
    longbridge:
      account_id: "YOUR_LONGBRIDGE_ACCOUNT"
      credentials_env_prefix: OM_LB
      region: ap
      trd_env: REAL
      credential_binding_sha256: "<离线预览产生的64位小写十六进制指纹>"
markets:
  us:
    accounts: [lb]
    symbols: [NVDA]
```

长桥依赖单独安装，见 [Install](docs/INSTALL.md#可选-pm-与长桥依赖)。适配器仅支持 AP
数据中心的 REAL 账户，读取 `stock_positions` 与 `account_balance`；AP 账户可有 US/HK
证券，数据中心与证券市场是两个维度。不支持 US 数据中心、模拟账户、下单或成交同步。
旧账户 CLI 可编辑、移除或链接已在 YAML 定义的长桥账户；新增长桥映射在 YAML 配置后经
既有 build 生成，不把长桥账号填入富途数字 ID 字段。

环境变量为 `OM_LB_APP_KEY`、`OM_LB_APP_SECRET`、`OM_LB_ACCESS_TOKEN`（前缀由配置决定）。
长桥预览、资产读取与缓存指纹复验共用有效环境：`OM_ENV_FILE` 选择的 env-file 覆盖进程
环境，不把 secret 注入全局 `os.environ`；这是长桥显式环境凭据契约，不改变其他服务的
secret backend 策略。healthcheck 使用其所选的有效环境；内部调用显式传入 `environ`
时，该映射作为完整快照，不再叠加进程环境或另一个 env-file。
SDK 的 endpoint、模拟环境及日志路径 override 不受支持；有效环境或 SDK 实际继承的进程
环境出现这些非空 override 均拒绝连接，不能用 env-file 空值遮蔽进程 override。
长桥资产响应不回显唯一物理账号，`account_channel` 是账户类型。用户须明确确认这组
凭据属于配置的账号；在已设置 `OM_ENV_FILE` 或安全载入上述环境变量的解释器中运行离线预览：

```bash
./.venv/bin/python -m src.adapters.longbridge.gateway \
  --account-id YOUR_LONGBRIDGE_ACCOUNT --credentials-env-prefix OM_LB
```

此命令不连接券商、不载入 SDK、不修改配置，只返回绑定指纹及非 secret 的绑定说明。
确认账号后将 `credential_binding_sha256` 写入 YAML，经既有配置事务生成快照。指纹绑定
凭据、账号、数据中心和环境；读取与缓存消费均核验当前凭据，凭据变化或缺失使旧绑定
失效，重新确认并生成指纹后才可参与容量计算。证据明确标注用户绑定、`broker_echoed=false`，
不把用户填写的账号称为券商回显。缺失指纹可读取展示，但资金/覆盖不可用。

现金容量使用分币种 `available_cash`，保留负数，不使用融资、购买力，也不把冻结/待交收
现金当作可用资金。资产估值另用 `total_cash` 与其币种的证据，不把可用现金和总现金
重复相加。证券类型、可卖股数、身份、金额、完整性或时效不满足契约时保留明确缺口，
不填零或回退另一券商。期权持仓的完整合约身份尚未接入长桥，此类范围请求显式不可用。
`healthcheck` 验证长桥当前凭据绑定，资产 API 的实际可用性仍标为未验证（skipped），
不因离线绑定有效就报告真实账户已就绪。

PM 能力已内置于 OM（`src/adapters/pm`），内置与启用分开：默认关闭，关闭时 OM
不加载 PM 模块；配置 `portfolio_management.enabled: true` 才启用。若内置模块异常不可用，
PM 请求返回 `PORTFOLIO_MANAGEMENT_UNAVAILABLE`，不伪造空资产；其余能力不受影响。

## Symbol 并发配置

Symbol 扫描在受支持的 `scan-pipeline` 主线程中串行执行，以保留
`runtime.symbol_timeout_sec` 的可中断 deadline。以下旧键从配置合同中移除，且没有替代键：

- `runtime.pipeline_symbol_max_workers`
- `runtime.watchlist_max_workers`

出现任一键时配置验证会失败；迁移方式是删除该键。account 与 required-data prefetch
并发配置不受此变更影响。详细运行说明见 [Configuration Guide](CONFIGURATION_GUIDE.md)。

## 生成与验证

### 首次初始化与运行目录

首次安装使用 `om setup init`，日常修改从 `om` 菜单进入；详细操作见[首次运行指南](docs/GETTING_STARTED.md)。

- 普通引导显示平台默认目录，要求一个账户的富途数字 ID、REAL/SIMULATE 环境、用户标的与策略边界；CSP 必填 max strike，CC 必填 min strike。高级 `--output-dir` 可指定目录。
- 基本配置先预览再保存，通知与 Bot 默认关闭。通知、Bot、手动运行和服务分别选择与确认；重新进入引导保留已有 YAML，继续可选步骤。手动运行使用 `--force --no-send`，不受定时任务的运行时段限制。
- YAML 是 authoring source；市场及 Bot JSON 均由同一配置事务生成。已有配置变更绑定来源 SHA，确认期间源文件改变即拒绝；成功后回读快照与生成来源。
- 新建过程先生成并校验全部内容，再原子无覆盖发布。并发创建目标时拒绝覆盖；普通失败只清理本次创建且身份与内容均未改变的文件。强制终止或恢复失败会保留遗留目标供操作者核对。

#### 目录解析

用户级记录 `~/.config/options-monitor/runtime-root` 保存一行绝对目录。读取时要求非符号链接、当前用户拥有且不可被其他用户写入，并且目标包含 `config.yaml`。记录无效时报错，不静默读取另一实例；没有记录才允许兼容 repo 回退。

显式命令路径优先；一次人工命令选定的运行目录对嵌套读取保持一致，其后才是有效 `OM_RUNTIME_ROOT`、用户记录和 repo 回退。普通 env 默认从所选实例的 `options-monitor.env` 读取；显式 `--env-file` 或调用者的 `OM_ENV_FILE` 优先。菜单本身不保留某个实例自动加载的环境，每次子命令完成后恢复环境。底层 env 读取器不反向依赖运行目录解析器。

初始化只在记录不存在时创建记录；同值安全记录可复用，不同或不安全记录要求操作者先处理。已有文件不会被初始化覆盖。预览显示新记录的定位效果及更高优先级环境覆盖；不自动修改 shell profile。记录删除后回到兼容路径，目录移动后必须修复记录，系统不猜测用户意图。

#### 就绪和能力边界

`setup check` 检查离线配置及安装先决条件：缺失、过期或占位账户的市场快照阻断基本配置就绪；可选 Bot 状态分别报告。配置保存或离线检查通过，不代表 OpenD 已登录、凭据可读、模型可用、消息已投递或服务已运行。OpenD、实际扫描、消息和服务需要在目标环境分别授权与验收。

配置事务不操作服务、秘密存储或外部平台；交互流程将这些作为独立步骤并保留已完成结果。服务定义安装和服务启动分别预览确认，配置修改不会自动重启服务。

---

```bash
./om config validate --source yaml \
  --market us \
  --config-yaml config.yaml

./om config build --source yaml \
  --market us \
  --config-yaml config.yaml \
  --output config.us.json

./om config build-bot --source yaml \
  --config-yaml config.yaml \
  --output resolved/config.bot.json

./om config validate \
  --config-path config.us.json \
  --market us
```

`config build` 会写 `_generated` 来源与指纹。新生成的 YAML 市场快照按下面的市场输入指纹判定新鲜度；旧快照仍按完整文件 SHA 检查，需显式重建才能采用新语义。`tick` / `tick-cron` 拒绝过期或无效快照。

构建时若显式传入 `--system-config <path>`，新生成的重建提示会保留该系统来源以及 YAML、市场和输出路径；未指定时继续使用内置默认值。已有快照中的旧提示不会自动改写，需携带原 `--system-config` 路径显式重建一次，才能更新提示并保留原系统参数。

### 市场配置新鲜度：按实际依赖判定

#### 目标、边界与验收

目标是让助手独立设置变化不再阻断 US/HK 监控，同时保留真实监控配置变化后的过期保护。
原始文件 SHA 继续用于来源审计、预览确认和并发修改保护；它与市场配置是否可继续使用是两个判断。

| 验收 | 必须成立的行为 |
|---|---|
| S1 助手独立修改 | 只改 `bot` 的模型、上下文或开关，当前市场输入不变时 US/HK 快照仍 fresh |
| S2 监控变更保护 | 当前市场 symbols、schedule、选用账户或共享监控参数改变时，相应快照仍 stale |
| S3 异常与兼容 | 来源缺失、无法读取、YAML 解析或市场转换失败、来源身份错误继续阻断；旧快照按旧规则检查，经显式重建迁移 |
| S4 只读与一致性 | 所有读取入口使用共同判定；检查不写配置、状态或快照，不自动重建；原始 SHA 并发保护保留 |

范围是 YAML 市场快照的生成元数据和公共新鲜度检查，以及既有生成事务、调用入口的必要回归验证。
不重构助手 CLI 写入流程、不拆分 YAML 文件、不自动重建、不调整调度、策略、权限或通知行为。
Bot runtime JSON 的有效性与激活流程保持现有合同；非 YAML 来源和系统默认配置继续使用现有严格指纹规则。
本设计不授权 commit、push、merge、release、deploy 或生产写入。

#### 当前事实与 owner

本次修复基于 `4ee3b408edeb020483a8906512d438cb131ad0c1`。
`config_yaml.py::yaml_to_market_user_config` 已负责选取当前市场、相关账户和共享配置，且不将 `bot` 放入市场输入。
原实现的 `_build_yaml_generated_metadata` 只记录完整文件 SHA，导致公共 freshness 检查把助手独立变化也判为 `source_changed`。
现在 `resolve_yaml_runtime_config` 从一次 YAML 读取构建市场输入并记录原始与 effective 两种指纹；公共 checker 按下述协议比较。

`config_authoring_transaction.py::publish_yaml_config_generation` 已支持多市场生成、来源 SHA 冲突检测、备份与失败恢复。
apply 在持有配置锁、形成全部实际目标后，先复用访问身份校验，再创建本次备份和事务 manifest。
校验覆盖 YAML、选中市场快照及启用生成的 Bot 快照：已有文件须属于当前部署用户，替换探针须保持 uid/gid，
特殊 mode、自定义原文件或继承探针 ACL、身份检查 I/O 失败均拒绝本次发布；请由原部署用户处理，不自动迁移权限。
不存在的新目标沿用现有创建身份；dry-run 不创建身份探针。已有 pending recovery 仍先执行，已完成的恢复写入会如实报告，
因此新发布被拒绝不等于整个调用零写入；此校验不保证阻止绕过锁的管理员并发改权。
未完成事务恢复时，先校验全部 journal 内容，再在首次修改目标前核对该事务的完整目标集合。
目标只能保持记录的修改前或修改后字节；原先不存在的目标也允许仍然缺席，原先存在但缺失的目标仍拒绝恢复。
独立 build 等操作产生第三状态或目标不可读时，以 `CONFIG_TRANSACTION_RECOVERY_REQUIRED`
和 `target_state_validation` 阶段拒绝，保留该事务的全部目标及 journal，供操作者核对；先前事务或当前发布已发生的写入仍如实保留在回执中。
该检查不为独立 build 加锁，也不保证检查后没有并发改写。
历史说明：早先聊天模型切换曾经已退役的 `bot/control/model_operations.py` 调用该事务；现行 CLI 模型 `add`/`use` 经 `write_model_config_update` 更新 YAML 并发布快照。
补齐 CLI 联动不能覆盖手动编辑 YAML，且仍要求助手操作重建无关市场，因此不作为本次方向。

修复落在现有 config YAML 转换/生成与 freshness owner。tick、tick-cron、runtime readiness/status、升级验证
继续调用同一个检查函数，不在各入口增加助手特判，也不建立另一份配置字段白名单。

#### 指纹与数据流

生成时对已经得到的 `yaml_to_market_user_config(raw_cfg, market)` 结果计算确定性 SHA-256。
载荷包含算法版本、规范市场和市场 user config；编码固定为 UTF-8 JSON，key 排序、固定分隔符，
使用 `allow_nan=False` 拒绝非有限数字，生成和检查复用同一个指纹 helper。
真实配置数组保持顺序；重排 YAML mapping 键不会改变指纹，不引入通用数组排序。
不把生成时间、源码路径、`_generated`、`_resolved` 或助手配置混进这一载荷。
这里的“有效”指现有转换器输出的市场输入，不重新实现默认值合并或配置转换。
系统 defaults 的变化仍由独立 system 来源指纹阻断；不额外承诺默认值等价化。

在 `_generated.sources` 的 YAML `market_user` 来源项增加可选字段：

```json
"effective": {
  "kind": "yaml-market-user-v1",
  "market": "us",
  "sha256": "<canonical market input SHA-256>"
}
```

保留原 `path`、`sha256` 以及 `_resolved.config_yaml_sha256` 的原始文件含义，不用语义 SHA 替换它们。
在现有 YAML loader 内只执行一次 `read_bytes`，用该字节缓冲计算原始 SHA，并从同一缓冲按 UTF-8
解码和现有规则解析；市场输入和 effective SHA 都从这份解析结果产生。保留 tab、根对象、未知键等已有验证。
元数据构建函数接收这次读取所得 raw SHA，不再打开 YAML 重新计算 `_generated`、`_resolved` 或返回 meta 中的 SHA。
不能用重新序列化的 YAML 计算人工作者文件的 raw SHA；注释、换行和键顺序属于原始字节证据。
普通 build 若读取后源文件发生新修改，允许生成内部一致的旧快照，下一次检查必须发现相关市场变化；
不承诺为整个 build 持有源文件锁。

在现有 `config_yaml.py` 中提供窄的公共转换/指纹 helper，freshness 复用它。
`GENERATED_KEY`、`GENERATED_SCHEMA_VERSION` 两个共享常量位于现有 `config_primitives.py`；
`config_yaml` 从该中立 owner 导入，freshness 保留已有导出兼容。freshness 单向依赖 config_yaml，
不会形成反向边。函数内导入也会被仓库静态依赖图计算，不能把延迟导入当作零循环检查的替代。
不新建模块或配置子系统；更新生成的依赖图并要求 production module cycles 为 0。

```text
同一份 YAML 内容 -> 现有市场转换 -> 市场 user config -> runtime config
       |                         |
       +-> 原始 SHA              +-> effective SHA

读取快照 -> 校验身份及来源 -> 重算当前市场 effective SHA -> fresh / stale / invalid
```

新协议的来源校验必须早于任何现有 `loaded`、`inline`、path 缺失等短路分支。
对带 `effective` 字段的 YAML `market_user`，先确认必需来源 role 唯一且齐全、市场匹配、
`loaded is True`、非 inline 文件来源、非空合法 path，以及 raw SHA 是 64 位十六进制字符串；
再检查 effective 对象、已知 kind、相同市场和 64 位十六进制 digest。`effective` 字段存在但为 null、
空对象、错误类型或未知版本都必须失败，不得当作旧快照缺失字段。重复/丢失来源及不合法 flags 同样非 ok。
只收紧新 effective 协议的文件来源合同；无 effective 的旧快照保留原规则，不借机重构旧协议。

通过上述检查后：从已记录路径读取并解析 YAML，用相同转换和编码计算当前指纹；
相同则该来源 fresh，即便原始文件 SHA 不同；不同则保持来源变更阻断，并提示显式重建。
每次语义检查仍实际读取来源，不通过旧 raw SHA 相等短路元数据和解析验证；无需缓存或后台服务。
其它来源逐项检查保持不变，不能因为市场输入相同而忽略 system/default 的漂移。
读取/UTF-8 解码/YAML 解析/转换/编码异常在公共 checker 内转换为结构化非 ok，保留来源 role/path、
安全的错误分类和重建提示；不把完整 YAML 内容、可能含值的解析片段写入错误结果。
`ensure_runtime_config_freshness` 继续抛出统一 RuntimeConfigFreshnessError，消费者不增加逐入口捕获或 fallback。

#### 兼容、失败与副作用

| 输入或事件 | 判定/效果 |
|---|---|
| effective 存在、版本/市场/digest 合法且重算一致 | 该 YAML 市场来源 fresh |
| 有效指纹不同 | stale，沿用 `source_changed` 与现有重建提示，补充可区分的指纹比较依据 |
| effective 缺失的旧快照 | 继续按原始 SHA 严格比较，不在读取时补字段 |
| effective 已存在但格式错误、空值、未知 kind 或市场不符 | invalid/非 ok，不能退回旧规则放行 |
| 文件不存在、权限不足、解析/转换/编码失败 | 非 ok，诊断返回结构化错误；执行入口在扫描前阻断 |
| 非 YAML、非 market_user、system 来源 | 维持原有检查语义 |
| 生成过程中 YAML 变化 | 不能发布内容与指纹不同代的快照；保留现有事务 stale-preview 保护 |

旧消费者仍读取保留的 raw SHA，遇到源文件变化会保守拒绝；升级后的消费者对旧快照也继续保守拒绝，
操作者通过已有 build/受控升级流程生成新元数据。此处没有自动迁移或恢复写入。

`_retarget_runtime_metadata` 仅把事务暂存路径改回真实路径并维护原始 SHA；必须原样保留 effective 指纹，
因为指纹不依赖暂存路径。旧事务备份、提交失败补偿、回滚和 source SHA 预览冲突检查均保持。
事务的 `expected_source_sha256` 保护修改前版本；`config_doc` 是有意修改后的文档，两者无需也不应要求相同 SHA。
事务生成中的原始 SHA 与 effective SHA 来自修改后暂存文件的同一份字节，不能另读真实旧 YAML 来计算有效指纹。
运行时 source 文件每次读取形成一次检查快照；不承诺跨整个 tick 的文件锁或可变配置热加载。

#### 实现切片与验证计划

本任务按一个完整、可独立验证的行为切片交付：**助手配置独立修改时监控继续，真实变更与无效来源仍阻断（S1–S4）**。
同一切片包含生成与检查、必要的稳定化/常量依赖调整，以及旧快照、普通 build、现有事务和实际入口回归。
这是一个增量协议，不能单独交付写者或读者；事务与入口测试直接证明该行为，不再单列“仅测试”切片。

源码 owner 为 `src/application/config_yaml.py`、`src/application/runtime_config_freshness.py`、
`src/application/config_primitives.py`。`src/application/config_authoring_transaction.py` 仅在 retarget 合同确有必要时改动，
本次只补事务回归，未修改事务源码。
回归优先扩展 `tests/test_config_yaml.py`、`tests/test_runtime_config_identity.py`、
`tests/test_config_authoring_transaction.py`、`tests/test_tick_cron.py` 和既有诊断测试。
使用合成配置和临时目录，不读取生产 secret、不访问 broker、不发送通知。

验证矩阵包括：助手设置的不同改法、注释/键顺序变化、symbols/schedule/选用账户/共享参数变化；
US/HK 显式身份；来源及元数据缺失/损坏；非 YAML 兼容；默认配置漂移；事务 retarget 与并发改写失败；
检查前后文件内容和 mtime 不变；普通 build 和至少一个真实执行入口的前置门禁。
明确反例包括：新来源 loaded=false/缺失、inline=true、缺失 raw SHA、重复必需 role、effective=null/未知版本；
Combo Yield 顶层及 call 的键顺序互换而 explicit override 不变；readiness 结构化错误和 tick-cron 的
`[CONFIG_ERROR]`/重建提示而非 traceback；普通 build 在读取后并发修改源文件，以及含注释/CRLF 时 raw SHA
与读取字节完全一致；事务修改前 SHA 冲突仍拒绝、修改后有效指纹通过 retarget 验证。
其它市场独立变化按同一个投影规则自然判定，不另建按字段追踪依赖的能力。

针对性命令（在配置好 Python >= 3.12 的工作区运行）：

```bash
.venv/bin/python -m pytest tests/test_config_yaml.py tests/test_runtime_config_identity.py tests/test_config_authoring_transaction.py tests/test_tick_cron.py
.venv/bin/python -m ruff check <本次 Python 改动>
.venv/bin/python scripts/generate_dependency_graph.py --check
git diff --check
```

最终运行仓库的 `make test` 和 `make lint`（使用该工作区可用的 Python 环境）；本次会改变 imports，
因此用既有脚本重新生成依赖图再执行 `--check`，包含零循环检查。
源码、测试或配置内容变化才重跑相关检查；具体验证结果记录在本次 review artifact。

#### 风险与未决项

- 配置 owner：转换器未来新增市场依赖时，必须继续统一复用同一转换器并补回归，避免指纹遗漏。
- 配置 owner：effective 格式必须区分旧快照“缺失”与新元数据“损坏”，兼容不得削弱 fail-closed。
- 运维 owner：新语义只对升级且重建后的快照生效；发布/升级另行授权。
- 配置诊断 owner：复用转换器可能重复输出已有 legacy 警告；无状态写入，日志静默化及更丰富的指纹展示延后处理。
- 延后项（助手 CLI owner）：模型 CLI 的事务联动与提示一致性不属于当前批准范围。


不确定某个最终值来自哪里时：

```bash
./om config explain --source yaml \
  --market us \
  --key <dot.path>
```

## Runtime lookup

公开入口通常按以下优先级解析运行快照：

1. 显式 `config_path` / `--config`；
2. 显式 `config_key=us|hk` 对应的 runtime config；
3. 入口定义的 repo-local fallback。

生产 release 目录不应依赖第 3 项。服务和诊断命令应传 `/var/lib/options-monitor/config.us.json` 等真实持久路径。

## Secrets 与本机设置

env-file 默认保存非秘密本机设置和外部配置引用（旧外部 Tool Gateway 已退役，`OM_AGENT_ENABLE_WRITE_TOOLS` 仅保留给内部兼容模块）。
固定注册表中的 LLM API key、Feishu App Secret 和入站操作密钥使用 Keychain / systemd credentials，
见 [Secret Storage](docs/SECRET_STORAGE.md)；`OM_SECRET_BACKEND=env` 仅用于显式兼容。
长桥按[有效环境凭据合同](#可选能力与长桥账户)读取专属前缀的凭据，不属于固定逻辑名注册表。
含秘密的兼容 env-file 仍须限制权限，不得作为普通配置分享。

Linux 推荐：

```text
/etc/options-monitor/options-monitor.env
```

macOS 推荐：

```text
$HOME/Library/Application Support/options-monitor/options-monitor.env
```

只读检查：

```bash
./om settings doctor
./om settings inspect
```

不要提交 env-file，不要在 issue、日志或聊天中粘贴 secret。

## 已退役旧配置

旧 layered JSON authoring 和 `config migrate-yaml` 已删除。现有安装必须直接维护
`config.yaml`，分别 validate 并重新 build US/HK runtime JSON 与 Bot JSON；当前版本不提供旧字段转换器。

## 数据配置边界

期权账本不需要 Feishu table config：

```text
<runtime_root>/output_shared/state/option_positions.sqlite3
```

`portfolio.runtime.json` 只在独立 Feishu Holdings 上下文导出命令需要替代 env 名等兼容场景使用；开仓扫描不读取该表计算全局风险。它不能重新引入 Feishu `option_positions` bootstrap 或镜像。

## 禁止项

- 禁止把 `config.json`、`config.scheduled.json`、`config.market_*.json` 当作正式运行入口。
- 禁止提交 `config.yaml` 的真实生产副本、生成的用户 runtime JSON、env-file 或备份。
- 禁止用手改生成 JSON 代替 `config build`。
- 禁止在生产 release 目录内保存唯一配置副本。
- 禁止通过 legacy JSON、Feishu 表或自动 fallback 绕过当前验证器。
