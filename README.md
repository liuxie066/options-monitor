# Options Monitor（OM）

**在自己的电脑上，查看期权候选、账户资金与持仓风险。**

OM 面向自己做交易决策的期权投资者，支持富途账户及长桥股票、现金接入。它结合行情、账户现金、股票持仓和你设定的策略条件，筛选现金担保卖出认沽（CSP）与备兑卖出看涨（CC）候选，并提供持仓、期权现金流和风险报告。

**OM 不会替你下单，也不保证收益。** 扫描会连接外部数据源，并保存本地结果；缺少必要数据时，会明确提示不可用或结果不完整，不用猜测值补齐。

第一次使用，建议先在 Mac 上完成一个真实账户的一次扫描。通知、Bot 问答和后台定时运行都可以以后再配置。

- **第一次使用：** 按下面的 Mac 入门步骤完成准备、安装、扫描和结果查看。
- **已经安装：** 跳到[日常使用](#日常使用)。
- **使用 Linux、固定版本或源码安装：** 见[安装指南](docs/INSTALL.md)。
- **先了解功能：** 见[主要功能](#主要功能)；选择数据来源和扩展见[插件与接入](#插件与接入)。
- **需要开发集成或详细文档：** 见[更多能力与文档](#更多能力与文档)。

## 主要功能

| 功能 | 能做什么 | 使用说明 |
|---|---|---|
| CSP / CC 候选筛选 | 结合账户条件筛选现金担保卖出 Put、备兑卖出 Call；同标的优先扩展2%的净接货/净卖出价档位，缺成本时保留原排序并说明 | [策略架构](docs/STRATEGY_ARCHITECTURE.md)、[净价档位](docs/candidate_strategy.md#66-普通-cspcc-同标的净价档位) |
| 指定标的合约查询 | 指定标的和可选 Delta 绝对值上限，查询卖出 Put / Call 合约；休市时使用经交易日历核验的快照并标注参考时间；只评估合约，不判断账户现金、持股覆盖、成本底线或集中度 | [合约查询](docs/TOOL_REFERENCE.md#指定标的卖出开仓候选) |
| Combo Yield（已退役） | 活跃开仓扫描与事后组合配对写入已退役；仅保留历史快照、台账只读回放与在途持仓结案兼容 | [策略架构](docs/STRATEGY_ARCHITECTURE.md#combo-yield已退役)、[术语对照](docs/STRATEGY_TERMINOLOGY.md) |
| Wheel 轮转策略 | 管理卖出 Put 后接股、卖出 Call 后交股的轮转分支；需启用，仍受身份与交割证据约束，归属不明确时需人工确认 | [轮转策略](docs/WHEEL_STRATEGY_PRD.md) |
| 持仓评估与建议 | 评估账本或临时输入的多笔 short Put / Call，扫描时复用同一规则；展示指标、持有／平仓依据及休市历史参考，不自动平仓；`position-advice` 已内置，默认 `close_advice.enabled: false`，按需启用 | [持仓建议](docs/CLOSE_ADVICE_CONTRACT.md) |
| Short Put 向下移仓 | 为已有 short Put 查询更低行权价、严格价外且双腿扣费后净收现金的替代合约，比较收益率与延期；`position-advice` 已内置，默认 `close_advice.enabled: false`，按需启用 | [移仓查询](docs/TOOL_REFERENCE.md#short-put-向下移仓) |
| Covered Call 上滚 | 先核实股票覆盖，查询更高行权价且到期不早于旧仓的替代 Call；仅推荐扣费净现金严格为正的候选，并展示交股价提升；`position-advice` 已内置，默认 `close_advice.enabled: false`，按需启用 | [CC 滚仓查询](docs/TOOL_REFERENCE.md#covered-call-上滚) |
| 决策简报与提醒 | 查看最近成功扫描、候选变化、平仓及移仓建议和数据缺口；发送消息需配置对应渠道（飞书长连接入站另按需安装 `lark-oapi`） | [报告与通知规则](docs/OPTION_NOTIFICATION_EXPERIENCE_PRD.md) |
| 候选解释与决策历史 | 解释已有扫描的排序、未入选原因，查询明确关联的结果 | [工具参考](docs/TOOL_REFERENCE.md)、[决策历史](docs/DECISION_HISTORY.md) |
| 期权账本 | 查询开仓、平仓、指派和行权记录；写入与修复需要预览和确认 | [账本架构](docs/LEDGER_ARCHITECTURE.md)、[修账指南](docs/OPTION_POSITIONS_REPAIR.md) |
| 期权现金流与绩效 | 默认查询本月已终结期权净收益，包含平仓、到期和指派的期权部分；期间现金流用于对账，开仓批次分析可单独选择 | [绩效说明](docs/OPTION_PERFORMANCE_DESIGN.md) |
| Put 接货当前盈亏 | 按指派年/月或日期选择批次，分别查看余股正股盈亏和含 Put 净权利金的盈亏；交易时用新鲜价、休市用最近完整交易日收盘价；原币与人民币估算保留数据缺口，已售部分单列 | [接货收益](docs/ASSIGNED_STOCK_RETURN_DESIGN.md#put-指派期间当前估值查询) |
| 指派压力测试 | 模拟所选账户仅卖出 Put、仅卖出 Call 或全部未平仓卖出期权被指派（默认全部），查看资产、资金覆盖和潜在负债；不执行实际交易，也不修改账本 | [指派情景](docs/PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md) |
| 离线证据与归档 | 收集脱敏运维证据、存储基线与远端运行归档；写入归档或回收需显式授权 | [运维手册](RUNBOOK.md)、[工具说明](docs/TOOL_REFERENCE.md) |

账户相关功能需要对应券商的数据与权限；行情、券商、消息渠道及可选扩展的安装选择见[插件与接入](#插件与接入)。

## 在 Mac 上完成第一次扫描

以下步骤以富途账户和 OpenD 行情为例，使用真实账户读取数据，但不会提交交易。需要你自己确认账户、市场、监控标的和策略边界。长桥账户需另外安装可选依赖并明确绑定凭据与账号，见[安装指南](docs/INSTALL.md#可选-pm-与长桥依赖)及[配置契约](CONFIGS.md#可选能力与长桥账户)。

### 1. 准备电脑和富途连接

#### 选择安装方式

默认安装通过 `uv` 与锁定 Python 3.12 直接消费通用 Release 源码归档（全部官方能力均已内置），支持 Apple Silicon Mac（`macos-arm64`）、Intel Mac（`macos-x86_64`）与 Linux（`linux-x86_64`），无需预装系统 Python、Git 或 Homebrew。安装细节、离线 `--asset-dir` / `--offline` 与受管服务边界以[安装指南](docs/INSTALL.md#默认安装uv与源码安装)为准。

需要部署受管长期服务（使用 `om update apply` 自动升级）或开发安装时，可显式选择源码安装（`--source`），另行准备 **Python 3.12+ 和 Git**。Homebrew 只是 Mac 上准备源码依赖或手动安装 `uv` 的可选方式，不是 OM 的必装组件；默认安装失败不会自动退回源码安装。

不熟悉终端时，可以按 `⌘ Space`，输入“终端”并打开。下文代码块中的命令在终端运行，不需要输入代码块的边框。

#### 准备 OpenD 和账户资料

OpenD 是 OM 连接富途行情和账户数据所需的网关程序。先从[富途官方入口](https://support.futunn.com/topic464/)下载适合 Mac 的 OpenD，并按[官方说明](https://openapi.futunn.com/futu-api-doc/opend/opend-intro.html)完成安装和登录。OM 不会替你安装、启动或登录 OpenD。

继续前，准备好这些信息：

| 需要准备 | 用途 |
|---|---|
| 一个要扫描的市场：美股或港股 | 第一次先完成一个市场，之后再添加 |
| 已登录的 OpenD 地址和端口 | OM 通过它读取行情与账户数据；以你的 OpenD 实际设置为准 |
| 真实账户及其市场权限 | 向导经你同意后可读取脱敏账户列表；也可手工填写数字 `acc_id` 待验证 |
| 自定义账户标签 | OM 内用于识别账户的名称，使用小写；它与富途账户 ID 是两回事 |
| 自己要监控的股票代码 | 不会自动填入示例标的 |
| 每个标的的策略及行权价边界 | 在下一步向导中填写 |

账户 ID 应取自 OpenD 返回的交易业务账户列表中的 `acc_id`，不要把它与账户卡号混用；同时核对账户环境和市场权限。获取方法见[富途账户列表说明](https://openapi.futunn.com/futu-api-doc/trade/get-acc-list.html)。如果还不确定对应哪一个账户，先核实再继续，不要照抄文档中的示例 ID。

### 2. 安装 OM

在终端运行：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash
```

安装器默认解析最新稳定 GitHub Release，校验通用源码归档的 SHA-256 摘要，使用 `uv` + 锁定 Python 3.12 创建隔离虚拟环境并安装核心运行依赖（全部官方能力均已内置，可选 SDK 按有效配置按需安装）；不安装 `main` 的未发布代码。受管长期服务部署请按[显式源码安装](docs/INSTALL.md#默认安装uv与源码安装)执行。安装不会创建账户配置、保存密钥、连接券商、安装服务或启动定时扫描。

以下命令使用安装器创建的完整路径，不需要先配置 `PATH`。需要指定版本或安装目录时，见[安装指南](docs/INSTALL.md)。

全部官方能力（OpenD 行情、富途券商、长桥券商、持仓建议、PM、飞书、微信）均已随 OM 内置，安装本身不连接账户，也不启用配置。可使用以下只读命令核对内置能力与可选 SDK 就绪状态：

```bash
"$HOME/.local/bin/om" plugins list
```

### 3. 用向导配置账户并扫描

运行一次：

```bash
"$HOME/.local/bin/om"
```

无配置时选择“首次安装或继续引导”；也可直接运行 `om setup init`。已有配置时首页展示账户、市场、最近扫描尝试和可读简报时间，保留已有配置。向导显示默认配置与运行目录，无需手动编辑 JSON 文件。命令和菜单以所安装版本的帮助为准；安装器不会把主分支新增功能装入旧版本。

#### 填写必要信息

按实际情况填写市场、OpenD 地址与端口、账户标签和监控标的。本节使用真实账户，环境选择 **`REAL`**；`SIMULATE` 对应测试账户。你明确同意后，向导只读账户元数据，按市场和环境展示脱敏 ID、序号和类别；单个候选也需确认，同尾号仍须核对。权限证据不足时不猜测账户。也可离线手工填写 ID，保存后仍待 doctor 验证；这一步不查资金、持仓或解锁交易。

每个标的还需要选择策略并设置行权价边界：

| 选择 | 含义 | 必填边界 |
|---|---|---|
| `csp` | 现金担保卖出认沽（Cash-Secured Put） | 筛选允许的最高行权价 |
| `cc` | 持有股票时的备兑卖出看涨（Covered Call） | 筛选允许的最低行权价 |
| `both` | 同时检查上述两个方向 | 两项都要填写 |

CSP 的最低行权价、CC 的最高行权价可以不填。策略与价格边界需要你自己决定；OM 不会替你选择标的或确定可接受的买卖价格。这些边界也不代表最大亏损限制。

向导给出预览后，核对账户、环境、标的、策略和保存位置。确认无误，再输入 `yes` 保存。

#### 第一次只完成连接验证和手动扫描

向导随后逐项询问可选步骤。对于这次首次真实账户扫描，按下面的顺序选择即可：

| 向导询问 | 本次选择 |
|---|---|
| 现在验证 OpenD 登录和账户连接 | 是；先查看检查结果 |
| 现在配置通知通道 | 否，暂时跳过 |
| 现在配置 Bot LLM | 否，暂时跳过 |
| 现在手动运行一次 | 连接检查没有未解决问题时，选择是 |
| 现在安装常驻服务定义 | 否，暂时跳过 |

真实账户不展示 SIMULATE 体验选项；只有通过现有全部模拟账户门禁的配置才询问体验。连接失败可重试或保留配置后处理；账户选择阶段还可改端点、离线填写。不要把“配置已保存”或“元数据匹配”当作最终券商连接验证。

**这次手动扫描不发送通知，也不会下单。** 它会读取外部数据，并写入本地扫描结果、报告、缓存和状态。向导使用的 `--force` 只是跳过计划时段限制，不代表忽略数据或策略检查。

向导结束时会汇总哪些步骤已完成、跳过或失败。如果中途退出，已经确认保存的步骤会保留；重新运行同一命令可以继续。已有账户和标的的修改，应进入日常管理，不必重新初始化。

> 上表以首次创建的新配置为前提。重新进入向导时，跳过通知或 Bot 配置不会关闭原有设置，也不会停止已经运行的服务。

### 4. 查看第一份决策简报

手动扫描结束时会直接展示本次终态和有可靠来源的本次简报。读取绑定本次调用的 run、账户、市场和实例；未创建 run、结果缺失或损坏时明确不可用，不以旧成功结果冒充本次成功。完整零候选、部分数据缺口和失败分别保留。

下列命令用于另外查看已有简报，可能是较早的成功结果，需核对数据时间：

```bash
# 美股
"$HOME/.local/bin/om" daily-brief latest --market us

# 港股
"$HOME/.local/bin/om" daily-brief latest --market hk
```

这会读取所选市场中已配置账户的最近成功扫描快照，不重新扫描，不发送通知。无需填写账户标签；省略市场时按当前实例已配置市场读取。

**先核对账户、市场和数据时间，再看候选。** 如果本轮扫描失败，最新可读结果可能仍来自之前的成功扫描；不能只因为能读到报告，就认为本轮成功。

## 看懂第一份结果

下面仅展示阅读顺序，是**结构示意，非实际运行结果**。实际栏目会随数据、持仓和启用的功能变化。

```text
OM · 决策简报 · [你的账户标签]

状态｜[查询或扫描状态]
市场｜[美股或港股]
数据｜[这份结果使用的数据时间]

策略候选
[符合条件的合约，或没有候选、数据不足的说明]

持仓
[已有期权持仓及相关提示；视数据和功能状态展示]

资金
[账户资金及可用于期权开仓的金额，或不可用原因]
```

### 先分清“没有候选”和“没有可靠结果”

| 看到的情况 | 如何理解 | 下一步 |
|---|---|---|
| 有候选，数据和账户范围正确 | 在该次扫描的数据与规则下，有合约通过筛选 | 继续检查价格、期限、现金或持股覆盖、仓位和风险提示；不要直接据此下单 |
| 暂无符合条件的候选，且没有相关数据缺口 | 扫描完成，但没有合约通过当前条件 | 可以等待行情变化后再扫描；不必为了得到结果而放宽条件 |
| 部分数据不可用、结果不完整或 `partial` | 只覆盖了部分账户、标的或计算项目 | 先看缺口范围；受影响部分不能按完整结果使用 |
| 暂无成功扫描快照、扫描失败或不可评估 | 当前没有足够可靠的结果 | 查看运行状态，处理连接或数据问题后重新扫描 |
| 报告的数据时间较早 | 这是已有快照，不是此刻的实时行情 | 需要新数据时重新扫描，不要反复执行查询命令代替扫描 |

“暂无候选”与数据异常可能同时出现在同一份报告里，要一起看原因。缺失值、`null` 或“暂不可用”不能理解为 0，也不能理解为没有风险。

### 再看候选中的几个关键项目

| 项目 | 阅读重点 |
|---|---|
| 标的、策略、到期日、行权价 | 确认是你准备研究的合约，而不是只看收益数字 |
| 权利金、预计净收入 | 是基于该次数据的估算，不是已经成交或已经到账的收入 |
| 持有期净收益 | 对应该合约持有期的估算口径，不是账户整体投资回报 |
| 门槛年化 | 筛选使用的年化指标，不代表未来一年能持续获得同样收益 |
| 最多手数 | 受当次资金或持股条件限制；多个 CSP 候选共享现金额度，手数不能直接相加 |
| Position Sizing（仓位情景） | 比较当前、已有同方向合约指派后、再卖一张并指派后的仓位；这是冻结现价的交付情景，不是最大亏损测算 |
| 数据缺口与事件提示 | 即使有候选，也要核对行情新鲜度、财报等事件及未完成的检查 |

看到 `DTE` 时，它表示距到期的天数；`lot` 表示一笔期权开仓批次。更多策略名称见[策略术语对照](docs/STRATEGY_TERMINOLOGY.md)。

第一次使用的完成标准是：**你能确认扫描的是自己的目标账户，知道结果使用什么时间的数据，并能区分合格候选、零候选和数据不足。** 不要求一定出现候选，也不要求同时启用通知、Bot 或后台服务。

## 插件与接入

OM 将行情、券商账户、消息渠道、持仓建议与 Portfolio Management 集成全部内置为单一 `PLUGIN_CATALOG` 中的懒加载能力，随 OM 一起安装升级，不再分发独立外置 wheel。只有未启用时不载入的外部第三方 SDK（飞书长连接 `lark-oapi` 与长桥 `longbridge`）按有效配置按需安装；行情来源与券商账户分别配置。

| 类别 | 内置能力 | 用途与依赖说明 | 文档 |
|---|---|---|---|
| 行情 | `market-opend` | 通过 OpenD 获取行情；随 OM 内置（复用核心 `futu-api`），仍需准备并登录 OpenD | [OpenD 接入](docs/GETTING_STARTED.md#3-完成外部接入) |
| 券商 | `broker-futu` | 接入富途账户；随 OM 内置（复用核心 `futu-api`），按配置账户启用 | [首次扫描](#在-mac-上完成第一次扫描) |
| 券商 | `broker-longbridge` | 接入长桥 AP/REAL 股票、现金，参与账户容量与风险计算；随 OM 内置，需按需安装 `requirements/longbridge.txt`（固定 `longbridge==5.3.0`）并明确绑定凭据与账号，暂不支持下单、成交同步或完整期权持仓身份 | [长桥接入](CONFIGS.md#可选能力与长桥账户)、[SDK 前提](docs/INSTALL.md#可选-pm-与长桥依赖) |
| 持仓建议 | `position-advice` | 评估已有卖出 Put / Call，提供持有、止盈或移仓依据；随 OM 内置安装升级，默认 `close_advice.enabled: false`，按需显式启用 | [持仓建议](docs/CLOSE_ADVICE_CONTRACT.md) |
| 资产补充 | Portfolio Management（`pm`） | 接入同机 Portfolio Management，为全局持仓风险补充非富途资产；已直接读取的同账户券商镜像不重复计入，Portfolio Management 现金不增加券商开仓容量；随 OM 内置，默认关闭，按需启用 | [PM 与长桥说明](docs/INSTALL.md#可选-pm-与长桥依赖)、[配置指南](CONFIGURATION_GUIDE.md) |
| 消息 | `feishu` | 飞书消息收发、简报与提醒；REST 发送仅用标准库，飞书长连接入站按需安装 `requirements/feishu.txt`（`-c constraints/server.txt`） | [消息渠道](CONFIGS.md#消息渠道) |
| 消息 | `wechat` | 微信消息收发、简报与提醒；随 OM 内置，无第三方 SDK 依赖，分别配置收信和主动通知 | [消息渠道](CONFIGS.md#消息渠道) |

### 查看内置能力与可选 SDK 就绪状态

`om plugins list` 为纯离线只读命令，展示全部内置能力、可选 SDK 就绪状态以及残留旧分发告警（已退役 `om plugins install` / `uninstall`）：

```bash
om plugins list                   # 只读查看本地内置能力与可选 SDK 状态
om plugins list --format json
```

**内置不等于启用。** Portfolio Management 仍需配置 `portfolio_management.enabled`，持仓建议仍需配置 `close_advice.enabled`，消息渠道仍需配置收信、通知开关与目标。查看命令不修改配置、凭据或账本，也不重启服务。

| 想了解什么 | 文档 |
|---|---|
| 内置能力、可选 SDK 依赖与跨版本迁移 | [官方安装指南](docs/INSTALL.md#官方可选插件) |
| 消息渠道的可选 SDK 与配置 | [消息渠道说明](docs/INSTALL.md#可选消息渠道)、[渠道配置](CONFIGS.md#消息渠道) |
| 升级时按有效配置选装 SDK 与回滚 | [发布与升级流程（仓库文档）](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md) |

## 日常使用

打开任务菜单：

```bash
"$HOME/.local/bin/om"
```

有配置时首页提供下列任务，其他功能在“其他管理与可选功能”中：

| 想做什么 | 菜单入口 |
|---|---|
| 查看已有简报 | 首页“查看决策简报” |
| 重新扫描 | 首页“重新扫描”，再次确认连接与本次影响 |
| 修改监控标的与策略边界 | 首页同名入口 |
| 查看运行状态或排查连接 | 其他管理 → 结果与状态／运行维护 → `doctor` |
| 账户、通知、Bot、策略风险或服务 | 其他管理中的相应任务 |

菜单中的手动扫描会连接 OpenD，本次不发送通知；仍会保存本地结果。只有查看简报不会让数据更新。

未指定市场时，简报按当前实例已配置市场读取；显式市场只查该市场。单市场无需补建另一市场文件。已配置快照缺失、损坏、陈旧或身份冲突仍报错。首页只读本地证据，不连接券商；自动运行缺少实际回读时显示未知，已有旧简报不代表最近扫描成功。

同一市场的账户共享监控标的。修改标的前，留意预览列出的受影响账户；不要直接编辑生成的 JSON 文件。

熟悉命令后，也可以直接查询：

```bash
"$HOME/.local/bin/om" accounts list
"$HOME/.local/bin/om" symbols list
"$HOME/.local/bin/om" daily-brief latest --market us
```

简报示例使用美股；查询港股时将 `us` 换成 `hk`。

`symbols list` 在只配置一个市场时不需要市场参数；配置多个市场后，加 `--market us` 或 `--market hk`。

文档中的短命令 `om` 对应 `"$HOME/.local/bin/om"`。如果终端已经能识别短命令，可以省去完整路径；否则继续使用上面的写法即可。外部 Agent 的接入说明见根目录 [`SKILL.md`](SKILL.md)。

### 扫描中的持仓移仓建议

显式开启 `close_advice.enabled: true` 后，Tick 会用同一批封存行情评估已有 Short Put 向下移仓和 Covered Call 上滚，独立于止盈策略的 `close/hold/not_evaluable` 结论。调度搜索最晚到期日采用该标的、对应 Put／Call 方向配置的 `max_dte`，默认 60 天；两类新仓都允许同日或更晚到期，剩余天数必须为正。Put 和 CC 均要求扣费后净现金严格为正，零现金及净支出均排除；CC 还须先核实该账户所有 Call 的股票覆盖。

结果以 `roll_advice` JSON 写入 `close_advice.csv`，再进入 Daily Brief 的持仓建议。简短提醒展示排序首位的目标合约、旧 ask／新 bid、行权价变化、扣费净现金及收益率；移仓年化展示净现金年化，Put 分母为新行权价对应履约义务，CC 分母为覆盖股票当前市值。Put 与 CC 均按净增现金年化优先排序，再比较各自方向的行权价变动幅度、延期天数及净现金；条件性交股改善仅作补充展示。统一读取工具 `position_advice_read` 从 canonical latest Daily Brief 读取 `close`、`roll_down`、`roll_up`；不刷新行情或发送消息。通知沿用现有渠道配置，主动查询仍不发送通知。所有建议均不下单、不写业务账本。

### 查询已有 Short Put 的向下移仓候选

需要把已有 short Put 换成更低行权价、同时继续净收现金时，可使用 `position-advice roll-down`。需开启 `close_advice.enabled: true`；一次选择一个账户内的一个未到期标准 short Put 开仓批次（lot），按全部剩余张数等量替换。

查询处理价内、平值及价外幅度不超过 5% 的旧仓；更深价外的旧仓返回“不适用”，不搜索替代合约。新 Put 必须同标的、同市场、同币种及已验证乘数，行权价同时严格低于旧行权价和有效现价；到期日不早于旧到期日，也不超过你指定的上限。

先将以下内容保存为 `roll-request.json`，把示例账户、lot ID 和日期替换成自己的选择。`account`、`lot_id`、`max_new_expiration` 必填，最大到期日没有默认值；日期格式为 `YYYY-MM-DD`，且不得早于旧仓到期日。

```json
{
  "account": "sample",
  "lot_id": "<existing-lot-id>",
  "max_new_expiration": "2026-12-18"
}
```

```bash
# 美股；港股将 us 换成 hk，所选账户和 lot 也须属于该市场
"$HOME/.local/bin/om" position-advice roll-down \
  --config-key us --request-file roll-request.json
```

需要结构化结果时加 `--format json`。可在请求文件中另加 `min_new_strike`（正数，且低于旧行权价和有效现价）及 `limit`（1–50，默认 10，仅限制排序后的展示数量）。

结果同时展示行权价降幅、延期天数、扣除两腿估算费用后的净增现金，以及新旧持仓到期归零假设下的最高年化比较。候选优先按“净增现金 ÷ 新履约义务 × 365 ÷ 新仓剩余天数”降序排列，因此延长到期日也会影响收益比较。**净收现金不等于交易盈利**，旧仓历史权利金和降低的名义履约义务不计入本次净增现金。

报价使用旧仓 ask 买回、新仓 bid 卖出的单腿现金流估算，不是券商组合盘口，也不保证组合成交。查询会连接行情并保存独立请求报告，不下单、不写业务账本、不发通知；候选缺行情或覆盖不完整时会保留缺口，只有完整搜索后的零候选才表示本次没有符合条件的合约。详细输出、原因和收益口径见[移仓工具参考](docs/TOOL_REFERENCE.md#short-put-向下移仓)与[移仓契约](docs/CLOSE_ADVICE_CONTRACT.md#short-put-向下移仓主动查询)。

### 查询已有 Covered Call 的上滚候选

持有股票且已有 short Call 接近平值或已价内时，可查询更高行权价、同日或更晚到期的替代合约，新仓剩余天数须为正。先确认同账户股票足以覆盖全部未关闭 Call；无持股或覆盖不足返回“不适用”。价外幅度超过 5% 的旧 Call 也不搜索。启用边界与上述 Short Put 查询共用内置 `position-advice` 的 `close_advice.enabled`。

将以下内容保存为 `cc-roll-request.json`，替换账户、lot ID 与最大到期日（不得早于旧仓到期日，无默认值）：

```json
{
  "account": "sample",
  "lot_id": "<existing-covered-call-lot-id>",
  "max_new_expiration": "2026-12-18"
}
```

```bash
"$HOME/.local/bin/om" position-advice roll-up \
  --config-key us --request-file cc-roll-request.json
```

加 `--format json` 获取结构化结果；可选 `max_new_strike`（正数且高于旧 strike）、`limit`（1–50，默认 10）。CC 与 Put 一样，**扣除两腿费用后的净现金必须严格大于零**；零现金或净支出均以 `non_positive_net_credit` 排除，即使行权价提升总额更大也不推荐。报告展示净现金、每股行权价提升、交股价提升总额及延期；条件性交股改善不替代净现金准入条件。CC 的资金分母继续使用当前股价 × 覆盖股数，排序统一为净增现金年化降序、行权价提升比例降序、延期天数升序、净现金降序，再按合约与到期日稳定排序。

这个改善假设两边最终均按各自行权价卖出股票，不是已实现利润或预期收益。新 Call 可仍价内，上滚不保证消除提前指派；交股是 wheel 的第二步，接受原仓交股仍是有效选择。与 Put 查询一样，它使用单腿报价并扣费，不下单、不写账本、不通知，仅保存独立请求报告。完整状态、覆盖和经济口径见 [CC 滚仓契约](docs/CLOSE_ADVICE_CONTRACT.md#covered-call-上滚主动查询)。

### 需要时再开启通知、Bot 和后台运行

- **通知：** 通过菜单配置 Feishu App 或 WeChat ClawBot。保存配置不代表消息已经送达。
- **Bot：** 另外配置模型与凭证。第一次扫描不需要 LLM，也不需要 Node 或 Pi。
- **常驻服务：** 安装和启动分别预览、分别确认。请检查任务清单，其中可能包含交易回执入账、自动平仓记录维护和通知；记录维护不等于替你下单。

第一次成功手动扫描，并不意味着已经开启自动扫描。没有安装并启动相应服务时，需要你主动运行。长期运行的准备与检查见[服务指南](docs/GETTING_STARTED.md#6-可选长期运行服务)。macOS 使用当前用户的 LaunchAgents 和 Keychain；Linux 部署及长期无人值守运行见[部署指南](docs/DEPLOY_LINUX_MAC.md)。

## 遇到问题时

### 安装成功，但提示找不到 `om`

先用完整路径运行，无需重装：

```bash
"$HOME/.local/bin/om" help
```

完整路径也不存在时，再核对安装输出和是否使用了自定义目录。命令入口、固定版本和源码安装见[安装指南](docs/INSTALL.md)。

### 配置保存了，为什么仍不能扫描？

配置检查与外部连接检查是两件事：

```bash
"$HOME/.local/bin/om" setup check --format text
```

这只检查离线配置和安装条件，不证明 OpenD 已登录、账户映射正确或消息可以送达。连接问题通过日常菜单的 `doctor` 检查，它会尝试连接 OpenD。先确认 OpenD 仍在运行、登录状态正确、市场权限和账户环境一致；具体接入要求见[首次运行指南](docs/GETTING_STARTED.md#3-完成外部接入)。

闭市或行情缺失也可能导致扫描前置检查不通过。不要手工填写一个价格，替代系统要求的真实行情证据。

### 为什么读取简报后，数据时间没变？

`daily-brief latest` 只读取快照，查询时仍需指定实际市场。先从日常菜单运行一次扫描，再查询；如果扫描失败，先处理失败原因。更完整的排错步骤见[运行手册](RUNBOOK.md)。

### 为什么没有收到通知或平仓建议？

首次向导中的手动扫描默认不发送通知；通知和后台服务还需要单独配置与验证。普通手动扫描也不会自动发送计划普通通知。

持仓建议已随 OM 内置，默认关闭，需显式启用 `close_advice.enabled: true`，可随计划扫描生成，也可通过 `om position-advice evaluate --request-file <JSON>` 主动评估账本选择或临时输入的多笔 short Put/Call。读取旧报告与开启功能不会自动生成新建议；休市只显示兼容历史参考或不可用，不发送新的平仓提醒。CSP 和 CC 默认使用 v4 止盈，YAML 中可将 `features.close_advice.policy_version` 设为 `v3` 回退。见[持仓建议说明](docs/CLOSE_ADVICE_CONTRACT.md)。

飞书与微信消息渠道均已随 OM 内置（`feishu`、`wechat`），可独立配置与启停（飞书长连接入站按需安装可选 SDK `lark-oapi`）；每个渠道分别控制收信和主动通知，回复保留在原会话。
可按账户选择一个或多个通知目标，各目标独立记录回执和重试。全部关闭也可使用本地扫描与报告。
见[消息渠道说明](docs/INSTALL.md#可选消息渠道)及[配置契约](CONFIGS.md#消息渠道)。

富途开仓资金采用原生原币现金与展示币种聚合项（货基及有符号在途净额）减出金预扣与 Short Put 指派扣款独立预留；出金依赖 PM 完整现金流事实，指派扣款在人工确认前按保守占款隔离，任一依据不可用时 fail-closed 暂停受影响币种新增开仓额度。详见[出金预扣与手动订正](docs/WITHDRAWAL_RESERVES.md)与[Short Put 指派扣款预留](docs/ASSIGNMENT_CASH_RESERVES.md)。

## 更多能力与文档

### 开发者与脚本集成

统一使用原生 `./om` CLI：业务操作、外部 Agent 与脚本统一通过 `./om --version`、`./om --schema` 和 `./om <resource> <action> --json` 接入（操作约定见根目录 [`SKILL.md`](SKILL.md)）；内置确定性斜杠命令、操作时间线、配置与本机可选 Linux Mode B `/prompt` 使用 `./om bot`（`om agent`、`om assistant` 保留 Bot 兼容别名；旧 `om bot run` / `eval` 与 `om_chat` 进程内模型对话循环已退役）。旧外部 Tool Gateway（`./om tools` 与 `./om-agent`）已对外退役。完整现状分层与 R2.3 目标演进统一见[项目架构](docs/ARCHITECTURE.md)。

```bash
./om --version --json
./om --schema
./om position-advice evaluate --request-file request.json
./om position-advice evaluate --request-file request.json --json
./om bot --help
```

持仓建议默认人工展示，脚本追加 `--json`（或 `--format json`）取得结构化 JSON。全局隔离参数（`--no-local-env-file`、`--runtime-root`、`--config-yaml`）、退出码与输出纪律见根目录 [`SKILL.md`](SKILL.md) 与 [Tool Reference](docs/TOOL_REFERENCE.md)。上述持仓请求须先准备自己的配置、账户与持仓 JSON，不自动选择实例；内置入站仅开放确定性 Control 与可选 Mode B `/prompt`，不等同于外部主动评估。

调用前按需运行 `./om <resource> <action> --schema` 核对输入参数、副作用（`side_effects`）、乐观锁与回读命令。`side_effects.mutating=false` 且 `mode=local_write` 或物化类命令可能写本地报告/缓存，不代表零文件写入。

查询账户时，保留命令返回的账户、来源、数据时间与完整性。独立投资组合总览、持仓与现金明细由上层 Agent 在对应实例直接调用 Mino CLI 办理；现金余量和合约筛选结果也不能单独证明账户能加仓。证据缺失、过期或账户冲突时，应明确说明无法判断，不能猜测币种或可卖张数。具体边界见[账户与组合能力说明](docs/TOOL_REFERENCE.md#持仓现金与组合)。

| 想了解什么 | 文档 |
|---|---|
| 通用 Agent 操作入口与确认边界 | [`SKILL.md`](SKILL.md) |
| 原生 CLI 命令说明、排障与边界 | [工具与 CLI 参考](docs/TOOL_REFERENCE.md) |
| 外部 Agent 与内置 Bot 的接入约定 | [集成指南](https://github.com/liuxie066/options-monitor/blob/main/docs/AGENT_INTEGRATION.md) |
| 项目架构（唯一架构文档，含现状与 R2.3 目标）与产品域 | [项目架构](docs/ARCHITECTURE.md)、[产品架构](docs/PRODUCT_ARCHITECTURE.md) |
| 共享入口与事实归属 | [共享 API 索引](docs/API_INDEX.md) |
| 候选策略核心与规则 | [候选策略契约](docs/candidate_strategy.md)；设计目标不应直接当作已发布能力 |

## 配置、数据与操作边界

普通使用优先通过菜单修改配置。需要排错或备份时，再查看这些位置：

| 内容 | 位置或管理方式 |
|---|---|
| 配置原文件 | 运行目录中的 `config.yaml` |
| 美股／港股运行配置 | 自动生成的 `config.us.json` / `config.hk.json`，不作为日常手工编辑入口 |
| Bot 运行配置 | 向导默认生成 `resolved/config.bot.json` |
| 普通设置 | 运行目录中的 `options-monitor.env`，或显式选择的设置文件 |
| 密钥 | macOS Keychain / Linux systemd 加密凭证；使用 `om secrets` 管理 |
| 期权交易与持仓事实 | 运行目录下 `output_shared/state/option_positions.sqlite3` |
| 每次扫描结果 | 运行目录下 `output_runs/<run_id>/` |
| 共享报告与账户输出 | 运行目录下 `output_shared/`、`output_accounts/<account>/` |

向导会在 `~/.config/options-monitor/runtime-root` 记住运行目录。高级使用中，显式配置路径和有效的 `OM_RUNTIME_ROOT` 会优先于这条记录；操作前应确认目标实例。

期权账本以本地 SQLite 中的交易事件及其持仓投影为准，Feishu 不作为期权持仓事实源。账户现金与股票持仓来自对应富途账户；富途读取失败时，不用其他持仓来源冒充完整账户数据。

不同操作的边界不同：

- **读取已有结果：** 不会因为查询而重新扫描或发送通知。
- **扫描：** 会连接外部数据源并保存本地结果；`--no-send` 只表示不发通知，不表示不写文件。
- **修改配置或账本：** 核对账户、文件和记录目标，再按具体命令预览、确认。不存在所有命令通用的写入参数。
- **通知、服务、删除与修复：** 可能影响外部接收人、持续运行的任务或历史证据，操作前必须确认精确范围。

配置细节见[配置指南](CONFIGURATION_GUIDE.md)和[配置生成规则](CONFIGS.md)；密钥管理见[密钥存储](docs/SECRET_STORAGE.md)。

## 部署、升级与其他文档

| 想做什么 | 文档 |
|---|---|
| 安装 OM，选择平台、版本和安装方式 | [安装指南](docs/INSTALL.md) |
| 完成首次配置、外部接入与扫描 | [首次运行指南](docs/GETTING_STARTED.md) |
| 管理账户、策略、通知与密钥 | [配置指南](CONFIGURATION_GUIDE.md)、[配置生成规则](CONFIGS.md)、[密钥管理](docs/SECRET_STORAGE.md) |
| 部署后台服务和确认运行目录 | [部署指南](DEPLOY.md)、[Linux / Mac 部署](docs/DEPLOY_LINUX_MAC.md) |
| 在 Linux 上按周检查、升级 OpenD 并记录回执 | [OpenD 周度升级](docs/DEPLOY_LINUX_MAC.md#opend-weekly-upgrades) |
| 查看状态、排错与恢复 | [运行手册](RUNBOOK.md)、[成交监听告警](RUNBOOK.md#成交监听告警) |
| 了解已发布版本的升级条件与回滚边界 | [发布与升级流程（仓库文档）](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md) |
| 查找其他主题 | [完整文档索引](docs/INDEX.md) |

正常升级成功后默认维护旧版本，保护当前版、实际前序和历史状态目录；跳过服务重启时不清理。执行条件和回执见[升级维护说明](docs/DEPLOY_LINUX_MAC.md)。

运行包及 macOS 服务升级的源码能力不等于目标平台已经验收；发布资格和实际环境验证见[发布与升级流程（仓库文档）](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

## 风险提示

OM 提供监控、筛选、报告和复盘辅助，不构成投资建议。任何下单前，都应自行核对价格、流动性、费用、资金要求、持股覆盖、仓位暴露、事件风险和数据新鲜度。候选、收益估算、平仓评估和压力测试都不能替代你的交易判断。

## Community

使用中遇到问题、对报告有疑问，或想提个新点子，都欢迎到 [Discord 社区](https://discord.gg/uTzDRVnut)交流。我们在这里集中收集反馈。

本仓库不接受外部 Pull Request，代码变更由维护者统一提交。需要修复问题或新增功能，请先在 Discord 描述具体场景，由维护者跟进。

如果 OM 让期权监控省心了一点，欢迎点个 ⭐，让更多人发现它。

## Star History

<a href="https://www.star-history.com/?repos=liuxie066%2Foptions-monitor&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=liuxie066/options-monitor&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=liuxie066/options-monitor&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=liuxie066/options-monitor&type=date&legend=top-left" />
 </picture>
</a>
