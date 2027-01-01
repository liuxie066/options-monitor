# Docs Index

本文索引当前维护的 living docs，并明确仍保留在 `docs/` 中的历史材料。GitHub 目录中的文件存在
不代表它描述当前行为；先从本索引进入。

按问题选择事实来源，不使用覆盖所有问题的统一排序：

| 问题 | 优先证据 |
|---|---|
| 当前代码如何实现 | 当前源码和实际调用链；测试用于验证具体行为，不保证实现符合业务要求 |
| 指定环境实际加载什么、处于什么状态 | 该主机的有效配置、runtime artifact 和运行证据，绑定市场、账户与数据时间 |
| 券商当前订单、成交、持仓和费用 | OpenD / 券商证据，核对账户、查询范围、完整性和时间；缓存不能冒充当前事实 |
| 本地系统记录或投影了什么 | 对应 SQLite 账本、事件及投影；本地记录与券商事实不一致时保留差异 |
| 系统应该满足什么行为 | 当前明确批准的业务契约及其维护中的 living docs；与实现冲突时报告差异 |

证据缺失、过期或冲突时明确标注，不自动降级为零结果，也不据此覆盖另一来源或修正生产数据。
本索引用于定位当前文档所有者；migration note、Gateflow、plan、review 和 memory 是历史线索，不能仅凭文件存在推断当前行为或授权。

## 开始使用

- [README](../README.md)：产品定位、Mac 首次扫描、常用入口和安全边界。
- [SKILL.md](../SKILL.md)：外部 Agent 操作原生 `./om` CLI 的单一权威入口（实例选择、离线 `--version`/`--schema`、授权 SSH、确认边界与排障）。
- [Install](INSTALL.md)：Python 要求、安装器、release 目录和 wrapper。
- [Getting Started](GETTING_STARTED.md)：安装后的首次配置、检查和首跑。
- [Deploy](../DEPLOY.md)：部署入口和目录契约。
- [Linux / Mac Deployment](DEPLOY_LINUX_MAC.md)：systemd / launchd 详细部署。
- [Runbook](../RUNBOOK.md)：巡检、调度、故障诊断和应急操作。

## 配置

- [Config Contract](../CONFIGS.md)：`config.yaml -> build -> runtime JSON` 权威链和迁移边界。
- [Configuration Guide](../CONFIGURATION_GUIDE.md)：账户、市场、环境变量、通知和验证方法。
- [Security](../SECURITY.md)：漏洞和敏感信息处理。
- [Secret Storage](SECRET_STORAGE.md)：逻辑凭据、macOS Keychain、systemd credentials、env 兼容和轮换边界。

配置字段会持续演进。静态文档只记录稳定心智模型；具体字段来源优先使用：

```bash
./om config explain --source yaml --market us --key <dot.path>
./om config validate --source yaml --market us
./om config validate --config-key us --json
```

## 产品与策略

- [Product Architecture](PRODUCT_ARCHITECTURE.md)：目标用户、核心任务、产品约束、待确认取舍与五个产品域边界（系统分层、模块归属与调用规范见唯一项目架构 [ARCHITECTURE.md](ARCHITECTURE.md)）。
- [Strategy Architecture](STRATEGY_ARCHITECTURE.md)：Cash-Secured Put (CSP)、Covered Call (CC) 与 Wheel 的现行开仓边界，以及 Combo Yield 退役与历史兼容说明。
- [Strategy Terminology](STRATEGY_TERMINOLOGY.md)：OM 内部策略命名与金融专业术语（CSP、CC、Wheel 及已退役历史 Combo 术语）的对照。
- [Candidate Strategy](candidate_strategy.md)：当前候选筛选、排序和 trace。
- [CLI Product Contract](CLI_REFACTOR_PRD.md)：首次安装、日常管理和命令归属的历史/阶段性产品要求（含后续退役边界标注）；现行操作说明以 README / Getting Started / `./om --schema` 为准。
- [Futu Simulate Account Experience Scan PRD](FUTU_SIMULATE_ACCOUNT_EXPERIENCE_PRD.md)：
  面向富途模拟账户用户的 CSP、CC 手动体验模式合同（文中 Combo Yield 章节保留为历史设计，现行体验扫描仅含 CSP / CC）。
- [Opportunity Quality](OPPORTUNITY_QUALITY.md)：扫描质量与人工复盘判定口径。
- [Notification Experience PRD](OPTION_NOTIFICATION_EXPERIENCE_PRD.md)：已发布的 scheduled report、增量提醒和主动查询合同。
- [Notification Brief Selection](NOTIFICATION_BRIEF_SELECTION.md)：Daily Brief 独立分区额度、选择顺序与旧配置键迁移的现行合同。
- [Wheel Strategy PRD](WHEEL_STRATEGY_PRD.md)：当前双向 Wheel 产品合同、Call / Put 分支、共享覆盖和生命周期边界。

## 技术架构与核心合同

- [出金预扣与手动订正](WITHDRAWAL_RESERVES.md)：PM 出金事实、富途流水匹配、失败处理和预扣恢复。
- [Short Put 指派扣款预留](ASSIGNMENT_CASH_RESERVES.md)：富途原生多币种现金口径、指派扣款独立预留、只读一致重验、飞书卡片与 Bot 核销闭环。

- [Business Fetch Baseline](BUSINESS_FETCH_BASELINE.md)：指定源码的业务入口取数复用审计与离线耗时；生产测量选择和未覆盖边界。

- [Architecture](ARCHITECTURE.md)：**全项目唯一项目架构权威文档**——按主题同步定义当前实现基线（`v4.6.130` / `main@13a2ad23c`）、R2.3 目标架构（小内核、独立业务模块、选择性内置插件、外部 Agent 经原生 CLI 接入与 Bot 退役路线、统一调用契约、R2.2 42 项与 S1–S3 职责映射、三大核心流程与失败隔离）及分阶段演进收口；未落地设计不代表现行实现或生产状态。
- [Shared API Index](API_INDEX.md)：按业务能力查共享数据、计算和工作流入口、事实归属、契约、测试及兼容/退役状态；CLI 机器契约使用 `./om --schema`。
- [Compatibility Freeze](COMPATIBILITY_FREEZE.md)：只修不增的兼容入口、canonical owner 和退出证据。
- [Required Data Storage Design](REQUIRED_DATA_STORAGE_DESIGN.md)：required-data 预热、规划、投影验证、canonical blob、封存边界和兼容读取合同。
- [Tick Storage Efficiency Design](TICK_STORAGE_EFFICIENCY_DESIGN.md)：Tick prefetch 摘要投影、opening snapshot 物理编码和历史清理边界。
- [Storage Lifecycle Design](STORAGE_LIFECYCLE_DESIGN.md)：磁盘写入、系统备份恢复、研究归档和受控清理的整体方案（待实施）。
- [Futu Simulate Account Experience Scan System Design](FUTU_SIMULATE_ACCOUNT_EXPERIENCE_SYSTEM_DESIGN.md)：
  模拟账户手动体验扫描的 owner、数据合同、副作用门禁和验收映射。
- [Ledger Architecture](LEDGER_ARCHITECTURE.md)：`trade_events -> position_lots`、lot identity 和恢复流程。
- [Order Domain Model PRD](ORDER_DOMAIN_MODEL_PRD.md)：订单/成交/持仓统一领域模型的需求真源：目标、现状证据、成功信号与验收映射。
- [Order Domain Model Design](ORDER_DOMAIN_MODEL_DESIGN.md)：上述需求的技术实现参考（字段表、现状映射、迁移路径）；非需求真源，决策与验收以 PRD 为准。
- [Futu 成交与独立持仓更新边界](FUTU_TRADE_HOLDINGS_SYNC.md)：OM 独立录入、旧刷新元数据保留、上线前排空与回退核对，以及生命周期和 fail-closed 边界。
- [Option Close Realtime Design](OPTION_CLOSE_REALTIME_DESIGN.md)：零价期权即时平仓与原因迟到补齐的设计及实现边界；部署状态以运行环境为准。
- [External Holdings Account Retirement Design](EXTERNAL_HOLDINGS_ACCOUNT_RETIREMENT_DESIGN.md)：账户退役、全局扫描风险分支退役与旧配置切换边界；前半部分保留历史设计依据。
- [Close Advice Contract](CLOSE_ADVICE_CONTRACT.md)：严格止盈平仓、报价证据、状态机与通知边界。
- [Current Exchange Rate Contract](EXCHANGE_RATE_FACT_DESIGN.md)：当前汇率唯一 owner、运行快照、用途资格及历史现金边界。
- [Option Performance Design](OPTION_PERFORMANCE_DESIGN.md)：默认已终结期权净收益、对账现金流、开仓批次分析、胜率、收益率与公开入口的当前合同。
- [Performance Evaluation](PERFORMANCE_EVALUATION.md)：`--basis evaluation` 综合期权绩效评价口径与正常扫描留存验收边界。
- [Option Cashflow Offline Contract](OPTION_CASHFLOW_OFFLINE_CONTRACT.md)：纯领域复算、独立费用、冻结输入来源与可见性、报告 v3 兼容合同。
- [Assigned Stock Return Design](ASSIGNED_STOCK_RETURN_DESIGN.md)：assignment 后的正股事实和收益归因。
- [Portfolio Assignment Scenario Design](PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md)：Put / Call / 全部 short 指派情景的分布来源、报价及资金覆盖实现依据。
- [OM Runtime and Data Quality](quality-monitoring/README.md)：OM 本地质量检查、文件契约与操作入口。
- [Runtime Status History Query PRD](RUNTIME_STATUS_HISTORY_QUERY_PRD.md)：历史查询请求内去重与按需装配的已确认需求和开发分支验证；不代表已经部署。
- [Runtime Failure Evidence and Retention Design](RUNTIME_FAILURE_EVIDENCE_DESIGN.md)：Tick/OpenD 故障终态、取证可读性与保留预览的当前合同。
- [Runtime Failure Operations](RUNTIME_FAILURE_OPERATIONS.md)：Tick 故障取证、审计时间窗、drift 导出与只读回收预览。
- [Mode B 当前生产实现](OM_PHASE1B_PRODUCTION_BASELINE.md#当前生产实现mode-b-平台支持边界)：私聊 `/prompt` 与周报 AI 当前仅支持 Linux + systemd，含实机基线及与 dayu-research 的对照。另见[双端统一轻沙箱目标架构（待实施）](OM_PHASE1B_PRODUCTION_BASELINE.md#目标架构双端统一轻沙箱待实施)。
- [Dependency Graph](https://github.com/liuxie066/options-monitor/blob/main/docs/DEPENDENCY_GRAPH.md)：由生成脚本维护的 Python import graph。

## 原生 CLI、Agent 接入、Bot 与消息入口

- [SKILL.md](../SKILL.md)：外部 Agent 操作 OM 的单一权威入口（离线 `--version` / `--schema`、`--json`、授权 SSH、预演/提交/回读与确认分工）。
- [Agent Getting Started](https://github.com/liuxie066/options-monitor/blob/main/docs/AGENT_GETTING_STARTED.md)：最短原生 `./om` Agent 接入步骤。
- [Agent Integration](https://github.com/liuxie066/options-monitor/blob/main/docs/AGENT_INTEGRATION.md)：原生 `./om --schema` / `--json` 契约、内置 Bot 与内部私有工具边界。
- [Tool Reference](TOOL_REFERENCE.md)：原生 `./om` 机器能力参考、常见排障与边界说明。
- [OM Capability Surfaces](OM_AGENT_CAPABILITY_MAP.md)：原生 `./om` CLI、确定性 Control、已退役 `om_chat` 与本机可选 `/prompt` 的现行能力边界。
- [Inbound Control](INBOUND_CONTROL.md)：确定性 Control、pending operation、channel 安全与现行入站路由边界。
- [Bot PRD](BOT_PRD.md)：历史 Bot 重建目标档案（旧进程内 LLM Harness 已退役；R2.3 Bot 退役路线见 [ARCHITECTURE.md](ARCHITECTURE.md#3-外部入口原生-cli入站通道与-bot-遗留演进)）。
- [Bot / Python runtime / Scene v7](BOT_DESIGN.md)：历史 Bot 模型设计档案（旧 `om_chat` Scene / 工具发现 / `bot run` / `bot migrate` 已退役）及仍生效的入站重放/待发回复权限边界。
- [维护入口](https://github.com/liuxie066/options-monitor/blob/main/docs/AGENT_WIKI.md)：规范、源码、检查与运行手册的按需导航。
- [Session Summary](SESSION_SUMMARY.md)：仅在显式 handoff 时使用的模板。

`./om --schema` 与 `./om <resource> [action] --schema` 是外部机器契约的离线运行时权威（旧 `./om tools` 与 `./om-agent` 已对外退役）。Tool Reference 不复制每个命令的完整 schema。

## 运维、修复与发布


- [Guardrails](https://github.com/liuxie066/options-monitor/blob/main/docs/GUARDRAILS.md)：本地 hook 与 CI 门禁。
- [Report Center](REPORT_CENTER.md)：报告注册表、`om report` 入口、周度配置三态与 A/B 口径、本机调度和投递回执。
- [Weekly Config Review Design](WEEKLY_CONFIG_REVIEW_COMPLETION_DESIGN.md)：周报目标、同值边界样本门槛、未知与真零、只读预取及安装验收边界。
- [Option Positions Repair](OPTION_POSITIONS_REPAIR.md)：账本错账的只读诊断、dry-run 和修复。
- [Release Process](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)：VERSION 驱动的发布流程。

## 迁移与历史兼容

- [决策历史](DECISION_HISTORY.md)：SQLite 权威保存、只读查询和校验后历史导入；[产品合同](DECISION_HISTORY_PRD.md)。

- [Option Performance v1 Migration](migrations/OPTION_PERFORMANCE_V1_MIGRATION.md)：旧 monthly-income 输出如何映射到当前 Performance；不是 rollback path。
- [Trade And Position Ledger Redesign](TRADE_POSITION_LEDGER_REDESIGN.md)：已完成重构的兼容指针；当前合同见 Ledger Architecture。
- [Futu Cash Capacity & Assignment Reserve Plan](FUTU_CASH_CAPACITY_AND_ASSIGNMENT_RESERVE_PLAN.md)：历史阶段实施计划（基线 `d78836119`）；现行合同见 [ASSIGNMENT_CASH_RESERVES.md](ASSIGNMENT_CASH_RESERVES.md) 与 [WITHDRAWAL_RESERVES.md](WITHDRAWAL_RESERVES.md)。
- [Notification Budget Priority Design](NOTIFICATION_BUDGET_PRIORITY_DESIGN.md)：历史条数预算设计过程（基线 `d920c6250`）；现行配置与选择合同见 [NOTIFICATION_BRIEF_SELECTION.md](NOTIFICATION_BRIEF_SELECTION.md)。
- [Position Sizing Availability Optimization Design](POSITION_SIZING_AVAILABILITY_OPTIMIZATION_DESIGN.md)：历史阶段性方案设计稿（基线 `371740193`）；现行情景与口径见 [PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md](PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md)。

历史兼容文档只能解释旧 artifact，不能覆盖当前代码行为。

## 退役与阶段性证据

- [一次性对象诊断退役](TRADE_INTAKE_OWNER_DIAGNOSTIC.md)：移除临时采集器后的证据与运维边界。

- [AI Decision Advice retirement](AI_DECISION_ADVICE_DESIGN.md)：已退役能力和残留兼容边界。
- [群查询bot 设计方案（已退役）](GROUP_QUERY_BOT_DESIGN.md)：历史设计档案；插件、CLI、专属密钥与无账户场景钩子已从当前源码退役，保留必要旧版部署与插件残留 fail-closed 防护。
这些文件保留用于解释历史决策，不逐段更新成当前实现。

## 开发流程

- [最简根指令](https://github.com/liuxie066/options-monitor/blob/main/AGENTS.md)：授权范围、保护现有修改及如实报告证据缺口。
- [Tests Guide](https://github.com/liuxie066/options-monitor/blob/main/tests/README.md)：测试分层、运行与维护约定；检查执行入口见 [Guardrails](https://github.com/liuxie066/options-monitor/blob/main/docs/GUARDRAILS.md)。
- [开发经验](https://github.com/liuxie066/options-monitor/blob/main/LESSONS.md)：经证据支持的复用教训与维护模板；不作为当前业务合同或运行事实的替代。
- [合并后增量巡检](https://github.com/liuxie066/options-monitor/blob/main/docs/CODE_HEALTH_REVIEW.md)：同一每日任务的已合并改动检查、统一 issue 与使用反馈复核、本地修复与独立审核，以及独立进度和交付授权边界。

## 工作流证据

以下目录保存阶段性过程证据，不属于 living docs：

- `docs/gateflow/`
- `docs/reviews/`
- `docs/plans/`

它们可能记录特定 commit、PR、当时的发现、实施切片和已关闭计划。不要逐份更新成“当前状态”；完成的 work unit 应以 final closeout / Git 历史追溯。新功能规范应进入上面的产品或技术合同，而不是继续堆在 review artifact 中。
