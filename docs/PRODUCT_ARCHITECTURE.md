# 产品架构

本文定义 `options-monitor` 的**产品视角边界**：目标用户、核心任务、产品级约束、待确认取舍与五个产品域划分。**全项目唯一的系统架构、代码分层、模块归属（含 R2.2 42 项职责映射）、内置能力目录、统一调用约定与 R2.3 演进路线统一维护在 [ARCHITECTURE.md](ARCHITECTURE.md)**，本文不再平行定义技术架构；具体开仓策略细则见 [STRATEGY_ARCHITECTURE.md](STRATEGY_ARCHITECTURE.md)。

## 目标用户与核心任务

本节汇总产品背景；具体功能的需求和验收由对应 PRD / 合同维护，文档中的目标不等于目标环境已经实现或启用。

- **目标用户：** 使用富途账户或接入长桥股票、现金、自行做交易决策的期权投资者，在自己的 macOS / Linux 环境安装和运行 OM；不是只服务于开发者个人账户。依据：[README](../README.md)、[安装指南](INSTALL.md)。
- **首次使用：** 完成一个账户、一个市场和用户自选标的的配置，运行一次扫描，能区分有效候选、合法无候选、证据不足与执行失败，并找到下一步。通知、Bot 和常驻服务可以跳过。依据：[CLI 产品合同](CLI_REFACTOR_PRD.md)。
- **日常使用：** 监控 CSP / CC / Wheel 开仓机会（原 Combo Yield 开仓已退役），查看持仓风险告警与止盈/移仓建议、期权现金流及风险；按需管理账户、标的、通知和运行状态。五个产品域边界见下文，代码分层与模块归属见 [ARCHITECTURE.md](ARCHITECTURE.md)；策略范围见 [Strategy Architecture](STRATEGY_ARCHITECTURE.md)。
- **模拟账户体验：** 用户显式选择的手动体验使用演示容量（现行仅含 CSP / CC），结果不代表账户可执行能力；不发送通知或写入权威金融状态。依据：[体验模式产品合同](FUTU_SIMULATE_ACCOUNT_EXPERIENCE_PRD.md)。

## 产品约束与需求归属

| 约束 | 现有依据 |
|---|---|
| OM 辅助监控与决策，不替用户下单或保证收益；扫描会连接外部数据源并保存结果 | [README](../README.md) |
| 账户名、标的和策略经济边界由用户明确填写；不以开发者个人账户或示例标的作为默认配置 | [CLI 产品合同](CLI_REFACTOR_PRD.md) |
| 缺失、过期、部分数据和有效零结果分别表达；不猜测价格、现金、币种或可卖张数 | [证据来源索引](INDEX.md)、[账户工具说明](TOOL_REFERENCE.md#持仓现金与组合) |
| 交易事件及持仓投影由本地 SQLite 账本拥有，券商事实由所选券商适配器提供（富途经 OpenD，长桥限已接入的股票、现金范围）；保留差异，不用其他来源冒充完整账户数据 | [Ledger Architecture](LEDGER_ARCHITECTURE.md)、[成交与持仓同步](FUTU_TRADE_HOLDINGS_SYNC.md) |
| 期间期权现金流、开仓批次结果和包含股票盈亏的账户总回报保持不同口径 | [Option Performance Design](OPTION_PERFORMANCE_DESIGN.md) |
| 配置保存、外部连接、扫描、通知送达和服务运行分别验收；通知、真实账本写入、服务与升级按各自预览、授权和回读边界执行 | [CLI 产品合同](CLI_REFACTOR_PRD.md)、[Runbook](../RUNBOOK.md)、[Release Process](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md) |

## 待确认的产品信息

以下信息在本次核对的 README、产品架构和 CLI 产品合同中没有明确的产品级承诺，不据此新增功能或门禁；已有领域决定继续有效。

- **成功指标：** 首次得到可解释结果是否有目标耗时或完成率？运行、通知的时效与可靠性是否需要量化承诺，如何度量？
- **支持范围：** 已有 macOS / Linux 安装说明之外，是否需要承诺具体系统版本、硬件与 OpenD 版本组合，以及支持优先级？
- **后续优先级：** 在现有已确认需求之外，下一阶段最优先改善哪个用户任务，哪些能力明确暂缓？

## 架构原则

产品架构按用户要解决的问题划分，不按代码目录划分。

系统固定为 5 个产品域：

1. 开仓机会监控
2. 持仓管理
3. 运行与通知
4. 配置与控制面
5. 研究与复盘

数据、证据、外部适配、存储和领域规则属于系统级横向支撑，其技术分层、端口/适配器准入与 42 项业务职责归属统一见 [ARCHITECTURE.md](ARCHITECTURE.md#1-总体架构方向代码分层与硬性规则) 与 [ARCHITECTURE.md](ARCHITECTURE.md#4-内置插件端口适配与-r22-业务职责映射)，本文仅保留产品域之间的用户任务关系：

```text
配置与控制面
  -> 运行与通知
    -> 开仓机会监控
    -> 持仓管理
  -> 研究与复盘
```

## 产品域

### 1. 开仓机会监控

定义：回答“现在是否值得开仓、开什么、哪个候选最优”。

现行活跃开仓策略：

- Cash-Secured Put (CSP)
- Covered Call (CC)
- Wheel（轮转选约，按权威指派形成的活跃分支监控 Call / Put 候选，详见 [WHEEL_STRATEGY_PRD.md](WHEEL_STRATEGY_PRD.md)）

当前状态：

- CSP / CC 已采用 `insurance_underwriting` 语义；Wheel 采用独立的分支投影与选约评估，并通过统一容量分配与普通 CSP / CC 共享物理账户现金和持股覆盖。
- **Combo Yield（含 `sp_lc` 与 `cc_lp`）已退出活跃开仓扫描、候选快照写入与事后组合配对写入**；活动 `config.yaml` 与 runtime JSON 校验均拒绝 `combo_yield` / `yield_enhancement` / `trade_intake.combo_reconciliation`。仅保留历史快照、台账只读回放、在途历史组合结案及已验证历史外部组合卖腿指派进入 Wheel 的兼容语义（详见 [STRATEGY_ARCHITECTURE.md](STRATEGY_ARCHITECTURE.md#combo-yield已退役)）。

标准生命周期：

```text
召回 universe
  -> 硬筛
  -> 排序
  -> 输出解释 / trace
```

边界：

- 开仓机会监控只推荐候选，不记录真实成交，不修改持仓账本。
- 排序用于推荐最优候选，不能替代硬风险阈值。
- 基础 CSP / CC 分类与真实关系分别表达：Wheel Call 计入 CC；历史已确认 Combo 卖腿计入对应 CSP / CC、买腿独立，同一 lot 的历史 Combo 与 Wheel 关系互斥，报告沿用已确认的批次关系。
- 普通 CC 与 Wheel Call 共用同一账户、同一标的的持股容量，普通 CSP 与 Wheel Put 共用同一物理账户可用担保现金；已确认的覆盖和预留同时约束两者。候选扫描失败不释放这些占用；容量证据不可用时，该范围不能承诺新增开仓，正常零额度与证据不可用分别表达。
- 候选在最终数量下不再合格时，撤回其本轮额度，保留其他候选已确定的额度和顺序；不在本轮重新分配释放的容量。

模块归属、两步额度分配与开仓运行链路见 [ARCHITECTURE.md](ARCHITECTURE.md#62-流程一普通开仓与-wheel-选约) 与 [API_INDEX.md](API_INDEX.md)。

### 2. 持仓管理

定义：回答“已有仓位是否存在基础到期/指派风险，是否应该继续持有、提前止盈、移仓或进入生命周期处理”。

包含模块：

- Trade Intake
- Ledger / Position Lots
- Position Lifecycle
- Core Position Risk Alerts（核心基础持仓风险告警，独立于止盈/移仓开关）
- Position Advice（内置 `position-advice`：提前止盈、Short Put 向下移仓、Covered Call 上滚，三者独立判定）
- Position / Income Reports

核心事实模型：

```text
trade_events
  -> projection
  -> position_lots
  -> position context / core risk alerts & position advice / reports
```

边界：

- Ledger / projection 是持仓事实来源。
- Feishu `option_positions` 不是 source of truth。
- Position Advice 是持仓管理能力，不是开仓策略；内置于 `position-advice`（默认 `close_advice.enabled: false`，按需显式开启）。其中提前止盈（G2）支持账本批次与临时手工输入，仅产出 `close` / `hold` / `not_evaluable`；移仓建议（G3）同属该插件但独立计算与输出，仅接受单个未到期有效账本批次（且 CC 上滚前置校验原有 Call 持股覆盖 C2b）。
- 核心持仓风险告警（G1，实现位于 `domain/domain/position_risk_alerts.py`）独立于 `close_advice.enabled`，关闭持仓建议插件后继续工作，且不建议买卖。

模块归属与持仓/成交运行流程见 [ARCHITECTURE.md](ARCHITECTURE.md#63-流程二持仓建议与基础风险告警) 与 [LEDGER_ARCHITECTURE.md](LEDGER_ARCHITECTURE.md)。

### 3. 运行与通知

定义：负责生产运行、调度、多账户执行、运行证据写入和通知交付。

包含模块：

- Tick Scheduler
- Multi-account Tick
- Account Run
- Required-data / Event Prefetch
- Notification Preparation / Delivery
- Runtime Status / Healthcheck

运行链路：

```text
tick
  -> config freshness / schedule guard / OpenD guard
  -> per-account account_run
      -> required_data / earnings calendar prefetch
      -> scan pipeline
      -> close advice
  -> notification flow
  -> run state / audit
```

边界：

- 运行域负责编排，不拥有策略判断。
- 过期持仓维护由独立的 `option-positions auto-close-expired` 服务/定时任务承担，不属于 tick 的账户执行阶段。
- 通知是结果消费方，不反向影响扫描和 Close Advice 的决策。
- 有副作用的外部通知、服务变更和持仓写入必须走显式权限边界。

详细 Tick 编排、事件预热与通知投递架构见 [ARCHITECTURE.md](ARCHITECTURE.md#61-现行运行入口与子流程骨架) 与 [ARCHITECTURE.md](ARCHITECTURE.md#32-入站消息通知投递与-bot-遗留分类处置)。

### 4. 配置与控制面

定义：负责用户意图、系统默认值、runtime 快照、账户/标的管理，以及对外操作入口与入站控制边界。

产品边界：

- 配置以 `config.yaml -> build -> runtime JSON` 为唯一人工编辑链；配置默认值集中于配置层，不散落到策略实现形成第二套控制面（详见 [CONFIGS.md](../CONFIGS.md)）。
- 对外操作入口统一为原生 `./om` CLI（`--version` / `--schema` / `--json`，见根目录 [SKILL.md](../SKILL.md)）；旧外部 CLI Tool Gateway（`./om tools`、`./om-agent`）与旧进程内 `om_chat` 对话循环（`om bot run` / `eval`）已退役。
- 写路径默认预演，结合乐观锁与明确提交参数控制；二次确认由外部 Agent 承担，OM 只输出客观元数据与预演影响。
- 原生 CLI、现行确定性入站 Control、可选 Linux Mode B `/prompt`、Bot 遗留边界及 R2.3 去内部 Bot 退役路线统一以 [ARCHITECTURE.md](ARCHITECTURE.md#3-外部入口原生-cli入站通道与-bot-遗留演进) 为准，本文不重复定义技术调用链。

### 5. 研究与复盘

定义：收集、脱敏和归档历史运行证据，供本地人工分析线上质量、账本一致性和候选行为。

包含模块：

- Research evidence collection
- Research Archive

证据链路：

```text
output_runs / required_data / sealed candidate snapshot / candidate trace
  -> Research evidence bundle / remote archive
  -> local human or Codex analysis
```

边界：

- Research 只提供证据，不直接修改生产配置、通知、账本或交易状态。
- 候选判断必须基于 sealed snapshot、trace 和明确的数据缺口，不能从终态候选反推不存在的历史事实。
- archive pull 默认只生成计划，只有显式 `--write` 才写本地归档；inventory 和 verify 检查本地归档。

模块归属与启动隔离边界见 [ARCHITECTURE.md](ARCHITECTURE.md#61-现行运行入口与子流程骨架)。

## 当前实现边界

技术架构基线（`v4.6.130` / `main@13a2ad23c`）、内置 7 项能力目录、端口与适配器布局、R2.2 42 项职责映射以及 R2.3 目标演进路线统一维护在 [ARCHITECTURE.md](ARCHITECTURE.md)，此处仅保留产品面范围边界摘要：

- CSP / CC 开仓语义已统一为 `insurance_underwriting`，不再接受 `strategy=short_vol`。
- **Combo Yield（`sp_lc` / `cc_lp`）开仓扫描与事后组合配对写入已正式退役**，活动配置拒绝 `combo_yield`、`yield_enhancement` 与 `trade_intake.combo_reconciliation`，仅保留历史只读与在途结案兼容。
- Position Advice 止盈默认使用 `remaining_yield_capture.v4`（可回退 `v3`），并与独立移仓建议共用内置 `position-advice`；核心持仓风险告警独立运行；Research 与生产执行保持分离。

产品边界：

```text
opening strategies (active)
  -> sell_put (CSP)
  -> covered_call (CC)
  -> wheel (Wheel Put / Wheel Call)
  (retired opening: combo_yield — read-only history & settlement compat only)

position management
  -> ledger / lifecycle / core risk alerts / position_advice (close, roll_down, roll_up) / reports
```
